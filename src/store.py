"""共享 SQLite 存储：话题、话题消息、持久会话、协作占位。

为什么单独一个库（data/brainstorm.db）：
  - 12 个机器人是 12 个独立进程，各自内存互不可见；
  - 「头脑风暴」「圆桌」这类跨进程/跨轮的讨论必须共享上下文，
    所以把讨论内容和会话历史落到同一个 SQLite 里（WAL 模式，多进程安全）。
  - supervisor 与各机器人进程都 `Store()` 打开同一个文件即可。

约定：所有写操作都是「短事务 + busy_timeout」，出错只记日志不抛异常，
      绝不能因为存储问题影响机器人正常收发消息。
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB = Path(os.getenv("BRAINSTORM_DB", str(ROOT_DIR / "data" / "brainstorm.db")))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id           TEXT PRIMARY KEY,
    chat_id      TEXT NOT NULL,
    title        TEXT NOT NULL,
    mode         TEXT NOT NULL DEFAULT 'brainstorm',   -- brainstorm | roundtable
    status       TEXT NOT NULL DEFAULT 'open',         -- open | closed
    host_role    TEXT NOT NULL DEFAULT '',
    participants TEXT NOT NULL DEFAULT '[]',           -- json: ["product","layout"]
    created_by   TEXT NOT NULL DEFAULT '',
    rounds       INTEGER NOT NULL DEFAULT 0,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_topics_chat ON topics(chat_id, status);

CREATE TABLE IF NOT EXISTS topic_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id   TEXT NOT NULL,
    role_key   TEXT NOT NULL,
    is_bot     INTEGER NOT NULL DEFAULT 0,
    sender_id  TEXT NOT NULL DEFAULT '',
    content    TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_topic_messages ON topic_messages(topic_id, id);

CREATE TABLE IF NOT EXISTS sessions (
    key        TEXT PRIMARY KEY,
    messages   TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS claims (
    key        TEXT PRIMARY KEY,
    created_at REAL NOT NULL
);
"""


class Store:
    """线程内共享连接（sqlite3 连接不跨线程），跨线程各自建连接。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else DEFAULT_DB
        self._local = threading.local()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:  # noqa: BLE001
            logger.warning("创建存储目录失败：%s", exc)
        self._init()

    # ---------- 连接 ----------

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.path), timeout=15, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=15000")
            conn.executescript(_SCHEMA)
            self._local.conn = conn
        return conn

    def _init(self) -> None:
        try:
            self._conn()
        except Exception as exc:  # noqa: BLE001
            logger.warning("初始化存储失败（不影响对话）：%s", exc)

    def _exec(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        try:
            cur = self._conn().execute(sql, args)
            return cur.fetchall()
        except Exception as exc:  # noqa: BLE001
            logger.warning("存储操作失败：%s", exc)
            return []

    # ---------- 话题 ----------

    def create_topic(
        self,
        chat_id: str,
        title: str,
        *,
        mode: str = "brainstorm",
        host_role: str = "",
        participants: list[str] | None = None,
        created_by: str = "",
        rounds: int = 0,
    ) -> str:
        tid = uuid.uuid4().hex[:12]
        now = time.time()
        self._exec(
            "INSERT INTO topics(id, chat_id, title, mode, status, host_role, participants,"
            " created_by, rounds, created_at, updated_at)"
            " VALUES(?,?,?,?,'open',?,?,?,?,?,?)",
            (
                tid,
                chat_id,
                title,
                mode,
                host_role,
                json.dumps(participants or [], ensure_ascii=False),
                created_by,
                rounds,
                now,
                now,
            ),
        )
        return tid

    def get_topic(self, topic_id: str) -> dict[str, Any] | None:
        rows = self._exec("SELECT * FROM topics WHERE id=?", (topic_id,))
        return _topic_row(rows[0]) if rows else None

    def active_topic(self, chat_id: str, role_key: str = "") -> dict[str, Any] | None:
        """取该群当前进行中的话题；给了 role_key 时优先取包含该角色的话题。"""
        rows = self._exec(
            "SELECT * FROM topics WHERE chat_id=? AND status='open'"
            " ORDER BY updated_at DESC LIMIT 10",
            (chat_id,),
        )
        topics = [_topic_row(r) for r in rows]
        if not topics:
            return None
        if role_key:
            for t in topics:
                if role_key in (t.get("participants") or []) or not t["participants"]:
                    return t
        return topics[0]

    def update_topic(self, topic_id: str, **fields: Any) -> None:
        allowed = {"title", "status", "host_role", "participants", "rounds"}
        sets, args = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            sets.append(f"{key}=?")
            args.append(json.dumps(value, ensure_ascii=False) if key == "participants" else value)
        if not sets:
            return
        sets.append("updated_at=?")
        args.extend([time.time(), topic_id])
        self._exec(f"UPDATE topics SET {', '.join(sets)} WHERE id=?", tuple(args))

    def close_topic(self, topic_id: str) -> None:
        self.update_topic(topic_id, status="closed")

    # ---------- 话题消息 ----------

    def add_message(
        self,
        topic_id: str,
        role_key: str,
        content: str,
        *,
        is_bot: bool = False,
        sender_id: str = "",
    ) -> None:
        now = time.time()
        self._exec(
            "INSERT INTO topic_messages(topic_id, role_key, is_bot, sender_id, content, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (topic_id, role_key, 1 if is_bot else 0, sender_id, content, now),
        )
        self._exec("UPDATE topics SET updated_at=? WHERE id=?", (now, topic_id))

    def messages(self, topic_id: str, limit: int = 60) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT * FROM topic_messages WHERE topic_id=? ORDER BY id DESC LIMIT ?",
            (topic_id, limit),
        )
        items = [
            {
                "role_key": r["role_key"],
                "is_bot": bool(r["is_bot"]),
                "sender_id": r["sender_id"],
                "content": r["content"],
                "created_at": r["created_at"],
            }
            for r in reversed(rows)
        ]
        return items

    def transcript(self, topic_id: str, limit: int = 40, name_of=None) -> str:
        """把话题消息拼成可读记录，供 LLM 参考。"""
        lines = []
        for m in self.messages(topic_id, limit):
            who = name_of(m["role_key"]) if name_of else m["role_key"]
            tag = "🤖" if m["is_bot"] else "👤"
            lines.append(f"{tag} {who}：{m['content']}")
        return "\n".join(lines)

    def count_messages(self, topic_id: str) -> int:
        rows = self._exec(
            "SELECT COUNT(*) AS c FROM topic_messages WHERE topic_id=?", (topic_id,)
        )
        return int(rows[0]["c"]) if rows else 0

    # ---------- 持久会话（普通对话也用它，重启不丢记忆） ----------

    def get_session(self, key: str, ttl_seconds: int = 0) -> list[dict]:
        rows = self._exec("SELECT * FROM sessions WHERE key=?", (key,))
        if not rows:
            return []
        if ttl_seconds and time.time() - rows[0]["updated_at"] > ttl_seconds:
            self._exec("DELETE FROM sessions WHERE key=?", (key,))
            return []
        try:
            return json.loads(rows[0]["messages"])
        except Exception:  # noqa: BLE001
            return []

    def put_session(self, key: str, messages: list[dict]) -> None:
        self._exec(
            "INSERT INTO sessions(key, messages, updated_at) VALUES(?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET messages=excluded.messages, updated_at=excluded.updated_at",
            (key, json.dumps(messages, ensure_ascii=False), time.time()),
        )

    def clear_session(self, key: str) -> int:
        self._exec("DELETE FROM sessions WHERE key=?", (key,))
        return 1

    def clear_sessions_by_prefix(self, prefix: str) -> int:
        rows = self._exec(
            "SELECT COUNT(*) AS c FROM sessions WHERE key LIKE ?", (prefix + "%",)
        )
        n = int(rows[0]["c"]) if rows else 0
        self._exec("DELETE FROM sessions WHERE key LIKE ?", (prefix + "%",))
        return n

    def prune_sessions(self, ttl_seconds: int) -> None:
        if ttl_seconds <= 0:
            return
        self._exec("DELETE FROM sessions WHERE updated_at < ?", (time.time() - ttl_seconds,))

    # ---------- 协作占位（去重 / 一次性任务） ----------

    def claim(self, key: str) -> bool:
        """抢占一个 key：第一次返回 True，之后返回 False（幂等去重）。"""
        try:
            self._conn().execute(
                "INSERT INTO claims(key, created_at) VALUES(?,?)", (key, time.time())
            )
            return True
        except sqlite3.IntegrityError:
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning("claim 失败（按未占用处理）：%s", exc)
            return True


def _topic_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["participants"] = json.loads(d.get("participants") or "[]")
    except Exception:  # noqa: BLE001
        d["participants"] = []
    return d


# 进程内共享单例（每个进程一份对象，底层是同一个文件）
_default: Store | None = None


def get_store() -> Store:
    global _default
    if _default is None:
        _default = Store()
    return _default
