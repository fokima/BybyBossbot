"""Conversation brain: builds context, calls the LLM, maintains long-term memory."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .config import Settings
from .humanizer import ParsedReply, parse_reply
from .llm import LLMClient
from .personas import Persona, get_persona
from .prompts import MEMORY_PROMPT, NUDGE_PROMPT, SUMMARY_PROMPT, build_system_prompt
from .storage import Store, Turn, UserRow

logger = logging.getLogger("chatbot.brain")

MEMORY_EVERY_N_USER_MSGS = 6


def _turns_to_text(turns: list[Turn], persona_name: str) -> str:
    lines = []
    for t in turns:
        who = persona_name if t.role == "assistant" else (t.name or "User")
        lines.append(f"{who}: {t.content}")
    return "\n".join(lines)


def _history_to_messages(turns: list[Turn], is_group: bool) -> list[dict[str, Any]]:
    msgs: list[dict[str, Any]] = []
    for t in turns:
        content = t.content
        if is_group and t.role == "user" and t.name:
            content = f"{t.name}: {content}"
        if msgs and msgs[-1]["role"] == t.role:
            msgs[-1]["content"] += "\n" + content
        else:
            msgs.append({"role": t.role, "content": content})
    # Many providers require the first non-system message to be from the user.
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    return msgs


class Brain:
    def __init__(self, settings: Settings, store: Store, llm: LLMClient) -> None:
        self.s = settings
        self.store = store
        self.llm = llm
        self._maint_locks: dict[int, asyncio.Lock] = {}
        self._mem_at: dict[int, int] = {}
        self._bg: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------- helpers
    async def persona_for(self, chat_id: int, user: UserRow | None, is_group: bool) -> Persona:
        if is_group:
            chat = await self.store.get_chat(chat_id)
            return get_persona(str(chat.get("persona") or ""), self.s.default_persona)
        return get_persona(user.persona if user else None, self.s.default_persona)

    async def _system(
        self, chat_id: int, user: UserRow | None, is_group: bool, persona: Persona
    ) -> str:
        chat = await self.store.get_chat(chat_id)
        gap = 0.0
        if user and user.last_user_at:
            gap = time.time() - user.last_user_at
        return build_system_prompt(
            persona,
            user_name=(user.first_name if user else ""),
            nickname=(user.nickname if user else ""),
            profile=("" if is_group or not user else user.profile),
            summary=str(chat.get("summary") or ""),
            tz_offset_minutes=self.s.tz_offset_minutes,
            gap_seconds=gap,
            is_group=is_group,
        )

    # --------------------------------------------------------------- reply
    async def reply(
        self,
        *,
        chat_id: int,
        user: UserRow | None,
        is_group: bool,
        stored_text: str,
        sender_name: str = "",
        image_parts: list[dict[str, Any]] | None = None,
        extra_context: str | None = None,
    ) -> ParsedReply:
        persona = await self.persona_for(chat_id, user, is_group)
        system = await self._system(chat_id, user, is_group, persona)
        if extra_context:
            system += f"\n\nLIVE CONTEXT (use naturally in Hinglish if helpful):\n{extra_context}"

        await self.store.add_message(chat_id, "user", stored_text, name=sender_name)
        turns = await self.store.recent(chat_id, self.s.history_turns)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        messages += _history_to_messages(turns, is_group)

        model = None
        if image_parts and messages and messages[-1]["role"] == "user":
            text_part = {"type": "text", "text": messages[-1]["content"]}
            messages[-1]["content"] = [text_part, *image_parts]
            model = self.s.llm_vision_model

        raw = await self.llm.chat(messages, model=model)
        parsed = parse_reply(raw, persona.name)

        stored_reply = "\n".join(b.text for b in parsed.bubbles)
        if parsed.reaction and not stored_reply:
            stored_reply = f"[react:{parsed.reaction}]"
        if stored_reply:
            await self.store.add_message(chat_id, "assistant", stored_reply)

        self._spawn(self._maintain(chat_id, user, is_group, persona))
        return parsed

    async def synthetic_reply(
        self, *, chat_id: int, user: UserRow | None, is_group: bool, instruction: str
    ) -> ParsedReply:
        """Reply to an event (like /start) rather than a user text."""
        return await self.reply(
            chat_id=chat_id, user=user, is_group=is_group,
            stored_text=f"[{instruction}]", sender_name=(user.first_name if user else ""),
        )

    async def nudge(self, user: UserRow) -> ParsedReply:
        persona = await self.persona_for(user.user_id, user, False)
        system = await self._system(user.user_id, user, False, persona)
        hours = (time.time() - user.last_user_at) / 3600
        gap = f"lagbhag {int(hours)} ghante" if hours < 48 else f"{int(hours // 24)} din"
        turns = await self.store.recent(user.user_id, self.s.history_turns)
        messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
        messages += _history_to_messages(turns, False)
        messages.append({"role": "user", "content": "[" + NUDGE_PROMPT.format(gap=gap) + "]"})
        raw = await self.llm.chat(messages)
        parsed = parse_reply(raw, persona.name)
        parsed.reaction = None
        text = "\n".join(b.text for b in parsed.bubbles)
        if text:
            await self.store.add_message(user.user_id, "assistant", text)
        return parsed

    # --------------------------------------------------------- maintenance
    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _maintain(
        self, chat_id: int, user: UserRow | None, is_group: bool, persona: Persona
    ) -> None:
        lock = self._maint_locks.setdefault(chat_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            try:
                await self._maybe_summarize(chat_id, persona)
                if user and not is_group:
                    fresh = await self.store.get_user(user.user_id)
                    last = self._mem_at.get(user.user_id, 0)
                    if fresh and fresh.msg_count - last >= MEMORY_EVERY_N_USER_MSGS:
                        self._mem_at[user.user_id] = fresh.msg_count
                        await self.update_memory(fresh, persona)
            except Exception:
                logger.exception("maintenance failed for chat %s", chat_id)

    async def _maybe_summarize(self, chat_id: int, persona: Persona) -> None:
        chat = await self.store.get_chat(chat_id)
        pending = int(chat.get("since_summary") or 0)
        if pending < self.s.summarize_after:
            return
        window = await self.store.recent(chat_id, self.s.history_turns + pending)
        older = window[: max(0, len(window) - self.s.history_turns)]
        if not older:
            return
        prompt = SUMMARY_PROMPT.format(
            summary=str(chat.get("summary") or "(kuch nahi)"),
            chat=_turns_to_text(older, persona.name),
        )
        summary = await self.llm.chat(
            [{"role": "user", "content": prompt}], temperature=0.3, max_tokens=500
        )
        await self.store.set_chat_summary(chat_id, summary.strip())
        await self.store.prune(chat_id, self.s.history_turns)
        logger.info("summarized chat %s (%d old turns)", chat_id, len(older))

    async def update_memory(self, user: UserRow, persona: Persona) -> None:
        turns = await self.store.recent(user.user_id, 24)
        if not turns:
            return
        prompt = MEMORY_PROMPT.format(
            profile=user.profile or "(abhi kuch nahi)",
            chat=_turns_to_text(turns, persona.name),
        )
        notes = await self.llm.chat(
            [{"role": "user", "content": prompt}], temperature=0.2, max_tokens=600
        )
        notes = notes.strip()
        if notes and len(notes) < 3000:
            await self.store.set_user_field(user.user_id, "profile", notes)
            logger.info("memory updated for user %s", user.user_id)
