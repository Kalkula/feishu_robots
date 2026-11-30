"""
飞书多角色 Agent 机器人 - 主入口

架构：
  飞书群/单聊消息  ->  长连接事件  ->  解析  ->  角色路由
       ->  会话历史  ->  LLM(OpenAI兼容)  ->  回复飞书

运行：
  cp .env.example .env  # 填好配置
  pip install -r requirements.txt
  python main.py
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading

import lark_oapi as lark
from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
from openai import APITimeoutError

from pathlib import Path

from src.brainstorm import Brainstorm, is_roundtable_trigger, parse_command
from src.config import Settings
from src.feishu_client import FeishuClient, IncomingMessage
from src.feishu_docs import FeishuDocs
from src.llm import LLMClient
from src.media import (
    MediaError,
    format_size,
    resolve_media_path,
    safe_filename,
    save_incoming_media,
)
from src.plan import PlanManager, parse_plan_command
from src.roundtable import (
    dispatch as dispatch_roundtable,
    dispatch_join,
    join_payload_from_message,
    payload_from_message,
)
from src.router import RoleRouter
from src.session import SessionStore
from src.store import Store
from src.text_extract import extract_text

_ROUNDTABLE_KEYWORDS = ("头脑风暴", "脑暴", "圆桌")

# /send、/file、/image、/文件、/图片 + 路径：把本机文件/图片发到当前会话
_MEDIA_CMD = re.compile(
    r"^/(?:send|sendfile|file|image|文件|图片)\b\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)

# 模型在回复末尾输出的附件指令：[[附件: /abs/path]] 或 【附件：/abs/path】
_ATTACH_DIRECTIVE = re.compile(
    r"[\[【]{1,2}\s*附件\s*[:：]\s*([^】\]]+?)\s*[\]】]{1,2}"
)


def _extract_attachments(text: str) -> tuple[str, list[str]]:
    """从模型回复里抽出附件指令，返回（去掉指令的正文, 路径列表）。"""
    raw = text or ""
    paths: list[str] = []
    for match in _ATTACH_DIRECTIVE.finditer(raw):
        path = match.group(1).strip().strip("'\"`")
        if path and path not in paths:
            paths.append(path)
    clean = _ATTACH_DIRECTIVE.sub("", raw)
    clean = re.sub(r"[ \t]+\n", "\n", clean)
    clean = re.sub(r"\n{3,}", "\n\n", clean).strip()
    return clean, paths[:3]


def _roundtable_title(text: str) -> str:
    """从「头脑风暴：xxx」「/rt xxx」里提取话题标题。"""
    t = (text or "").strip()
    t = re.sub(r"^/(?:rt|roundtable)\b\s*", "", t, flags=re.IGNORECASE)
    for kw in _ROUNDTABLE_KEYWORDS:
        if t.startswith(kw):
            t = t[len(kw):]
            break
    return t.lstrip("：:，, 、").strip()[:120] or "临时圆桌"

logger = logging.getLogger("feishu-agent")


class AgentApp:
    def __init__(self, settings: Settings, plans: PlanManager | None = None):
        self.settings = settings
        self.feishu = FeishuClient(settings)
        # 云文档读取（docx / sheets / bitable / wiki / 云空间文件）
        self.docs = FeishuDocs(settings.app_id, settings.app_secret)
        # 未显式注入时按默认路径加载方案系统；加载失败则退化为静态模型配置，不影响启动
        if plans is None:
            try:
                plans = PlanManager()
            except Exception as exc:  # noqa: BLE001
                logger.warning("模型方案系统加载失败，使用静态模型配置：%s", exc)
                plans = None
        self.plans = plans
        self.llm = LLMClient(settings, plans=plans)
        self.router = RoleRouter(settings)
        # 话题、会话共用同一个 SQLite：12 个进程可共享头脑风暴上下文。
        self.store = Store()
        self.sessions = SessionStore(
            ttl_seconds=settings.session_ttl_seconds,
            max_rounds=settings.max_history_rounds,
            store=self.store,
        )
        self.brainstorm = Brainstorm(
            settings,
            self.llm,
            self.store,
            reply_fn=self.feishu.reply,
        )
        # 线程池：避免单个慢请求阻塞长连接的心跳
        from concurrent.futures import ThreadPoolExecutor

        self.executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agent")

    def on_message(self, data: P2ImMessageReceiveV1) -> None:
        """长连接收到消息时的回调（飞书会在独立线程调用）。"""
        self.executor.submit(self._handle_message, data)

    def _handle_message(self, data: P2ImMessageReceiveV1) -> None:
        try:
            msg: IncomingMessage | None = self.feishu.parse_event(data)
            if not msg or not msg.message_id:
                return

            # 忽略机器人自己发的消息，避免死循环
            if msg.sender_type == "bot":
                return

            # 去重
            if self.feishu.is_duplicate(msg.message_id):
                logger.debug("重复事件，跳过：%s", msg.message_id)
                return

            if not msg.text and not msg.attachments:
                return

            # 群聊：判断是否必须 @机器人
            if msg.chat_type == "group":
                if self.settings.require_mention_in_group and not msg.mentioned_bot:
                    return
            # 单聊无需 @

            logger.info(
                "收到消息 chat=%s type=%s text=%s attachments=%d",
                msg.chat_id,
                msg.chat_type,
                msg.text[:80],
                len(msg.attachments),
            )

            # 入站附件：图片/文件由本机器人接管（下载 → 落盘 → 抽文本 → 交给模型）
            if msg.attachments:
                self._handle_incoming_media(msg)
                return

            # /send 指令：把本机文件/图片发到当前会话
            media_cmd = _MEDIA_CMD.match(msg.text.strip())
            if media_cmd:
                self._handle_send_command(msg, media_cmd.group(1))
                return

            routed = self.router.route(msg.text, mentioned_bot=msg.mentioned_bot)

            # 模型方案切换（仅 assistant 实例响应，避免群里多机器人抢答）
            # 放在角色路由之后：单角色模式下所有消息都属该角色，多角色模式用 /plan 前缀
            if self.plans is not None and routed.role.key == "assistant":
                plan_cmd = parse_plan_command(msg.text)
                if plan_cmd.action != "none":
                    self._handle_plan(msg, plan_cmd)
                    return

            # 帮助指令
            if routed.is_help:
                self.feishu.reply(msg.message_id, self.router.help_text())
                return

            # 多机器人圆桌：这条消息 @ 了我 + 带头脑风暴/圆桌意图
            # -> 各机器人各自向 supervisor 报名，supervisor 收齐后统一编排，避免抢答。
            # 注意：不能用 mention_open_ids 的数量判断「@ 了几个机器人」——
            # 飞书 open_id 是「应用 × 机器人」维度的，跨应用比不出来。
            if msg.mentioned_bot and is_roundtable_trigger(routed.content):
                if self._start_roundtable(msg, routed.content):
                    return

            # 单机器人头脑风暴指令（/bs、头脑风暴：xxx）
            bs_cmd = parse_command(routed.content)
            if bs_cmd.action != "none":
                self.brainstorm.handle(msg, routed.role, bs_cmd)
                return

            session_key = SessionStore.make_key(
                msg.chat_id, msg.sender_id, routed.role.key
            )

            # 消息里带飞书云文档链接时，先抓成上下文，再让模型基于文档回答
            user_text = routed.content
            doc_context = self._doc_context(msg.text)
            if doc_context:
                user_text = f"{doc_context}\n\n用户消息：{routed.content}"

            # 重置会话：清空当前用户在该群下所有角色的会话
            if routed.is_reset:
                prefix = f"{msg.chat_id}|{msg.sender_id}|"
                cleared = self.sessions.clear_by_prefix(prefix)
                reply = f"✅ 已清空你在此群的全部会话记忆（{cleared} 个角色）。"
                if routed.content.strip():
                    reply += "\n\n下面开始新对话……"
                    self._answer(msg, routed.role, routed.content, session_key, reply_prefix=reply + "\n\n")
                else:
                    self.feishu.reply(msg.message_id, reply)
                return

            # 有进行中的头脑风暴话题：这条消息直接作为新一轮讨论
            if routed.has_content and self.brainstorm.has_active(
                msg.chat_id, routed.role.key
            ):
                self.brainstorm.turn(msg, routed.role, routed.content)
                return

            if not routed.has_content:
                self.feishu.reply(
                    msg.message_id,
                    f"你好，我是 **{routed.role.name}**。请输入你的问题。\n\n输入 `/help` 查看所有角色。",
                )
                return

            self._answer(msg, routed.role, user_text, session_key)

        except Exception as exc:  # noqa: BLE001
            logger.exception("处理消息时发生异常：%s", exc)
            try:
                message_id = data.event.message.message_id
                self.feishu.reply(message_id, "❌ 抱歉，处理时出错了，请稍后重试。")
            except Exception:  # noqa: BLE001
                pass

    def _start_roundtable(self, msg: IncomingMessage, text: str) -> bool:
        """向 supervisor 报名参加圆桌。

        返回 True 表示「这条消息归圆桌管，本机器人不再单独回复」——
        报名成功时 supervisor 会在 window 后统一开圆桌，本机器人静默等待。
        """
        role_key = self.settings.roles[0].key if self.settings.roles else ""
        title = _roundtable_title(text)
        # precise=True 表示本机器人能准确判断「自己被 @」（.env 里配了正确的 open_id）
        precise = bool(getattr(self.feishu, "bot_open_id", None))
        payload = join_payload_from_message(
            msg, title=title, self_role=role_key, precise=precise
        )
        ok, message = dispatch_join(payload)
        if ok:
            logger.info("圆桌报名成功：role=%s precise=%s -> %s", role_key, precise, message)
            return True
        logger.warning("圆桌报名失败：%s", message)
        # supervisor 不可用时退回旧的 open_id 投递（至少单机器人视角还能试一次）
        fallback = payload_from_message(msg, title=title, self_role=role_key)
        fallback["user_text"] = title
        ok2, message2 = dispatch_roundtable(fallback)
        if ok2:
            return True
        self.feishu.reply(
            msg.message_id,
            f"⚠️ 圆桌服务暂不可用（{message2 or message}）。\n"
            "可以先用单机器人模式：`@我 头脑风暴：<话题>`",
        )
        return False

    def _handle_plan(self, msg: IncomingMessage, cmd) -> None:
        """处理模型方案查询/切换指令（由助理机器人触发）。"""
        if cmd.action == "status":
            self.feishu.reply(msg.message_id, self.plans.status_text())
            return
        if cmd.action == "switch":
            ok, text = self.plans.switch(cmd.plan)
            prefix = "✅ 已切换。\n\n" if ok else "⚠️ "
            self.feishu.reply(msg.message_id, prefix + text)
            return

    def _reply_or_send(self, msg: IncomingMessage, text: str) -> bool:
        """优先回复原消息；失败时改为直接发到群里，确保用户能收到反馈。"""
        try:
            if self.feishu.reply(msg.message_id, text):
                return True
        except Exception as exc:  # noqa: BLE001
            logger.exception("回复原消息异常，将尝试直接发送到会话：%s", exc)
        try:
            return self.feishu.send_to_chat(msg.chat_id, text)
        except Exception as exc:  # noqa: BLE001
            logger.exception("直接发送反馈也失败：%s", exc)
            return False

    # ---------- 云文档 ----------

    def _doc_context(self, text: str) -> str:
        """把消息里的飞书云文档链接抓成上下文；没有链接/失败时返回空串。"""
        try:
            return self.docs.build_context(text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("云文档上下文构建失败：%s", exc)
            return ""

    # ---------- 文件 / 图片 ----------

    def _media_path(self, raw: str) -> Path:
        """校验并解析本地文件路径（白名单 + 大小限制），不合法时抛 MediaError。"""
        return resolve_media_path(
            raw,
            self.settings.media_allowed_dirs,
            max_bytes=self.settings.media_max_bytes,
        )

    def _reply_media_or_send(self, msg: IncomingMessage, path: Path) -> bool:
        """优先以「回复」形式发文件/图片，失败时改为直接发到会话。"""
        try:
            if self.feishu.reply_media(msg.message_id, path):
                return True
        except Exception as exc:  # noqa: BLE001
            logger.exception("回复媒体异常，将尝试直接发送到会话：%s", exc)
        try:
            return self.feishu.send_media(msg.chat_id, path)
        except Exception as exc:  # noqa: BLE001
            logger.exception("直接发送媒体也失败：%s", exc)
            return False

    def _handle_send_command(self, msg: IncomingMessage, raw_path: str) -> None:
        """处理 /send <路径>：把本机文件或图片发到当前会话。"""
        if not self.settings.media_enabled:
            self.feishu.reply(msg.message_id, "附件发送功能已关闭（MEDIA_ENABLED）。")
            return
        if not raw_path.strip():
            self.feishu.reply(
                msg.message_id,
                "用法：`/send <绝对路径>`\n例如：`/send ~/Documents/report.pdf`\n"
                "也可以直接把文件/图片发给机器人，我会读取内容。",
            )
            return
        try:
            path = self._media_path(raw_path)
        except MediaError as exc:
            self.feishu.reply(msg.message_id, f"❌ 无法发送：{exc}")
            return
        size = format_size(path.stat().st_size)
        if self._reply_media_or_send(msg, path):
            self.feishu.reply(msg.message_id, f"✅ 已发送 {path.name}（{size}）")
        else:
            self.feishu.reply(
                msg.message_id,
                f"❌ 发送失败：{path.name}（请检查机器人 im:resource 权限与文件大小）",
            )

    def _handle_incoming_media(self, msg: IncomingMessage) -> None:
        """用户发来图片/文件：下载落盘、抽取文本，再交给模型回答。"""
        role = self.router.route(msg.text or "", mentioned_bot=True).role
        session_key = SessionStore.make_key(msg.chat_id, msg.sender_id, role.key)
        parts: list[str] = []
        for att in msg.attachments:
            data = self.feishu.download_resource(
                att.message_id or msg.message_id, att.file_key, att.kind
            )
            if data is None:
                label = "图片" if att.kind == "image" else "文件"
                parts.append(f"【用户发送了{label}，但机器人下载失败】")
                continue
            default_name = "image.png" if att.kind == "image" else "file.bin"
            name = safe_filename(att.name or default_name)
            saved = save_incoming_media(data, msg.message_id, name)
            if att.kind == "image":
                parts.append(
                    f"【用户上传了一张图片，已保存到：{saved}。"
                    "你无法直接查看图片像素，可请用户描述内容。】"
                )
                continue
            extracted = extract_text(saved)
            if extracted:
                parts.append(
                    f"【用户上传了文件：{name}，已保存到：{saved}，内容如下】\n"
                    f"{extracted}\n【文件内容结束】"
                )
            else:
                parts.append(
                    f"【用户上传了文件：{name}，已保存到：{saved}。"
                    "该格式无法解析，请让用户说明需求。】"
                )
        logger.info("处理入站附件 chat=%s attachments=%d", msg.chat_id, len(msg.attachments))
        self._answer(msg, role, "\n\n".join(parts), session_key)

    def _answer(
        self,
        msg: IncomingMessage,
        role,
        user_text: str,
        session_key: str,
        reply_prefix: str = "",
    ) -> None:
        """调用 LLM 并把结果写回会话与飞书。"""
        # 群聊先给即时回执：复杂问题需要等待时，不让用户误以为机器人没收到。
        if msg.chat_type == "group" and self.settings.group_ack:
            self._reply_or_send(msg, "⏳ 已收到，正在思考……复杂问题可能需要 1–2 分钟。")

        history = self.sessions.get(session_key)
        try:
            answer = self.llm.chat(role, history, user_text)
        except Exception as exc:  # noqa: BLE001
            logger.exception("LLM 调用失败：%s", exc)
            if isinstance(exc, APITimeoutError):
                error_text = (
                    f"⏱️ 模型响应超时（{self.settings.llm_timeout:g} 秒）。"
                    "请稍后重试，或把问题拆短一些。"
                )
            else:
                error_text = f"❌ 模型调用失败（{type(exc).__name__}）：{exc}"
            if not self._reply_or_send(msg, error_text):
                logger.error("模型失败反馈未能送达：chat=%s message=%s", msg.chat_id, msg.message_id)
            return

        self.sessions.append(session_key, user_text, answer)
        header = f"*{role.name}* · " if role else ""
        body = f"{reply_prefix}{header}{answer}"

        # 模型可以在回复末尾用 [[附件: /abs/path]] 声明要发的本机文件；
        # 由程序负责上传 + 发送，再把指令替换成发送结果。
        clean_answer, attachments = _extract_attachments(answer)
        if attachments:
            body = f"{reply_prefix}{header}{clean_answer}"
            if not self.settings.media_enabled:
                body += "\n\n（附件发送已关闭）"
            else:
                notes: list[str] = []
                for raw in attachments:
                    try:
                        path = self._media_path(raw)
                    except MediaError as exc:
                        notes.append(f"· {Path(raw).name or raw}：{exc}")
                        continue
                    size = format_size(path.stat().st_size)
                    ok = self._reply_media_or_send(msg, path)
                    notes.append(f"· {path.name}（{size}）" + ("已发送" if ok else "发送失败"))
                if notes:
                    body += "\n\n📎 附件：\n" + "\n".join(notes)

        if not self._reply_or_send(msg, body):
            logger.error("回答未能送达：chat=%s message=%s", msg.chat_id, msg.message_id)


def configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def disable_proxy_env() -> None:
    """清掉进程内的代理变量：模型与飞书请求一律直连。

    即使启动它的终端/launchd 环境里带着 Clash 之类的代理，也不让子请求被绕走；
    LLM 客户端另外用 trust_env=False 做了传输层兜底。
    """
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        os.environ.pop(name, None)


def main() -> None:
    disable_proxy_env()
    try:
        settings = Settings.load()
    except Exception as exc:  # noqa: BLE001
        print(f"配置加载失败：{exc}", file=sys.stderr)
        sys.exit(1)

    configure_logging(settings.log_level)
    label = settings.instance_name or (
        settings.roles[0].name if settings.single_role_mode else "多角色"
    )
    logger.info(
        "正在启动飞书 Agent（实例：%s，角色数：%d）", label, len(settings.roles)
    )

    app = AgentApp(settings)
    app.feishu.refresh_bot_open_id()

    event_handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(app.on_message)
        .build()
    )

    ws_client = lark.ws.Client(
        settings.app_id,
        settings.app_secret,
        event_handler=event_handler,
        log_level=getattr(lark.LogLevel, settings.log_level, lark.LogLevel.INFO),
    )

    logger.info("长连接已建立，等待飞书消息……（Ctrl+C 退出）")
    ws_client.start()


if __name__ == "__main__":
    main()
