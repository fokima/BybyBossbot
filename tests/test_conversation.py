from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import chatbot.conversation as conv_mod
from chatbot.brain import Brain
from chatbot.config import load_settings
from chatbot.conversation import Conversation, Pending
from chatbot.storage import Store


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, dict[str, Any]]] = []
        self.reactions: list[Any] = []
        self.actions = 0

    async def send_chat_action(self, chat_id: int, action: str) -> None:
        self.actions += 1

    async def set_message_reaction(self, chat_id: int, message_id: int, reaction: Any) -> None:
        self.reactions.append(reaction)

    async def send_message(self, chat_id: int, text: str, **kw: Any) -> None:
        self.sent.append((chat_id, text, kw))


class EchoLLM:
    def __init__(self) -> None:
        self.user_inputs: list[str] = []

    async def chat(self, messages: list[dict[str, Any]], **kw: Any) -> str:
        self.user_inputs.append(messages[-1]["content"])
        return "[react:🔥]\nare waah\n```\nx = 1\n```\nbadhiya"


async def test_debounced_batch_and_delivery(monkeypatch: pytest.MonkeyPatch,
                                            tmp_path: Path) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DEBOUNCE_SECONDS", "0.1")
    for name in ("read_delay", "between_bubbles_delay"):
        monkeypatch.setattr(conv_mod, name, lambda *a, **k: 0.0)
    monkeypatch.setattr(conv_mod, "typing_delay", lambda *a, **k: 0.0)

    s = load_settings()
    store = Store(s.db_path)
    await store.open()
    llm = EchoLLM()
    brain = Brain(s, store, llm)  # type: ignore[arg-type]
    convo = Conversation(s, store, brain)
    await store.upsert_user(5, "Neha", "neha")
    await store.ensure_chat(5, False)

    bot = FakeBot()
    for i, text in enumerate(["hii", "kya kar rhi", "bore ho rha"]):
        msg = SimpleNamespace(message_id=100 + i, get_bot=lambda: bot)
        convo.enqueue(5, Pending(text=text, message=msg, user_id=5, sender_name="Neha"),  # type: ignore[arg-type]
                      is_group=False)
        await asyncio.sleep(0.03)

    await asyncio.sleep(0.4)
    # Three quick messages -> ONE LLM call with all of them.
    assert llm.user_inputs == ["hii\nkya kar rhi\nbore ho rha"]
    assert [t for _, t, _ in bot.sent] == ["are waah", "<pre>x = 1</pre>", "badhiya"]
    assert bot.sent[1][2].get("parse_mode") == "HTML"
    assert bot.reactions and bot.reactions[0][0].emoji == "🔥"
    user = await store.get_user(5)
    assert user and user.msg_count == 1 and user.last_bot_at > 0
    await store.close()
