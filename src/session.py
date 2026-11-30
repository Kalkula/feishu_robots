"""会话管理：按 (群, 用户, 角色) 保存多轮历史。

现在改为 SQLite 持久化（data/brainstorm.db 的 sessions 表）：
  - 机器人重启后记忆不丢；
  - 头脑风暴 / 圆桌要跨进程共享上下文，共用同一个库最省事；
  - 仍然保留 TTL 与轮数上限，控制上下文长度与存储大小。
"""
from __future__ import annotations

import logging

from .store import Store, get_store

logger = logging.getLogger(__name__)


class SessionStore:
    """线程安全的持久会话存储。

    会话 key = (chat_id, sender_id, role_key)
    即：同一个人、在同一个群、跟同一个角色，各自有独立的多轮上下文。
    """

    def __init__(self, ttl_seconds: int, max_rounds: int, store: Store | None = None):
        self.ttl = ttl_seconds
        # 保留 max_rounds 轮 = max_rounds*2 条消息
        self.max_messages = max(2, max_rounds * 2)
        self.store = store or get_store()

    @staticmethod
    def make_key(chat_id: str, sender_id: str, role_key: str) -> str:
        return f"{chat_id}|{sender_id}|{role_key}"

    def get(self, key: str) -> list[dict]:
        messages = self.store.get_session(key, ttl_seconds=self.ttl)
        if not messages:
            return []
        # 只保留最近 N 条
        return messages[-self.max_messages :]

    def append(self, key: str, user_text: str, assistant_text: str) -> None:
        messages = self.store.get_session(key, ttl_seconds=self.ttl)
        messages.extend(
            [
                {"role": "user", "content": user_text},
                {"role": "assistant", "content": assistant_text},
            ]
        )
        self.store.put_session(key, messages[-self.max_messages :])

    def clear(self, key: str) -> None:
        self.store.clear_session(key)
        logger.debug("已清空会话：%s", key)

    def clear_by_prefix(self, prefix: str) -> int:
        """清空所有以 prefix 开头的会话，返回清空数量（/reset 用）。"""
        return self.store.clear_sessions_by_prefix(prefix)

    def prune(self) -> None:
        self.store.prune_sessions(self.ttl)
