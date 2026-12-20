from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from chatbot.brain import Brain, _history_to_messages
from chatbot.config import load_settings
from chatbot.handlers import (
    AppCtx,
    _start_keyboard,
    cmd_call_venu,
    cmd_welcome,
    is_engaged_in_group,
    is_triggered,
    on_new_member,
    rate_ok,
    strip_mention,
)
from chatbot.humanizer import parse_reply, strip_markdown, typing_delay
from chatbot.nudger import in_quiet_hours
from chatbot.personas import PERSONAS, get_persona, random_about
from chatbot.prompts import build_system_prompt
from chatbot.storage import Store, Turn


# ------------------------------------------------------------- humanizer
def test_reaction_and_bubbles() -> None:
    p = parse_reply("[react:😂]\nhaha pagal\nye kya tha", "Riya")
    assert p.reaction is None  # 😂 isn't an allowed Telegram reaction -> dropped
    assert [b.text for b in p.bubbles] == ["haha pagal", "ye kya tha"]


def test_allowed_reaction_only() -> None:
    p = parse_reply("[react:🔥]", "Riya")
    assert p.reaction == "🔥"
    assert p.bubbles == []


def test_reaction_with_variation_selector() -> None:
    p = parse_reply("[react:❤️] aww", "Riya")
    assert p.reaction == "❤"
    assert p.bubbles[0].text == "aww"


def test_markdown_and_name_prefix_stripped() -> None:
    p = parse_reply("Riya: **arey** yaar\n- *sach* me?", "Riya")
    assert [b.text for b in p.bubbles] == ["arey yaar", "sach me?"]


def test_ai_tells_removed_but_never_empty() -> None:
    p = parse_reply("As an AI I can't feel\nhaha chill kar", "Riya")
    assert [b.text for b in p.bubbles] == ["haha chill kar"]
    p2 = parse_reply("As an AI language model, no", "Riya")
    assert p2.bubbles


def test_too_many_lines_are_merged() -> None:
    p = parse_reply("\n".join(f"line {i}" for i in range(10)), "Riya")
    assert len(p.bubbles) == 4
    assert "line 9" in p.bubbles[-1].text


def test_code_blocks_preserved() -> None:
    raw = "ye dekh\n```python\nprint('hi')\n```\nsimple h"
    p = parse_reply(raw, "Aarav")
    assert [(b.text, b.is_code) for b in p.bubbles] == [
        ("ye dekh", False), ("print('hi')", True), ("simple h", False)
    ]


def test_long_text_chunked() -> None:
    p = parse_reply("word " * 2000, "Riya")
    assert all(len(b.text) <= 4000 for b in p.bubbles)
    assert len(p.bubbles) >= 2


def test_strip_markdown_keeps_math() -> None:
    assert strip_markdown("2 * 3 * 4") == "2 * 3 * 4"


def test_typing_delay_bounds() -> None:
    assert 0.15 <= typing_delay("hi", 80, 0.4) <= 0.4
    assert typing_delay("x" * 1000, 80, 0.4) <= 0.4


# --------------------------------------------------------------- prompts
def test_system_prompt_contents() -> None:
    persona = get_persona("venu")
    sp = build_system_prompt(persona, user_name="Rahul", nickname="", profile="- likes cricket",
                             summary="", tz_offset_minutes=330, gap_seconds=0, is_group=False)
    assert "Venu" in sp and "Rahul" in sp and "likes cricket" in sp
    assert "ladki" in sp
    assert "{" not in sp.split("REACTION")[0]  # no unformatted placeholders


def test_single_persona_venu_and_about() -> None:
    assert list(PERSONAS.keys()) == ["venu"]
    p = get_persona("anything")
    assert p.key == "venu" and p.name == "Venu" and p.gender == "f" and p.greeting
    assert "Venu" in random_about()


def test_history_merges_and_starts_with_user() -> None:
    turns = [Turn("assistant", "hey"), Turn("user", "a", "Ram"), Turn("user", "b", "Shyam"),
             Turn("assistant", "c")]
    msgs = _history_to_messages(turns, is_group=True)
    assert msgs[0] == {"role": "user", "content": "Ram: a\nShyam: b"}
    assert msgs[1]["role"] == "assistant"


# --------------------------------------------------------------- nudger
@pytest.mark.parametrize(("hour", "quiet"), [(23, True), (2, True), (9, False), (15, False)])
def test_quiet_hours(hour: int, quiet: bool) -> None:
    assert in_quiet_hours(hour, 23, 9) is quiet


# ------------------------------------------------------------- handlers
def _msg(text: str, reply_from: int | None = None) -> Any:
    reply = None
    if reply_from is not None:
        reply = SimpleNamespace(from_user=SimpleNamespace(id=reply_from))
    return SimpleNamespace(text=text, caption=None, reply_to_message=reply)


def test_group_trigger_rules() -> None:
    assert is_triggered(_msg("hey @RiyaBot kya haal"), "RiyaBot", 1, "Riya")
    assert is_triggered(_msg("ok", reply_from=1), "RiyaBot", 1, "Riya")
    assert is_triggered(_msg("riya tu bata"), "RiyaBot", 1, "Riya")
    assert not is_triggered(_msg("periyar"), "RiyaBot", 1, "Riya")
    assert not is_triggered(_msg("random"), "RiyaBot", 1, "Riya")
    assert strip_mention("@RiyaBot hi", "RiyaBot") == "hi"


def test_group_engaged_window(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GROUP_CONVO_WINDOW_SECONDS", "120")
    s = load_settings()
    ctx = AppCtx(settings=s, store=None, brain=None, convo=None)  # type: ignore[arg-type]
    ctx.group_engaged[(-1001, 42)] = __import__("time").time()

    # Follow-up message without reply/tag -> engaged
    assert is_engaged_in_group(ctx, -1001, 42, _msg("chai pi li?"), bot_id=1)
    # Replying to another user -> NOT engaged
    assert not is_engaged_in_group(ctx, -1001, 42, _msg("haan bhai", reply_from=99), bot_id=1)
    # Different user in same group -> NOT engaged
    assert not is_engaged_in_group(ctx, -1001, 77, _msg("hi"), bot_id=1)
    # [skip] parses to empty reply
    sp = parse_reply("[skip]", "Venu")
    assert sp.reaction is None and sp.bubbles == []


async def test_cmd_call_venu_enqueues_and_engages(monkeypatch: pytest.MonkeyPatch,
                                                tmp_path: Path) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    s = load_settings()
    store = Store(s.db_path)
    await store.open()

    enqueued: list[tuple[int, str, bool]] = []

    class FakeConvo:
        def enqueue(self, chat_id: int, item: Any, is_group: bool) -> None:
            enqueued.append((chat_id, item.text, is_group))

    ctx = AppCtx(settings=s, store=store, brain=None, convo=FakeConvo())  # type: ignore[arg-type]
    upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
        effective_user=SimpleNamespace(id=55, first_name="Raj", username="raj", is_bot=False),
        effective_message=SimpleNamespace(reply_to_message=None, reply_text=None),
    )
    cb_ctx = SimpleNamespace(
        args=["kya", "haal", "h"],
        bot=SimpleNamespace(id=1),
        application=SimpleNamespace(bot_data={"ctx": ctx}),
    )
    await cmd_call_venu(upd, cb_ctx)  # type: ignore[arg-type]
    assert enqueued == [(-1001, "kya haal h", True)]
    assert (-1001, 55) in ctx.group_engaged

    # Bare /venu or /BybyBossBot with no args defaults to "heyy"
    cb_ctx.args = []
    await cmd_call_venu(upd, cb_ctx)  # type: ignore[arg-type]
    assert enqueued[-1] == (-1001, "heyy", True)
    await store.close()


async def test_llm_rotates_keys_on_429() -> None:
    import httpx
    from chatbot.llm import LLMClient

    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        seen_auth.append(auth)
        if auth == "Bearer k1":
            return httpx.Response(429, text="rate limit")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok yaar"}}]})

    client = LLMClient(api_key="k1,k2", base_url="https://example.com/v1/", model="m1")
    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    out = await client.chat([{"role": "user", "content": "hi"}])
    assert out == "ok yaar"
    assert seen_auth == ["Bearer k1", "Bearer k2"]
    await client.close()


def test_parse_reminder_args_and_tag() -> None:
    from chatbot.reminders import parse_reminder_args

    res = parse_reminder_args(["30m", "chai", "peena"])
    assert res is not None and res[1] == "chai peena"
    res2 = parse_reminder_args(["21:30", "dinner"])
    assert res2 is not None and res2[1] == "dinner"
    assert parse_reminder_args(["bad"]) is None

    p = parse_reply("ok yaad dila dungi\n[remind:15|paani peena]", "Venu")
    assert [b.text for b in p.bubbles] == ["ok yaad dila dungi"]
    assert p.reminders == [(15, "paani peena")]

    pv = parse_reply("heyy kaise ho [voice]", "Venu")
    assert pv.want_voice is True
    assert [b.text for b in pv.bubbles] == ["heyy kaise ho"]


def test_clean_tts_text_preserves_devanagari_matras() -> None:
    from chatbot.tools import clean_tts_text

    sample = "फिर क्या हुआ यार, मैं coffee पी रही हूँ 🌸✨"
    assert clean_tts_text(sample) == "फिर क्या हुआ यार, मैं coffee पी रही हूँ"


async def test_elevenlabs_rotates_keys_on_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    import chatbot.tools as tools_mod

    tools_mod._eleven_idx = 0
    seen_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        k = request.headers.get("xi-api-key", "")
        seen_keys.append(k)
        if k == "ek1":
            return httpx.Response(429, text="quota exceeded")
        return httpx.Response(200, content=b"ID3fakemp3")

    orig_client = httpx.AsyncClient

    def fake_client(*a: Any, **kw: Any) -> httpx.AsyncClient:
        return orig_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(tools_mod.httpx, "AsyncClient", fake_client)
    audio = await tools_mod._elevenlabs_tts(
        "heyy", keys=("ek1", "ek2"), voice_id="v1", model_id="eleven_flash_v2_5"
    )
    assert audio == b"ID3fakemp3"
    assert seen_keys == ["ek1", "ek2"]


async def test_store_reminders_crud(tmp_path: Path) -> None:
    import time

    st = Store(tmp_path / "r.db")
    await st.open()
    rid = await st.add_reminder(10, 10, "Sumesh", "gym", time.time() - 5)
    due = await st.due_reminders(time.time())
    assert len(due) == 1 and due[0].id == rid and due[0].text == "gym"
    await st.mark_reminder_done(rid)
    assert await st.due_reminders(time.time()) == []
    assert await st.list_user_reminders(10) == []
    await st.close()


async def test_fun_commands() -> None:
    from chatbot.handlers import cmd_dare, cmd_joke, cmd_shayari, cmd_ship, cmd_truth

    sent: list[str] = []

    async def reply_text(text: str, **kw: Any) -> None:
        sent.append(text)

    upd = SimpleNamespace(
        effective_user=SimpleNamespace(id=1, first_name="Raj"),
        effective_message=SimpleNamespace(reply_text=reply_text, reply_to_message=None),
    )
    ctx = SimpleNamespace(args=["Raj", "Simran"])
    await cmd_ship(upd, ctx)  # type: ignore[arg-type]
    assert "Raj + Simran" in sent[-1]
    await cmd_truth(upd, ctx)  # type: ignore[arg-type]
    await cmd_dare(upd, ctx)  # type: ignore[arg-type]
    await cmd_shayari(upd, ctx)  # type: ignore[arg-type]
    await cmd_joke(upd, ctx)  # type: ignore[arg-type]
    assert len(sent) == 5


def test_rate_limit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "3")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    s = load_settings()
    ctx = AppCtx(settings=s, store=None, brain=None, convo=None)  # type: ignore[arg-type]
    assert [rate_ok(ctx, 7) for _ in range(4)] == [True, True, True, False]


# ------------------------------------------------------- brain end-to-end
class FakeLLM:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []

    async def chat(self, messages: list[dict[str, Any]], **kw: Any) -> str:
        self.calls.append(messages)
        content = messages[-1]["content"]
        if isinstance(content, str) and content.startswith("Tu ek memory-keeper"):
            return "- naam Rahul\n- Pune me rehta h"
        if isinstance(content, str) and content.startswith("Neeche ek chat"):
            return "pehle cricket ki baat hui"
        return "[react:😁]\n**haha** sahi h\nfir kya hua"


async def test_brain_reply_memory_and_summary(monkeypatch: pytest.MonkeyPatch,
                                              tmp_path: Path) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SUMMARIZE_AFTER", "8")
    monkeypatch.setenv("HISTORY_TURNS", "4")
    s = load_settings()
    store = Store(s.db_path)
    await store.open()
    llm = FakeLLM()
    brain = Brain(s, store, llm)  # type: ignore[arg-type]
    user = await store.upsert_user(42, "Rahul", "rahul")
    await store.ensure_chat(42, False)

    for i in range(6):
        parsed = await brain.reply(chat_id=42, user=user, is_group=False, stored_text=f"msg {i}")
        await store.touch_user_message(42)
        await asyncio.sleep(0.05)
        assert parsed.reaction == "😁"
        assert [b.text for b in parsed.bubbles] == ["haha sahi h", "fir kya hua"]

    # Background maintenance: let tasks finish.
    for _ in range(20):
        if not brain._bg:
            break
        await asyncio.sleep(0.05)

    fresh = await store.get_user(42)
    assert fresh and "Rahul" in fresh.profile
    chat = await store.get_chat(42)
    assert chat["summary"] == "pehle cricket ki baat hui"
    # 12 messages were written; old ones were summarized + pruned.
    assert len(await store.recent(42, 100)) < 12

    # The system prompt for the next call carries the memory.
    await brain.reply(chat_id=42, user=fresh, is_group=False, stored_text="yaad h?")
    sys_prompts = [c[0]["content"] for c in llm.calls if c[0]["role"] == "system"]
    assert "Pune" in sys_prompts[-1]
    assert "pehle cricket" in sys_prompts[-1]

    # Images go to the last user turn as multimodal parts.
    img = [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AA=="}}]
    await brain.reply(chat_id=42, user=fresh, is_group=False, stored_text="[photo]",
                      image_parts=img)
    last = next(c[-1]["content"] for c in reversed(llm.calls) if c[0]["role"] == "system")
    assert isinstance(last, list) and last[1]["type"] == "image_url"
    await store.close()


async def test_store_nudge_candidates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    store = Store(tmp_path / "t.db")
    await store.open()
    await store.upsert_user(1, "A", "a")
    for _ in range(5):
        await store.touch_user_message(1)
    await store.set_user_field(1, "last_user_at", 1000.0)
    assert [u.user_id for u in await store.nudge_candidates(3600)] == [1]
    await store.set_user_field(1, "last_nudge_at", 2000.0)
    assert await store.nudge_candidates(3600) == []
    stats = await store.stats()
    assert stats["users"] == 1
    await store.close()


async def test_health_handler() -> None:
    import main

    class FakeReader:
        async def read(self, n: int) -> bytes:
            return b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n"

    class FakeWriter:
        def __init__(self) -> None:
            self.buf = bytearray()
            self.closed = False

        def write(self, data: bytes) -> None:
            self.buf.extend(data)

        async def drain(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

        async def wait_closed(self) -> None:
            pass

    w = FakeWriter()
    await main._handle_health(FakeReader(), w)  # type: ignore[arg-type]
    raw = bytes(w.buf)
    assert raw.startswith(b"HTTP/1.1 200 OK\r\n")
    assert b'{"status":"ok"}' in raw
    assert w.closed is True


def test_start_keyboard_has_group_and_about() -> None:
    kb = _start_keyboard("BybyBossBot")
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert any(b.url == "https://t.me/BybyBossBot?startgroup=true" for b in buttons)
    assert any(b.callback_data == "about" for b in buttons)


async def test_welcome_command_and_new_member(monkeypatch: pytest.MonkeyPatch,
                                          tmp_path: Path) -> None:
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    s = load_settings()
    store = Store(s.db_path)
    await store.open()
    ctx = AppCtx(settings=s, store=store, brain=None, convo=None)  # type: ignore[arg-type]

    sent: list[str] = []

    async def reply_text(text: str, **kw: Any) -> None:
        sent.append(text)

    class FakeBot:
        id = 999
        username = "BybyBossBot"

        async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
            status = "administrator" if user_id == 10 else "member"
            return SimpleNamespace(status=status)

    def make_ctx(args: list[str]) -> Any:
        return SimpleNamespace(
            args=args,
            bot=FakeBot(),
            application=SimpleNamespace(bot_data={"ctx": ctx}),
        )

    # 1. DM -> rejected ("only for groups")
    dm_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=5, type="private"),
        effective_user=SimpleNamespace(id=10, first_name="A", username="a", is_bot=False),
        effective_message=SimpleNamespace(reply_text=reply_text),
    )
    await cmd_welcome(dm_update, make_ctx(["on"]))  # type: ignore[arg-type]
    assert "sirf groups" in sent[-1]

    # 2. Group non-admin -> rejected
    grp_member_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
        effective_user=SimpleNamespace(id=20, first_name="B", username="b", is_bot=False),
        effective_message=SimpleNamespace(reply_text=reply_text),
    )
    await cmd_welcome(grp_member_update, make_ctx(["on"]))  # type: ignore[arg-type]
    assert "admin" in sent[-1]

    # 3. New human member joins a fresh group -> welcomed automatically by default
    join_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
        effective_message=SimpleNamespace(
            new_chat_members=[SimpleNamespace(id=77, first_name="Karan", username="karan", is_bot=False)],
            reply_text=reply_text,
        ),
    )
    await on_new_member(join_update, make_ctx([]))  # type: ignore[arg-type]
    assert "Karan" in sent[-1]

    # 4. Group admin -> disables welcome for chat_id -1001 -> no welcome on next join
    grp_admin_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=-1001, type="supergroup"),
        effective_user=SimpleNamespace(id=10, first_name="Admin", username="adm", is_bot=False),
        effective_message=SimpleNamespace(reply_text=reply_text),
    )
    await cmd_welcome(grp_admin_update, make_ctx(["off"]))  # type: ignore[arg-type]
    assert (await store.get_chat(-1001))["welcome_on"] == 0
    count_before = len(sent)
    await on_new_member(join_update, make_ctx([]))  # type: ignore[arg-type]
    assert len(sent) == count_before

    # 5. Group admin -> re-enables welcome
    await cmd_welcome(grp_admin_update, make_ctx(["on"]))  # type: ignore[arg-type]
    assert (await store.get_chat(-1001))["welcome_on"] == 1
    await on_new_member(join_update, make_ctx([]))  # type: ignore[arg-type]
    assert "Karan" in sent[-1]

    await store.close()
