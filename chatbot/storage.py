"""SQLite persistence: users, per-chat conversation history, long-term memory."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

import aiosqlite

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id        INTEGER PRIMARY KEY,
    first_name     TEXT    DEFAULT '',
    username       TEXT    DEFAULT '',
    persona        TEXT    DEFAULT '',
    profile        TEXT    DEFAULT '',
    nickname       TEXT    DEFAULT '',
    msg_count      INTEGER DEFAULT 0,
    nudges_on      INTEGER DEFAULT 1,
    blocked        INTEGER DEFAULT 0,
    last_user_at   REAL    DEFAULT 0,
    last_bot_at    REAL    DEFAULT 0,
    last_nudge_at  REAL    DEFAULT 0,
    created_at     REAL    DEFAULT 0
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id     INTEGER PRIMARY KEY,
    summary     TEXT    DEFAULT '',
    persona     TEXT    DEFAULT '',
    is_group    INTEGER DEFAULT 0,
    since_summary INTEGER DEFAULT 0,
    welcome_on  INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id  INTEGER NOT NULL,
    role     TEXT    NOT NULL,
    name     TEXT    DEFAULT '',
    content  TEXT    NOT NULL,
    ts       REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id, id);
"""


@dataclass
class UserRow:
    user_id: int
    first_name: str
    username: str
    persona: str
    profile: str
    nickname: str
    msg_count: int
    nudges_on: bool
    blocked: bool
    last_user_at: float
    last_bot_at: float
    last_nudge_at: float
    created_at: float


@dataclass
class Turn:
    role: str  # "user" | "assistant"
    content: str
    name: str = ""
    ts: float = 0.0


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.executescript(SCHEMA)
        # Safe migration for existing DBs created before welcome_on existed.
        try:
            await self._db.execute("ALTER TABLE chats ADD COLUMN welcome_on INTEGER DEFAULT 0")
        except Exception:
            pass
        await self._db.commit()

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    @property
    def db(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("Store not opened")
        return self._db

    # ---------------------------------------------------------------- users
    async def upsert_user(self, user_id: int, first_name: str, username: str) -> UserRow:
        now = time.time()
        await self.db.execute(
            """INSERT INTO users(user_id, first_name, username, created_at)
               VALUES(?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 first_name=excluded.first_name, username=excluded.username""",
            (user_id, first_name or "", username or "", now),
        )
        await self.db.commit()
        user = await self.get_user(user_id)
        assert user is not None
        return user

    async def get_user(self, user_id: int) -> UserRow | None:
        async with self.db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        d["nudges_on"] = bool(d["nudges_on"])
        d["blocked"] = bool(d["blocked"])
        return UserRow(**d)

    async def set_user_field(self, user_id: int, field: str, value: object) -> None:
        allowed = {
            "persona", "profile", "nickname", "nudges_on", "blocked",
            "last_user_at", "last_bot_at", "last_nudge_at",
        }
        if field not in allowed:
            raise ValueError(f"field not allowed: {field}")
        await self.db.execute(f"UPDATE users SET {field}=? WHERE user_id=?", (value, user_id))  # noqa: S608
        await self.db.commit()

    async def touch_user_message(self, user_id: int) -> None:
        await self.db.execute(
            "UPDATE users SET msg_count=msg_count+1, last_user_at=? WHERE user_id=?",
            (time.time(), user_id),
        )
        await self.db.commit()

    async def nudge_candidates(self, idle_seconds: float) -> list[UserRow]:
        cutoff = time.time() - idle_seconds
        async with self.db.execute(
            """SELECT * FROM users
               WHERE nudges_on=1 AND blocked=0 AND msg_count>=4
                 AND last_user_at>0 AND last_user_at<?
                 AND last_nudge_at<last_user_at""",
            (cutoff,),
        ) as cur:
            rows = await cur.fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["nudges_on"] = bool(d["nudges_on"])
            d["blocked"] = bool(d["blocked"])
            out.append(UserRow(**d))
        return out

    async def all_user_ids(self) -> list[int]:
        async with self.db.execute("SELECT user_id FROM users WHERE blocked=0") as cur:
            return [r[0] for r in await cur.fetchall()]

    async def stats(self) -> dict[str, int]:
        out: dict[str, int] = {}
        day_ago = time.time() - 86400
        queries = {
            "users": "SELECT COUNT(*) FROM users",
            "active_24h": f"SELECT COUNT(*) FROM users WHERE last_user_at>{day_ago}",  # noqa: S608
            "messages": "SELECT COUNT(*) FROM messages",
            "groups": "SELECT COUNT(*) FROM chats WHERE is_group=1",
        }
        for key, sql in queries.items():
            async with self.db.execute(sql) as cur:
                row = await cur.fetchone()
                out[key] = int(row[0]) if row else 0
        return out

    # ---------------------------------------------------------------- chats
    async def ensure_chat(self, chat_id: int, is_group: bool) -> None:
        await self.db.execute(
            "INSERT OR IGNORE INTO chats(chat_id, is_group) VALUES(?,?)",
            (chat_id, int(is_group)),
        )
        await self.db.commit()

    async def get_chat(self, chat_id: int) -> dict[str, object]:
        async with self.db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else {"chat_id": chat_id, "summary": "", "persona": "",
                                      "is_group": 0, "since_summary": 0, "welcome_on": 0}

    async def set_chat_summary(self, chat_id: int, summary: str) -> None:
        await self.db.execute(
            "UPDATE chats SET summary=?, since_summary=0 WHERE chat_id=?", (summary, chat_id)
        )
        await self.db.commit()

    async def set_chat_persona(self, chat_id: int, persona: str) -> None:
        await self.db.execute("UPDATE chats SET persona=? WHERE chat_id=?", (persona, chat_id))
        await self.db.commit()

    async def set_chat_welcome(self, chat_id: int, enabled: bool) -> None:
        await self.db.execute(
            "UPDATE chats SET welcome_on=? WHERE chat_id=?", (int(enabled), chat_id)
        )
        await self.db.commit()

    # ------------------------------------------------------------- messages
    async def add_message(self, chat_id: int, role: str, content: str, name: str = "") -> None:
        await self.db.execute(
            "INSERT INTO messages(chat_id, role, name, content, ts) VALUES(?,?,?,?,?)",
            (chat_id, role, name, content, time.time()),
        )
        await self.db.execute(
            "UPDATE chats SET since_summary=since_summary+1 WHERE chat_id=?", (chat_id,)
        )
        await self.db.commit()

    async def recent(self, chat_id: int, limit: int) -> list[Turn]:
        async with self.db.execute(
            "SELECT role, content, name, ts FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [Turn(r["role"], r["content"], r["name"], r["ts"]) for r in reversed(rows)]

    async def clear_chat(self, chat_id: int) -> None:
        await self.db.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))
        await self.db.execute(
            "UPDATE chats SET summary='', since_summary=0 WHERE chat_id=?", (chat_id,)
        )
        await self.db.commit()

    async def prune(self, chat_id: int, keep: int) -> None:
        await self.db.execute(
            """DELETE FROM messages WHERE chat_id=? AND id NOT IN (
                 SELECT id FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?)""",
            (chat_id, chat_id, keep),
        )
        await self.db.commit()
