"""supervisor：多机器人圆桌的编排进程。

职责只有一个：当消息同时 @ 了多个机器人时，按顺序驱动它们发言，最后出纪要。

为什么需要它：
  - 每个机器人是一条独立的长连接，如果让各进程自己决定「轮到我说了没有」，
    很容易抢话 / 重复回复 / 超时；
  - supervisor 一个进程持有 12 个应用的 REST 客户端（不建长连接，不会和机器人进程抢事件），
    可以按任意顺序、以任意机器人身份发消息 —— 这是「圆桌」能成立的关键。

启动：
    python supervisor.py            # 或 ./bots-service.sh start 一并拉起
监听：127.0.0.1:8901
接口：
    POST /roundtable/join  {"chat_id","message_id","title","role_key","precise","expected"}
                           报名制：每个被 @ 的机器人各自报名，supervisor 汇总后开圆桌
    POST /roundtable       {"chat_id","message_id","title","mention_open_ids","self_role"}
                           旧接口：靠 open_id 解析（跨应用 open_id 不可比，仅作兜底）
    GET  /health
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import lark_oapi as lark
from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

from src.config import Settings
from src.llm import LLMClient
from src.plan import PlanManager
from src.roundtable import (
    JOIN_WINDOW_SECONDS,
    ROUNDS,
    BotDirectory,
    BotIdentity,
    kickoff_text,
    load_directory,
    resolve_participants,
    summary_prompt,
    turn_prompt,
)
from src.store import Store

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("supervisor")

PORT = int(os.getenv("SUPERVISOR_PORT", "8901"))
# 报名 payload 里 user_text 的上限：正常是一条消息文本，但可能附带云文档正文
MAX_USER_TEXT = int(os.getenv("ROUNDTABLE_MAX_USER_TEXT", "20000"))


@dataclass
class _Pending:
    """一桌正在收报名单的消息。

    为什么要报名制：飞书 open_id 是「应用 × 机器人」维度的，
    产品工程师应用看到的研发负责人 open_id ≠ 研发负责人应用自己的 open_id，
    所以没法用 bots/*/.env 里的 open_id 跨应用比对。
    改成每个机器人用「自己视角」判断被 @ 后各自报名，supervisor 只做汇总。
    """

    chat_id: str
    title: str
    user_text: str
    sender_id: str
    expected: int = 0
    roles: list[str] = field(default_factory=list)          # 报名顺序
    precise: dict[str, bool] = field(default_factory=dict)  # 该报名是否「自己视角确认被 @」
    mention_open_ids: list[str] = field(default_factory=list)
    mention_names: list[str] = field(default_factory=list)
    deadline: float = 0.0
    started: float = 0.0


class Sender:
    """按应用身份发消息（每个应用一个 REST 客户端）。"""

    def __init__(self, directory: BotDirectory):
        self.directory = directory
        self._clients: dict[str, lark.Client] = {}

    def _client(self, ident: BotIdentity) -> lark.Client | None:
        if not ident.app_id or not ident.app_secret:
            return None
        client = self._clients.get(ident.app_id)
        if client is None:
            client = (
                lark.Client.builder()
                .app_id(ident.app_id)
                .app_secret(ident.app_secret)
                .build()
            )
            self._clients[ident.app_id] = client
        return client

    def send(self, ident: BotIdentity, chat_id: str, text: str) -> bool:
        client = self._client(ident)
        if client is None:
            logger.error("缺少应用凭证，无法以 %s 身份发言", ident.role_key)
            return False
        request = (
            CreateMessageRequest.builder()
            .receive_id_type("chat_id")
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(chat_id)
                .msg_type("text")
                .content(json.dumps({"text": text}, ensure_ascii=False))
                .build()
            )
            .build()
        )
        try:
            resp = client.im.v1.message.create(request)
            if resp.success():
                return True
            logger.error("发言失败：role=%s code=%s msg=%s", ident.role_key, resp.code, resp.msg)
        except Exception as exc:  # noqa: BLE001
            logger.exception("发言异常：role=%s err=%s", ident.role_key, exc)
        return False


class Orchestrator:
    def __init__(self):
        self.settings = Settings.load()
        try:
            plans = PlanManager()
        except Exception as exc:  # noqa: BLE001
            logger.warning("模型方案加载失败，使用静态模型配置：%s", exc)
            plans = None
        self.llm = LLMClient(self.settings, plans=plans)
        self.store = Store()
        self.directory = load_directory()
        self.sender = Sender(self.directory)
        self._lock = threading.Lock()
        self._running = 0
        # 报名制：message_id -> 正在收集报名的一桌
        self._pending: dict[str, _Pending] = {}
        self._pending_lock = threading.Lock()

    # ---------- 主流程 ----------

    def handle_roundtable(self, payload: dict) -> tuple[bool, str]:
        chat_id = (payload.get("chat_id") or "").strip()
        message_id = (payload.get("message_id") or "").strip()
        title = (payload.get("title") or "").strip()[:120]
        if not chat_id or not message_id:
            return False, "缺少 chat_id / message_id"

        # 同一条消息可能被多个机器人各自转发一次，这里用 claim 保证只执行一次
        if not self.store.claim(f"rt:{message_id}"):
            return True, "重复请求，已忽略"

        participants = resolve_participants(
            payload.get("mention_open_ids") or [],
            self.directory,
            self_role=payload.get("self_role") or "",
            mention_names=payload.get("mention_names") or [],
        )
        logger.info(
            "圆桌请求：open_ids=%d names=%s -> 参与者=%s",
            len(payload.get("mention_open_ids") or []),
            payload.get("mention_names") or [],
            [p.role_key for p in participants],
        )
        if len(participants) < 2:
            return False, "圆桌模式需要至少 @ 两个机器人"

        self._launch(chat_id, title, participants, payload)
        return True, "已开始"

    def _launch(self, chat_id: str, title: str, participants: list[BotIdentity], payload: dict) -> None:
        threading.Thread(
            target=self._run,
            args=(chat_id, title, participants, payload),
            daemon=True,
            name="roundtable",
        ).start()

    # ---------- 报名制：各机器人自报家门 ----------

    def handle_join(self, payload: dict) -> tuple[bool, str]:
        chat_id = (payload.get("chat_id") or "").strip()
        message_id = (payload.get("message_id") or "").strip()
        role_key = (payload.get("role_key") or "").strip()
        if not chat_id or not message_id or not role_key:
            return False, "缺少 chat_id / message_id / role_key"
        if role_key not in self.directory.by_role:
            return False, f"未知角色：{role_key}"

        now = time.time()
        with self._pending_lock:
            pending = self._pending.get(message_id)
            if pending is None:
                if not self.store.claim(f"rtwin:{message_id}"):
                    return True, "该消息的报名窗口已关闭"
                pending = _Pending(
                    chat_id=chat_id,
                    title=(payload.get("title") or "").strip()[:120],
                    # 报名里可能带云文档正文（最多 1.5 万字），给足空间；
                    # 太长的在下面 _run 里按 token 预算截断。
                    user_text=(payload.get("user_text") or payload.get("title") or "").strip()[:MAX_USER_TEXT],
                    sender_id=(payload.get("sender_id") or "").strip(),
                    expected=max(0, int(payload.get("expected") or 0)),
                    deadline=now + JOIN_WINDOW_SECONDS,
                    started=now,
                )
                self._pending[message_id] = pending
                threading.Thread(
                    target=self._settle, args=(message_id,), daemon=True, name="join-window"
                ).start()
                logger.info(
                    "圆桌报名开窗：message=%s 期望=%s 窗口=%.1fs",
                    message_id,
                    pending.expected or "?",
                    JOIN_WINDOW_SECONDS,
                )
            if role_key in pending.roles:
                return True, "已在名单中"
            pending.roles.append(role_key)
            pending.precise[role_key] = bool(payload.get("precise"))
            for oid in payload.get("mention_open_ids") or []:
                if oid and oid not in pending.mention_open_ids:
                    pending.mention_open_ids.append(oid)
            for nm in payload.get("mention_names") or []:
                if nm and nm not in pending.mention_names:
                    pending.mention_names.append(nm)
            # 后来者说明其它机器人还在接事件：只有「快到期了」才小幅延窗，
            # 避免每个报名都往后推，把开桌时间拖到 15s。
            margin = JOIN_WINDOW_SECONDS * 0.3
            if pending.deadline - now < margin:
                pending.deadline = min(now + margin, pending.started + 15.0)
            count = len(pending.roles)
            precise_count = sum(1 for v in pending.precise.values() if v)
            expected = pending.expected
            if expected and precise_count >= expected:
                pending.deadline = now  # 该来的都来了，直接结算
        logger.info(
            "圆桌报名：role=%s precise=%s 累计=%d（确认 %d / 期望 %s）",
            role_key,
            pending.precise.get(role_key),
            count,
            precise_count,
            expected or "?",
        )
        return True, f"已报名（{count} 个角色）"

    def _settle(self, message_id: str) -> None:
        """报名窗口到期后结算：够 2 个角色就开圆桌，否则发提示。"""
        while True:
            with self._pending_lock:
                pending = self._pending.get(message_id)
                if pending is None:
                    return
                remain = pending.deadline - time.time()
            if remain <= 0:
                break
            time.sleep(min(remain, 0.05))
        with self._pending_lock:
            pending = self._pending.pop(message_id, None)
        if pending is None:
            return

        participants: list[BotIdentity] = []
        # 先采信「自己视角确认被 @」的报名，再补其它报名
        ordered = [r for r in pending.roles if pending.precise.get(r)]
        ordered += [r for r in pending.roles if not pending.precise.get(r)]
        seen: set[str] = set()
        for role_key in ordered:
            ident = self.directory.get(role_key)
            if ident and role_key not in seen:
                seen.add(role_key)
                participants.append(ident)

        if len(participants) < 2:
            # 兜底：open_id / 显示名再解析一次（旧版本机器人只投 open_id）
            for ident in resolve_participants(
                pending.mention_open_ids,
                self.directory,
                self_role="",
                mention_names=pending.mention_names,
            ):
                if ident.role_key not in seen:
                    seen.add(ident.role_key)
                    participants.append(ident)

        logger.info(
            "圆桌结算：报名=%s -> 参与者=%s（open_ids=%d names=%s）",
            pending.roles,
            [p.role_key for p in participants],
            len(pending.mention_open_ids),
            pending.mention_names,
        )

        if len(participants) < 2:
            names = "、".join(p.name for p in participants) or "无"
            hint = (
                "⚠️ 圆桌需要至少 @ 两个不同的机器人。\n"
                f"当前只认到：{names}\n"
                "请确认 @ 的是「EDA·xxx」智能体（不是同名同事），"
                "或先用单机器人模式：`@我 头脑风暴：<话题>`"
            )
            target = participants[0] if participants else self._any_identity()
            if target is not None:
                self.sender.send(target, pending.chat_id, hint)
            return

        payload = {
            "chat_id": pending.chat_id,
            "message_id": message_id,
            "title": pending.title,
            "sender_id": pending.sender_id,
            "user_text": pending.user_text or pending.title,
        }
        self._launch(pending.chat_id, pending.title, participants, payload)

    def _any_identity(self) -> BotIdentity | None:
        for ident in self.directory.by_role.values():
            return ident
        return None

    def _run(self, chat_id: str, title: str, participants: list[BotIdentity], payload: dict) -> None:
        with self._lock:
            self._running += 1
        topic_title = title or "临时圆桌"
        topic_id = self.store.create_topic(
            chat_id,
            topic_title,
            mode="roundtable",
            host_role=participants[0].role_key,
            participants=[p.role_key for p in participants],
            created_by=payload.get("sender_id") or "",
            rounds=ROUNDS,
        )
        names = [p.name for p in participants]
        user_text = payload.get("user_text") or topic_title
        try:
            kick = kickoff_text(topic_title, participants, ROUNDS)
            self.sender.send(participants[0], chat_id, kick)
            self.store.add_message(topic_id, participants[0].role_key, kick, is_bot=True)
            logger.info("圆桌开始：topic=%s chat=%s 参与=%s", topic_id, chat_id, names)

            for round_no in range(1, ROUNDS + 1):
                for ident in participants:
                    role = self.settings.get_role(ident.role_key)
                    if role is None:
                        logger.warning("角色不存在：%s，跳过", ident.role_key)
                        continue
                    transcript = self.store.transcript(topic_id, 40, lambda k: self._name(k))
                    prompt = turn_prompt(
                        topic_title=topic_title,
                        transcript=transcript,
                        round_no=round_no,
                        total_rounds=ROUNDS,
                        participant_names=names,
                        user_text=user_text,
                    )
                    started = time.time()
                    try:
                        answer = self.llm.chat(role, [], prompt)
                    except Exception as exc:  # noqa: BLE001
                        logger.exception("圆桌发言失败：role=%s err=%s", ident.role_key, exc)
                        continue
                    text = f"🧠 **{ident.name}**（第 {round_no} 轮）\n{answer}"
                    self.sender.send(ident, chat_id, text)
                    self.store.add_message(topic_id, ident.role_key, answer, is_bot=True)
                    logger.info(
                        "圆桌发言：role=%s round=%d 耗时=%.1fs", ident.role_key, round_no, time.time() - started
                    )

            # 主持人出纪要
            host = participants[0]
            host_role = self.settings.get_role(host.role_key)
            transcript = self.store.transcript(topic_id, 80, lambda k: self._name(k))
            try:
                summary = self.llm.chat(
                    host_role,
                    [],
                    summary_prompt(
                        topic_title=topic_title, transcript=transcript, participant_names=names
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("圆桌纪要生成失败：%s", exc)
                summary = "（纪要生成失败，向上翻看各位发言即可）"
            self.sender.send(host, chat_id, f"📋 **圆桌纪要** · {topic_title}\n\n{summary}")
            self.store.add_message(topic_id, host.role_key, "【纪要】\n" + summary, is_bot=True)
            self.store.close_topic(topic_id)
            logger.info("圆桌结束：topic=%s", topic_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("圆桌执行异常：%s", exc)
        finally:
            with self._lock:
                self._running -= 1

    def _name(self, role_key: str) -> str:
        role = self.settings.get_role(role_key)
        if role:
            return role.name
        ident = self.directory.get(role_key)
        return ident.name if ident else role_key

    def health(self) -> dict:
        return {
            "ok": True,
            "apps": len(self.directory.by_role),
            "roles": len(self.settings.roles),
            "running": self._running,
            "rounds": ROUNDS,
        }


class Handler(BaseHTTPRequestHandler):
    orchestrator: Orchestrator  # 由 main 注入

    def _json(self, code: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            self._json(200, self.orchestrator.health())
        else:
            self._json(404, {"ok": False, "message": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if not self.path.startswith("/roundtable"):
            self._json(404, {"ok": False, "message": "not found"})
            return
        is_join = self.path.startswith("/roundtable/join")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode() or "{}")
        except Exception as exc:  # noqa: BLE001
            self._json(400, {"ok": False, "message": f"bad json: {exc}"})
            return
        try:
            if is_join:
                ok, message = self.orchestrator.handle_join(payload)
            else:
                ok, message = self.orchestrator.handle_roundtable(payload)
        except Exception as exc:  # noqa: BLE001
            logger.exception("处理圆桌请求失败：%s", exc)
            ok, message = False, str(exc)
        self._json(200 if ok else 400, {"ok": ok, "message": message})

    def log_message(self, fmt: str, *args) -> None:  # 降低噪音
        logger.debug("%s - %s", self.address_string(), fmt % args)


def disable_proxy_env() -> None:
    """supervisor 也要直连：清掉代理变量，避免替机器人发消息时被代理拖慢。"""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(name, None)


def main() -> None:
    disable_proxy_env()
    orchestrator = Orchestrator()
    Handler.orchestrator = orchestrator
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    logger.info("supervisor 已启动：http://127.0.0.1:%d（%d 个应用）", PORT, len(orchestrator.directory.by_role))
    if len(orchestrator.directory.by_role) < 2:
        logger.warning("机器人目录里应用少于 2 个，圆桌可能无法启动，请检查 bots/*/.env")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("supervisor 退出")
    finally:
        server.server_close()


if __name__ == "__main__":
    sys.exit(main())
