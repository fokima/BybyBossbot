"""Persistence layer: MongoDB (when MONGO_URI is set) with SQLite fallback."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiosqlite

try:
    from pymongo import MongoClient
except ImportError:  # pragma: no cover
    MongoClient = None  # type: ignore[assignment]

logger = logging.getLogger("chatbot.storage")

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
    welcome_on  INTEGER DEFAULT 1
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
CREATE TABLE IF NOT EXISTS reminders (
    id         TEXT    PRIMARY KEY,
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    user_name  TEXT    DEFAULT '',
    text       TEXT    NOT NULL,
    due_at     REAL    NOT NULL,
    done       INTEGER DEFAULT 0,
    created_at REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reminders_due ON reminders(done, due_at);
"""

_ALLOWED_USER_FIELDS = {
    "persona", "profile", "nickname", "nudges_on", "blocked",
    "last_user_at", "last_bot_at", "last_nudge_at",
}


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


@dataclass
class ReminderRow:
    id: str
    chat_id: int
    user_id: int
    user_name: str
    text: str
    due_at: float
    done: bool
    created_at: float


def _doc_to_user(doc: dict[str, Any]) -> UserRow:
    return UserRow(
        user_id=int(doc["user_id"]),
        first_name=str(doc.get("first_name", "")),
        username=str(doc.get("username", "")),
        persona=str(doc.get("persona", "")),
        profile=str(doc.get("profile", "")),
        nickname=str(doc.get("nickname", "")),
        msg_count=int(doc.get("msg_count", 0)),
        nudges_on=bool(doc.get("nudges_on", True)),
        blocked=bool(doc.get("blocked", False)),
        last_user_at=float(doc.get("last_user_at", 0.0)),
        last_bot_at=float(doc.get("last_bot_at", 0.0)),
        last_nudge_at=float(doc.get("last_nudge_at", 0.0)),
        created_at=float(doc.get("created_at", 0.0)),
    )


class Store:
    def __init__(self, path: Path, *, mongo_uri: str = "", mongo_db: str = "tgchatbot") -> None:
        self.path = path
        self.mongo_uri = mongo_uri.strip()
        self.mongo_db_name = mongo_db.strip() or "tgchatbot"
        self._db: aiosqlite.Connection | None = None
        self._mongo_client: Any = None
        self._mdb: Any = None

    @property
    def is_mongo(self) -> bool:
        return self._mdb is not None

    async def open(self) -> None:
        if self.mongo_uri and MongoClient is not None:
            try:
                client = await asyncio.to_thread(
                    self._connect_mongo, self.mongo_uri, self.mongo_db_name
                )
                self._mongo_client = client
                self._mdb = client[self.mongo_db_name]
                logger.info("Connected to MongoDB database: %s", self.mongo_db_name)
                return
            except Exception as exc:
                logger.warning("MongoDB connection failed (%s); falling back to SQLite.", exc)
                self._mongo_client = None
                self._mdb = None

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.executescript(SCHEMA)
        try:
            await self._db.execute("ALTER TABLE chats ADD COLUMN welcome_on INTEGER DEFAULT 1")
        except Exception:
            pass
        await self._db.commit()

    @staticmethod
    def _connect_mongo(uri: str, db_name: str) -> Any:
        client = MongoClient(uri, serverSelectionTimeoutMS=5000)
        client.admin.command("ping")
        db = client[db_name]
        db.users.create_index("user_id", unique=True)
        db.chats.create_index("chat_id", unique=True)
        db.messages.create_index([("chat_id", 1), ("_id", 1)])
        db.reminders.create_index([("done", 1), ("due_at", 1)])
        return client

    async def close(self) -> None:
        if self._mongo_client is not None:
            self._mongo_client.close()
            self._mongo_client = None
            self._mdb = None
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
        if self.is_mongo:
            def _op() -> UserRow:
                self._mdb.users.update_one(
                    {"user_id": user_id},
                    {
                        "$set": {"first_name": first_name or "", "username": username or ""},
                        "$setOnInsert": {
                            "user_id": user_id,
                            "persona": "",
                            "profile": "",
                            "nickname": "",
                            "msg_count": 0,
                            "nudges_on": True,
                            "blocked": False,
                            "last_user_at": 0.0,
                            "last_bot_at": 0.0,
                            "last_nudge_at": 0.0,
                            "created_at": now,
                        },
                    },
                    upsert=True,
                )
                doc = self._mdb.users.find_one({"user_id": user_id})
                assert doc is not None
                return _doc_to_user(doc)

            return await asyncio.to_thread(_op)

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
        if self.is_mongo:
            doc = await asyncio.to_thread(self._mdb.users.find_one, {"user_id": user_id})
            return _doc_to_user(doc) if doc else None

        async with self.db.execute("SELECT * FROM users WHERE user_id=?", (user_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        d = dict(row)
        d["nudges_on"] = bool(d["nudges_on"])
        d["blocked"] = bool(d["blocked"])
        return UserRow(**d)

    async def set_user_field(self, user_id: int, field: str, value: object) -> None:
        if field not in _ALLOWED_USER_FIELDS:
            raise ValueError(f"field not allowed: {field}")
        if self.is_mongo:
            val: object = bool(value) if field in {"nudges_on", "blocked"} else value
            await asyncio.to_thread(
                self._mdb.users.update_one, {"user_id": user_id}, {"$set": {field: val}}
            )
            return

        await self.db.execute(f"UPDATE users SET {field}=? WHERE user_id=?", (value, user_id))  # noqa: S608
        await self.db.commit()

    async def touch_user_message(self, user_id: int) -> None:
        if self.is_mongo:
            await asyncio.to_thread(
                self._mdb.users.update_one,
                {"user_id": user_id},
                {"$inc": {"msg_count": 1}, "$set": {"last_user_at": time.time()}},
            )
            return

        await self.db.execute(
            "UPDATE users SET msg_count=msg_count+1, last_user_at=? WHERE user_id=?",
            (time.time(), user_id),
        )
        await self.db.commit()

    async def nudge_candidates(self, idle_seconds: float) -> list[UserRow]:
        cutoff = time.time() - idle_seconds
        if self.is_mongo:
            def _op() -> list[UserRow]:
                cur = self._mdb.users.find({
                    "nudges_on": {"$in": [True, 1]},
                    "blocked": {"$in": [False, 0]},
                    "msg_count": {"$gte": 4},
                    "last_user_at": {"$gt": 0, "$lt": cutoff},
                    "$expr": {"$lt": ["$last_nudge_at", "$last_user_at"]},
                })
                return [_doc_to_user(d) for d in cur]

            return await asyncio.to_thread(_op)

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
        if self.is_mongo:
            def _op() -> list[int]:
                cur = self._mdb.users.find({"blocked": {"$in": [False, 0]}}, {"user_id": 1})
                return [int(d["user_id"]) for d in cur]

            return await asyncio.to_thread(_op)

        async with self.db.execute("SELECT user_id FROM users WHERE blocked=0") as cur:
            return [r[0] for r in await cur.fetchall()]

    async def stats(self) -> dict[str, int]:
        day_ago = time.time() - 86400
        if self.is_mongo:
            def _op() -> dict[str, int]:
                return {
                    "users": self._mdb.users.count_documents({}),
                    "active_24h": self._mdb.users.count_documents({"last_user_at": {"$gt": day_ago}}),
                    "messages": self._mdb.messages.count_documents({}),
                    "groups": self._mdb.chats.count_documents({"is_group": {"$in": [True, 1]}}),
                }

            return await asyncio.to_thread(_op)

        out: dict[str, int] = {}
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
        if self.is_mongo:
            await asyncio.to_thread(
                self._mdb.chats.update_one,
                {"chat_id": chat_id},
                {
                    "$setOnInsert": {
                        "chat_id": chat_id,
                        "summary": "",
                        "persona": "",
                        "is_group": int(is_group),
                        "since_summary": 0,
                        "welcome_on": 1,
                    }
                },
                upsert=True,
            )
            return

        await self.db.execute(
            "INSERT OR IGNORE INTO chats(chat_id, is_group) VALUES(?,?)",
            (chat_id, int(is_group)),
        )
        await self.db.commit()

    async def get_chat(self, chat_id: int) -> dict[str, object]:
        default: dict[str, object] = {
            "chat_id": chat_id, "summary": "", "persona": "",
            "is_group": 0, "since_summary": 0, "welcome_on": 1,
        }
        if self.is_mongo:
            doc = await asyncio.to_thread(self._mdb.chats.find_one, {"chat_id": chat_id})
            if not doc:
                return default
            return {**default, **{k: v for k, v in doc.items() if k != "_id"}}

        async with self.db.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)) as cur:
            row = await cur.fetchone()
        return dict(row) if row else default

    async def set_chat_summary(self, chat_id: int, summary: str) -> None:
        if self.is_mongo:
            await asyncio.to_thread(
                self._mdb.chats.update_one,
                {"chat_id": chat_id},
                {"$set": {"summary": summary, "since_summary": 0}},
            )
            return

        await self.db.execute(
            "UPDATE chats SET summary=?, since_summary=0 WHERE chat_id=?", (summary, chat_id)
        )
        await self.db.commit()

    async def set_chat_persona(self, chat_id: int, persona: str) -> None:
        if self.is_mongo:
            await asyncio.to_thread(
                self._mdb.chats.update_one,
                {"chat_id": chat_id},
                {"$set": {"persona": persona}},
            )
            return

        await self.db.execute("UPDATE chats SET persona=? WHERE chat_id=?", (persona, chat_id))
        await self.db.commit()

    async def set_chat_welcome(self, chat_id: int, enabled: bool) -> None:
        if self.is_mongo:
            await asyncio.to_thread(
                self._mdb.chats.update_one,
                {"chat_id": chat_id},
                {"$set": {"welcome_on": int(enabled)}},
            )
            return

        await self.db.execute(
            "UPDATE chats SET welcome_on=? WHERE chat_id=?", (int(enabled), chat_id)
        )
        await self.db.commit()

    # ------------------------------------------------------------- messages
    async def add_message(self, chat_id: int, role: str, content: str, name: str = "") -> None:
        now = time.time()
        if self.is_mongo:
            def _op() -> None:
                self._mdb.messages.insert_one({
                    "chat_id": chat_id,
                    "role": role,
                    "name": name,
                    "content": content,
                    "ts": now,
                })
                self._mdb.chats.update_one(
                    {"chat_id": chat_id}, {"$inc": {"since_summary": 1}}
                )

            await asyncio.to_thread(_op)
            return

        await self.db.execute(
            "INSERT INTO messages(chat_id, role, name, content, ts) VALUES(?,?,?,?,?)",
            (chat_id, role, name, content, now),
        )
        await self.db.execute(
            "UPDATE chats SET since_summary=since_summary+1 WHERE chat_id=?", (chat_id,)
        )
        await self.db.commit()

    async def recent(self, chat_id: int, limit: int) -> list[Turn]:
        if self.is_mongo:
            def _op() -> list[Turn]:
                docs = list(
                    self._mdb.messages.find({"chat_id": chat_id})
                    .sort("_id", -1)
                    .limit(limit)
                )
                return [
                    Turn(d["role"], d["content"], d.get("name", ""), float(d.get("ts", 0.0)))
                    for d in reversed(docs)
                ]

            return await asyncio.to_thread(_op)

        async with self.db.execute(
            "SELECT role, content, name, ts FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?",
            (chat_id, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [Turn(r["role"], r["content"], r["name"], r["ts"]) for r in reversed(rows)]

    async def clear_chat(self, chat_id: int) -> None:
        if self.is_mongo:
            def _op() -> None:
                self._mdb.messages.delete_many({"chat_id": chat_id})
                self._mdb.chats.update_one(
                    {"chat_id": chat_id}, {"$set": {"summary": "", "since_summary": 0}}
                )

            await asyncio.to_thread(_op)
            return

        await self.db.execute("DELETE FROM messages WHERE chat_id=?", (chat_id,))
        await self.db.execute(
            "UPDATE chats SET summary='', since_summary=0 WHERE chat_id=?", (chat_id,)
        )
        await self.db.commit()

    async def prune(self, chat_id: int, keep: int) -> None:
        if self.is_mongo:
            def _op() -> None:
                kept = list(
                    self._mdb.messages.find({"chat_id": chat_id}, {"_id": 1})
                    .sort("_id", -1)
                    .limit(keep)
                )
                if len(kept) < keep:
                    return
                oldest_kept_id = kept[-1]["_id"]
                self._mdb.messages.delete_many(
                    {"chat_id": chat_id, "_id": {"$lt": oldest_kept_id}}
                )

            await asyncio.to_thread(_op)
            return

        await self.db.execute(
            """DELETE FROM messages WHERE chat_id=? AND id NOT IN (
                 SELECT id FROM messages WHERE chat_id=? ORDER BY id DESC LIMIT ?)""",
            (chat_id, chat_id, keep),
        )
        await self.db.commit()

    # ------------------------------------------------------------ reminders
    async def add_reminder(
        self, chat_id: int, user_id: int, user_name: str, text: str, due_at: float
    ) -> str:
        import uuid

        rid = uuid.uuid4().hex[:10]
        now = time.time()
        if self.is_mongo:
            await asyncio.to_thread(
                self._mdb.reminders.insert_one,
                {
                    "id": rid,
                    "chat_id": chat_id,
                    "user_id": user_id,
                    "user_name": user_name,
                    "text": text,
                    "due_at": due_at,
                    "done": False,
                    "created_at": now,
                },
            )
            return rid

        await self.db.execute(
            """INSERT INTO reminders(id, chat_id, user_id, user_name, text, due_at, done, created_at)
               VALUES(?,?,?,?,?,?,0,?)""",
            (rid, chat_id, user_id, user_name, text, due_at, now),
        )
        await self.db.commit()
        return rid

    async def due_reminders(self, now: float) -> list[ReminderRow]:
        if self.is_mongo:
            def _op() -> list[ReminderRow]:
                cur = self._mdb.reminders.find(
                    {"done": {"$in": [False, 0]}, "due_at": {"$lte": now}}
                )
                return [
                    ReminderRow(
                        id=str(d["id"]),
                        chat_id=int(d["chat_id"]),
                        user_id=int(d["user_id"]),
                        user_name=str(d.get("user_name", "")),
                        text=str(d["text"]),
                        due_at=float(d["due_at"]),
                        done=bool(d.get("done", False)),
                        created_at=float(d.get("created_at", 0.0)),
                    )
                    for d in cur
                ]

            return await asyncio.to_thread(_op)

        async with self.db.execute(
            "SELECT * FROM reminders WHERE done=0 AND due_at<=?", (now,)
        ) as cur:
            rows = await cur.fetchall()
        return [
            ReminderRow(
                id=r["id"],
                chat_id=r["chat_id"],
                user_id=r["user_id"],
                user_name=r["user_name"],
                text=r["text"],
                due_at=r["due_at"],
                done=bool(r["done"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    async def mark_reminder_done(self, reminder_id: str) -> None:
        if self.is_mongo:
            await asyncio.to_thread(
                self._mdb.reminders.update_one, {"id": reminder_id}, {"$set": {"done": True}}
            )
            return

        await self.db.execute("UPDATE reminders SET done=1 WHERE id=?", (reminder_id,))
        await self.db.commit()

    async def list_user_reminders(self, user_id: int) -> list[ReminderRow]:
        if self.is_mongo:
            def _op() -> list[ReminderRow]:
                cur = self._mdb.reminders.find(
                    {"user_id": user_id, "done": {"$in": [False, 0]}}
                ).sort("due_at", 1)
                return [
                    ReminderRow(
                        id=str(d["id"]),
                        chat_id=int(d["chat_id"]),
                        user_id=int(d["user_id"]),
                        user_name=str(d.get("user_name", "")),
                        text=str(d["text"]),
                        due_at=float(d["due_at"]),
                        done=False,
                        created_at=float(d.get("created_at", 0.0)),
                    )
                    for d in cur
                ]

            return await asyncio.to_thread(_op)

        async with self.db.execute(
            "SELECT * FROM reminders WHERE user_id=? AND done=0 ORDER BY due_at ASC", (user_id,)
        ) as cur:
            rows = await cur.fetchall()
        return [
            ReminderRow(
                id=r["id"],
                chat_id=r["chat_id"],
                user_id=r["user_id"],
                user_name=r["user_name"],
                text=r["text"],
                due_at=r["due_at"],
                done=bool(r["done"]),
                created_at=r["created_at"],
            )
            for r in rows
        ]
