"""多机器人圆桌（方案二：1 个 supervisor + 12 个机器人进程）。

分工：
  - 机器人进程：只负责「收事件」，发现消息同时 @ 了多个机器人且带头脑风暴/圆桌意图，
    就把请求转给 supervisor（HTTP 127.0.0.1:8901），自己不抢答；
  - supervisor：持有 12 个应用的 REST 客户端，按 participants 顺序逐轮调用 LLM，
    以各自身份发消息，最后让主持角色出纪要。这样不会出现「多个进程同时抢话」。

本模块提供三样东西：
  1) BotIdentity / BotDirectory：从 bots/*/.env 读 12 个应用的身份与 role 映射；
  2) resolve_participants()：把消息里 @ 到的 open_id 列表解析成参与者顺序；
  3) dispatch()：机器人进程把圆桌请求投递给 supervisor；
  4) 提示词构造函数：每轮/纪要，供 supervisor 使用。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import requests
from dotenv import dotenv_values

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent
SUPERVISOR_URL = os.getenv("SUPERVISOR_URL", "http://127.0.0.1:8901")
# 报名窗口：每个被 @ 的机器人在自己视角判断「我被 @ 了」，各自 POST 报名，
# supervisor 等这个窗口结束后再统一开圆桌（避免靠 open_id 跨应用比对，那个不可靠）。
JOIN_WINDOW_SECONDS = float(os.getenv("ROUNDTABLE_JOIN_WINDOW", "4.0"))
MAX_PARTICIPANTS = int(os.getenv("ROUNDTABLE_MAX_PARTICIPANTS", "5"))
ROUNDS = int(os.getenv("ROUNDTABLE_ROUNDS", "2"))


@dataclass
class BotIdentity:
    role_key: str
    name: str
    app_id: str
    app_secret: str
    open_id: str


@dataclass
class BotDirectory:
    by_role: dict[str, BotIdentity] = field(default_factory=dict)
    by_open_id: dict[str, BotIdentity] = field(default_factory=dict)

    def add(self, ident: BotIdentity) -> None:
        if not ident.role_key or not ident.app_id:
            return
        self.by_role[ident.role_key] = ident
        if ident.open_id:
            self.by_open_id[ident.open_id] = ident

    def role_of(self, open_id: str) -> str:
        ident = self.by_open_id.get(open_id)
        return ident.role_key if ident else ""

    def get(self, role_key: str) -> BotIdentity | None:
        return self.by_role.get(role_key)


def load_directory(root: Path | None = None) -> BotDirectory:
    """扫描 bots/<role>/.env，构建 role / open_id → 应用身份 的映射。"""
    base = (root or ROOT_DIR) / "bots"
    directory = BotDirectory()
    if not base.exists():
        return directory
    for env_file in sorted(base.glob("*/.env")):
        try:
            values = dotenv_values(env_file)
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取 %s 失败：%s", env_file, exc)
            continue
        role_key = (values.get("BOT_ROLE") or env_file.parent.name or "").strip()
        directory.add(
            BotIdentity(
                role_key=role_key,
                name=(values.get("BOT_NAME") or role_key).strip(),
                app_id=(values.get("FEISHU_APP_ID") or "").strip(),
                app_secret=(values.get("FEISHU_APP_SECRET") or "").strip(),
                open_id=(values.get("FEISHU_BOT_OPEN_ID") or "").strip(),
            )
        )
    logger.info("机器人目录：%d 个应用（%s）", len(directory.by_role), ", ".join(directory.by_role))
    return directory


def _norm_name(raw: str) -> str:
    """把「EDA·产品工程师」「EDA产品助理」这类显示名归一成「产品工程师」「产品助理」。"""
    t = str(raw or "").strip().lower()
    for ch in ("·", "・", "-", "_", ".", " ", "\u3000", "｜", "|", "@"):
        t = t.replace(ch, "")
    if t.startswith("eda"):
        t = t[3:]
    for tail in ("智能体", "机器人", "bot"):
        if t.endswith(tail):
            t = t[: -len(tail)]
    return t


def resolve_participants(
    mention_open_ids: list[str],
    directory: BotDirectory,
    *,
    self_role: str = "",
    mention_names: list[str] | None = None,
) -> list[BotIdentity]:
    """按消息里 @ 的顺序解析参与者，去重并限制数量。"""
    seen: set[str] = set()
    result: list[BotIdentity] = []
    for open_id in mention_open_ids or []:
        ident = directory.by_open_id.get(open_id)
        if not ident or ident.role_key in seen:
            continue
        seen.add(ident.role_key)
        result.append(ident)
    if not result and self_role and directory.get(self_role):
        seen.add(self_role)
        result.append(directory.get(self_role))
    if len(result) < 2:
        # 兜底：open_id 对不上时，按被 @ 的显示名匹配目录里的机器人名（飞书 event 的 id 结构可能因端而异）
        wanted = [w for w in (_norm_name(n) for n in (mention_names or [])) if w]
        chosen = {p.role_key for p in result}
        for raw_name in mention_names or []:
            w = _norm_name(raw_name)
            if not w:
                continue
            for ident in directory.by_role.values():
                if ident.role_key in seen or ident.role_key in chosen:
                    continue
                keys = {_norm_name(ident.name), _norm_name(ident.role_key)}
                if any(k and (w == k or w in k or k in w) for k in keys):
                    seen.add(ident.role_key)
                    chosen.add(ident.role_key)
                    result.append(ident)
                    break
        _ = wanted
    return result[:MAX_PARTICIPANTS]


# ---------------- 机器人进程：把请求投递给 supervisor ----------------


def _post(path: str, payload: dict, timeout: float = 5.0) -> tuple[bool, str]:
    try:
        resp = requests.post(f"{SUPERVISOR_URL}{path}", json=payload, timeout=timeout)
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            return True, data.get("message", "")
        return False, data.get("message") or f"HTTP {resp.status_code}"
    except Exception as exc:  # noqa: BLE001
        logger.warning("圆桌请求投递失败：%s", exc)
        return False, str(exc)


def dispatch(payload: dict, timeout: float = 5.0) -> tuple[bool, str]:
    """旧接口：一次性把 mention 列表交给 supervisor 解析。"""
    return _post("/roundtable", payload, timeout)


def dispatch_join(payload: dict, timeout: float = 5.0) -> tuple[bool, str]:
    """报名制：本机器人只报自己这一个角色，supervisor 汇总后开圆桌。"""
    return _post("/roundtable/join", payload, timeout)


def health() -> dict:
    try:
        resp = requests.get(f"{SUPERVISOR_URL}/health", timeout=2)
        return resp.json() if resp.content else {}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


# ---------------- 提示词（supervisor 使用） ----------------


def turn_prompt(
    *, topic_title: str, transcript: str, round_no: int, total_rounds: int,
    participant_names: list[str], user_text: str,
) -> str:
    if round_no == 1:
        task = (
            "这是第 1 轮：给出你视角下最重要的 2-3 个观点（每个一句话），"
            "可以挑一个别人没提到的角度；不要展开赘述。"
        )
    else:
        task = (
            f"这是第 {round_no}/{total_rounds} 轮：针对前面各位的发言，"
            "指出 1 个你认同但可以强化的点 + 1 个你反对或存疑的点（说明理由），"
            "再补充 1 个新观点。不要重复自己上一轮说过的。"
        )
    return (
        f"【多机器人圆桌｜话题：{topic_title}】\n"
        f"参会角色：{('、'.join(participant_names))}\n"
        f"用户原始诉求：{user_text}\n\n"
        f"到目前为止的发言：\n{transcript or '（你是第一个发言的）'}\n\n"
        f"请你以「{topic_title}」领域的专家身份发言。{task}\n"
        "要求：直接说观点，不要客套、不要复述别人，不超过 200 字；\n"
        "只用业界通用术语和对话里已出现的说法，严禁生造新词、拼接词或自造缩略词，"
        "拿不准就用完整的中文表达，宁可少说一句也不要造词省字；\n"
        "用加粗要点或短列表，不要 Markdown 表格；最后用一句话抛出 1 个尖锐反问，逼用户做取舍。"
    )


def summary_prompt(*, topic_title: str, transcript: str, participant_names: list[str]) -> str:
    return (
        f"【圆桌讨论结束，生成纪要】话题：{topic_title}\n"
        f"参会角色：{('、'.join(participant_names))}\n\n"
        f"完整发言记录：\n{transcript}\n\n"
        "请输出纪要，严格用三个小节：\n"
        "## 结论（3 条以内，可执行）\n"
        "## 关键分歧（2 条以内，写清立场）\n"
        "## 待办 / 下一步（3 条以内，带负责角色或动作）\n"
        "不要复述过程、不要客套，总字数不超过 400 字；\n"
        "沿用讨论中出现的标准术语，严禁生造新词或缩略词。"
    )


def kickoff_text(topic_title: str, participants: list[BotIdentity], rounds: int) -> str:
    names = "、".join(p.name for p in participants)
    return (
        f"🎯 **头脑风暴圆桌**：{topic_title}\n"
        f"参与：{names}｜共 {rounds} 轮\n"
        "依次发言中，请稍候……"
    )


def join_payload_from_message(
    msg, *, title: str, self_role: str, precise: bool, user_text: str | None = None
) -> dict:
    """报名用的 payload：只带自己角色，不依赖跨应用的 open_id 比对。

    precise=True 表示本机器人能准确判断「自己被 @」（bot_open_id 已知且匹配），
    supervisor 会优先采信 precise 报名。

    user_text 是给 supervisor 的完整诉求（可含云文档正文）；title 只做话题标题，
    会被截到 120 字，所以正文不要指望 title 传过去。
    """
    return {
        "chat_id": msg.chat_id,
        "message_id": msg.message_id,
        "title": title,
        "role_key": self_role,
        "sender_id": msg.sender_id,
        "user_text": (user_text or title),
        "precise": bool(precise),
        "expected": max(
            len(getattr(msg, "mention_open_ids", []) or []),
            len(getattr(msg, "mention_names", []) or []),
        ),
        "mention_open_ids": list(getattr(msg, "mention_open_ids", []) or []),
        "mention_names": list(getattr(msg, "mention_names", []) or []),
    }


def payload_from_message(msg, *, title: str, self_role: str) -> dict:
    return {
        "chat_id": msg.chat_id,
        "message_id": msg.message_id,
        "title": title,
        "mention_open_ids": getattr(msg, "mention_open_ids", []) or [],
        "self_role": self_role,
        "sender_id": msg.sender_id,
    }


def dump(directory: BotDirectory) -> str:
    return json.dumps(
        {k: {"name": v.name, "open_id": v.open_id} for k, v in directory.by_role.items()},
        ensure_ascii=False,
        indent=2,
    )
