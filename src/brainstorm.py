"""头脑风暴模式（单机器人深聊）。

用法（在群里 @ 任意机器人）：
    @产品 头脑风暴：下一代 PEX 架构怎么设计
    @产品 /bs 下一代 PEX 架构怎么设计
    @产品 /bs note        # 生成纪要（不结束）
    @产品 /bs end         # 生成纪要并结束话题
    @产品 /bs             # 帮助

为什么单独一个模式：
  - 普通对话是「一问一答 + 每群每人每角色 10 轮记忆」，聊长会失忆；
  - 头脑风暴把整场讨论存进共享库（topics/topic_messages），每轮都带全量记录，
    并强制模型先「复述共识/分歧」再给新观点，避免来回重复。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from .config import Role, Settings
from .llm import LLMClient
from .store import Store

logger = logging.getLogger(__name__)

# 「/bs xxx」「bs xxx」
_SLASH = re.compile(r"^\s*/(?:bs|brainstorm)\b\s*(.*)$", re.IGNORECASE | re.DOTALL)
# 「bs xxx」宽松写法（不带斜杠）
_BARE = re.compile(r"^\s*(?:bs|brainstorm)\b[\s：:，,]*(.*)$", re.IGNORECASE | re.DOTALL)

KEYWORDS = ("头脑风暴", "脑暴", "圆桌")

HELP_TEXT = """🧠 **头脑风暴模式**

• `@我 头脑风暴：<话题>` 开始一场讨论
• 之后直接 @ 我继续聊，我会先总结共识/分歧再给新观点
• `/bs note` 生成纪要（结论 / 分歧 / 待办）
• `/bs end` 生成纪要并结束本场
• `/bs` 查看本帮助
• 想拉其他角色一起：`@产品 @架构 @测试 头脑风暴：<话题>`（多机器人圆桌）"""


@dataclass
class BSCommand:
    action: str = "none"  # none | start | note | end | help
    title: str = ""


def parse_command(text: str) -> BSCommand:
    """识别头脑风暴指令；不是指令时返回 action='none'。"""
    raw = (text or "").strip()
    if not raw:
        return BSCommand()
    m = _SLASH.match(raw) or _BARE.match(raw)
    rest = m.group(1).strip() if m else ""
    if not m:
        # 自然语言：以「头脑风暴」开头 / 「开始头脑风暴」
        low = raw
        for kw in ("头脑风暴", "脑暴"):
            pos = low.find(kw)
            if pos in (0, 2) and pos <= 2:  # 允许「开始头脑风暴」
                rest = low[pos + len(kw) :].lstrip("：:，, 、").strip()
                m = True
                break
        if not m:
            return BSCommand()
    low = rest.lower()
    if low in ("", "help", "帮助", "?", "？"):
        return BSCommand("help")
    if low in ("note", "纪要", "总结", "summary"):
        return BSCommand("note")
    if low in ("end", "结束", "close", "stop", "收工"):
        return BSCommand("end")
    return BSCommand("start", rest)


def is_roundtable_trigger(text: str) -> bool:
    """多机器人圆桌触发：文本里出现头脑风暴/圆桌关键词，或 /rt 开头。"""
    raw = (text or "").strip()
    if raw.lower().startswith(("/rt", "/roundtable")):
        return True
    return any(kw in raw for kw in KEYWORDS)


def _condense(text: str, limit: int = 2000) -> str:
    """落库用的精简版：完整输入可能有上万字云文档正文，别让它灌进每轮 transcript。"""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}…（原文共 {len(text)} 字，此处仅存前 {limit} 字）"


class Brainstorm:
    def __init__(self, settings: Settings, llm: LLMClient, store: Store, reply_fn):
        self.settings = settings
        self.llm = llm
        self.store = store
        self.reply = reply_fn  # reply(message_id, text) -> bool

    # ---------- 小工具 ----------

    def _role(self, key: str) -> Role:
        return self.settings.get_role(key) or self.settings.default_role_obj

    def name_of(self, key: str) -> str:
        return self._role(key).name

    def _say(self, message_id: str, role_key: str, text: str) -> None:
        self.reply(message_id, f"*{self.name_of(role_key)}* · 🧠\n{text}")

    # ---------- 指令入口 ----------

    def has_active(self, chat_id: str, role_key: str) -> bool:
        """该群是否有进行中的头脑风暴（本角色参与）。"""
        return bool(self.store.active_topic(chat_id, role_key))

    def handle(self, msg, role: Role, cmd: BSCommand, user_input: str | None = None) -> bool:
        """处理 /bs 指令；返回 True 表示已处理。

        user_input 是调用方组装好的完整输入（含云文档正文/附件抽取文本），
        只有开场（start）用得到；其它动作传 None 即可。
        """
        if cmd.action == "help":
            self.reply(msg.message_id, HELP_TEXT)
            return True
        if cmd.action == "start":
            self.start(msg, role, cmd.title, user_input=user_input)
            return True
        if cmd.action == "note":
            ok = self.note(msg, role)
            if not ok:
                self.reply(msg.message_id, "当前没有进行中的头脑风暴，先发 `@我 头脑风暴：<话题>` 开始。")
            return True
        if cmd.action == "end":
            ok = self.end(msg, role)
            if not ok:
                self.reply(msg.message_id, "当前没有进行中的头脑风暴，先发 `@我 头脑风暴：<话题>` 开始。")
            return True
        return False

    # ---------- 开始 ----------

    def start(
        self, msg, role: Role, title: str, user_input: str | None = None
    ) -> None:
        title = (title or "").strip()[:120] or "未命名话题"
        # 完整输入可能含上万字云文档正文：发给模型，但落库只存精简版，避免 transcript 膨胀
        body = (user_input or "").strip()
        stored = _condense(body or title)
        old = self.store.active_topic(msg.chat_id, role.key)
        if old:
            self.store.close_topic(old["id"])
        topic_id = self.store.create_topic(
            msg.chat_id,
            title,
            mode="brainstorm",
            host_role=role.key,
            participants=[role.key],
            created_by=msg.sender_id,
            rounds=0,
        )
        self.store.add_message(topic_id, "user", stored, is_bot=False, sender_id=msg.sender_id)
        prompt = f"【头脑风暴开始】话题：{title}\n"
        if body and body != title:
            prompt += f"\n用户提供的原始材料（消息正文/云文档/附件内容）：\n{body}\n"
        prompt += (
            "请以你的专业身份：\n"
            "1) 用一句话复述你对话题的理解（确认对齐）；\n"
            "2) 给出 3 个不同切入方向，每个一句话；\n"
            "3) 最后必须抛出 1 个尖锐的反问，逼用户做产品取舍（优先级/精度 vs 速度 之类）。\n"
            "总字数不超过 300 字，不要客套；用加粗要点和短列表，不要 Markdown 表格。\n"
            "只用通用术语和对话里已有的说法，严禁生造新词或自造缩略词，字数不够就少讲一点。"
        )
        try:
            answer = self.llm.chat(role, [], prompt)
        except Exception as exc:  # noqa: BLE001
            logger.exception("头脑风暴开场失败：%s", exc)
            self.reply(msg.message_id, f"❌ 头脑风暴开场失败：{exc}")
            return
        self.store.add_message(topic_id, role.key, answer, is_bot=True)
        self._say(
            msg.message_id,
            role.key,
            f"**话题**：{title}\n\n{answer}\n\n"
            "（继续说你的想法即可；`/bs note` 出纪要，`/bs end` 结束）",
        )

    # ---------- 每轮 ----------

    def turn(self, msg, role: Role, text: str) -> bool:
        """话题进行中：把用户这轮发言接上生产回复。返回 False 表示无活跃话题。"""
        topic = self.store.active_topic(msg.chat_id, role.key)
        if not topic:
            return False
        transcript = self.store.transcript(topic["id"], 40, self.name_of)
        prompt = (
            f"【头脑风暴进行中】话题：{topic['title']}\n\n"
            f"截至目前的讨论记录：\n{transcript}\n\n"
            f"用户最新发言：{text}\n\n"
            "请：1) 先用 1-2 句概括「已达成的共识 / 主要分歧」；\n"
            "2) 再给 1-2 个新观点，必须推进讨论，不要复述别人说过的；\n"
            "3) 如合适，补充一个风险、反例或数据点；\n"
            "4) 结尾必须抛出 1 个尖锐的反问，逼用户做取舍。\n"
            "总字数不超过 300 字；用加粗要点和短列表，不要 Markdown 表格、不要复述整段讨论。\n"
            "只用通用术语和讨论里已有的说法，严禁生造新词或自造缩略词，字数不够就少讲一点。"
        )
        self.store.add_message(topic["id"], "user", _condense(text), is_bot=False, sender_id=msg.sender_id)
        try:
            answer = self.llm.chat(role, [], prompt)
        except Exception as exc:  # noqa: BLE001
            logger.exception("头脑风暴轮次失败：%s", exc)
            self.reply(msg.message_id, f"❌ 本轮生成失败：{exc}")
            return True
        self.store.add_message(topic["id"], role.key, answer, is_bot=True)
        self.store.update_topic(topic["id"], rounds=(topic.get("rounds") or 0) + 1)
        self._say(msg.message_id, role.key, answer)
        return True

    # ---------- 纪要 ----------

    def _summary(self, role: Role, topic: dict) -> str:
        transcript = self.store.transcript(topic["id"], 80, self.name_of)
        prompt = (
            f"【生成头脑风暴纪要】话题：{topic['title']}\n\n"
            f"完整讨论记录：\n{transcript}\n\n"
            "请输出会议纪要，严格用下面三个小节：\n"
            "## 结论（3 条以内，具体可执行）\n"
            "## 关键分歧（2 条以内，写清双方立场）\n"
            "## 待办 / 下一步（3 条以内，带负责角色或动作）\n"
            "不要复述过程，不要客套。"
        )
        return self.llm.chat(role, [], prompt)

    def note(self, msg, role: Role) -> bool:
        topic = self.store.active_topic(msg.chat_id, role.key)
        if not topic:
            return False
        try:
            summary = self._summary(role, topic)
        except Exception as exc:  # noqa: BLE001
            logger.exception("生成纪要失败：%s", exc)
            self.reply(msg.message_id, f"❌ 生成纪要失败：{exc}")
            return True
        self.store.add_message(topic["id"], role.key, "【纪要】\n" + summary, is_bot=True)
        self._say(msg.message_id, role.key, f"📋 **纪要** · {topic['title']}\n\n{summary}")
        return True

    def end(self, msg, role: Role) -> bool:
        topic = self.store.active_topic(msg.chat_id, role.key)
        if not topic:
            return False
        try:
            summary = self._summary(role, topic)
        except Exception as exc:  # noqa: BLE001
            logger.exception("结束话题时生成纪要失败：%s", exc)
            summary = "（纪要生成失败，但话题已结束）"
        self.store.add_message(topic["id"], role.key, "【最终纪要】\n" + summary, is_bot=True)
        self.store.close_topic(topic["id"])
        self._say(
            msg.message_id,
            role.key,
            f"🏁 **头脑风暴结束** · {topic['title']}\n\n{summary}\n\n"
            "（下一次要再聊，重新发 `@我 头脑风暴：<新话题>`）",
        )
        return True
