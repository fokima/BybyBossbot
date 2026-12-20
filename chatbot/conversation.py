"""Per-chat message batching (debounce) and human-paced delivery."""

from __future__ import annotations

import asyncio
import contextlib
import html
import logging
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from telegram import Bot, InlineKeyboardMarkup, Message, ReactionTypeEmoji
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError

from .brain import Brain
from .config import Settings
from .humanizer import (
    Bubble,
    ParsedReply,
    between_bubbles_delay,
    read_delay,
    typing_delay,
)
from .llm import LLMError
from .storage import Store
from .tools import maybe_live_context, prepare_voice_text, text_to_voice

logger = logging.getLogger("chatbot.conversation")

FALLBACKS = (
    "ek sec, net bohot slow chal rha 😩",
    "arey phone hang ho gaya tha, kya bola tune?",
    "ruk 2 min, wapas aake baat karte",
    "uff network issue, dobara bhej na",
)


@dataclass
class Pending:
    text: str
    message: Message
    user_id: int
    sender_name: str
    image_parts: list[dict[str, Any]] = field(default_factory=list)
    want_voice: bool = False


@dataclass
class ChatQueue:
    items: list[Pending] = field(default_factory=list)
    timer: asyncio.Task[None] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@contextlib.asynccontextmanager
async def typing(bot: Bot, chat_id: int) -> AsyncIterator[None]:
    async def loop() -> None:
        with contextlib.suppress(asyncio.CancelledError):
            while True:
                with contextlib.suppress(TelegramError):
                    await bot.send_chat_action(chat_id, ChatAction.TYPING)
                await asyncio.sleep(4.5)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


class Conversation:
    def __init__(self, settings: Settings, store: Store, brain: Brain) -> None:
        self.s = settings
        self.store = store
        self.brain = brain
        self.queues: dict[int, ChatQueue] = {}

    def lock_for(self, chat_id: int) -> asyncio.Lock:
        return self.queues.setdefault(chat_id, ChatQueue()).lock

    def enqueue(self, chat_id: int, item: Pending, is_group: bool) -> None:
        q = self.queues.setdefault(chat_id, ChatQueue())
        q.items.append(item)
        if q.timer and not q.timer.done():
            q.timer.cancel()
        q.timer = asyncio.create_task(self._flush_later(chat_id, is_group))

    async def _flush_later(self, chat_id: int, is_group: bool) -> None:
        try:
            await asyncio.sleep(self.s.debounce_seconds)
        except asyncio.CancelledError:
            return
        q = self.queues[chat_id]
        async with q.lock:
            items, q.items = q.items, []
            if items:
                await self._process(chat_id, items, is_group)

    async def _process(self, chat_id: int, items: list[Pending], is_group: bool) -> None:
        last = items[-1]
        bot = last.message.get_bot()
        user = await self.store.get_user(last.user_id)
        if user and user.blocked:
            return
        text = "\n".join(i.text for i in items if i.text)
        images = [p for i in items for p in i.image_parts]
        want_voice = any(i.want_voice for i in items)

        await asyncio.sleep(read_delay(len(text)))
        try:
            async with typing(bot, chat_id):
                live = await maybe_live_context(text) if text else None
                parsed = await self.brain.reply(
                    chat_id=chat_id, user=user, is_group=is_group, stored_text=text,
                    sender_name=last.sender_name, image_parts=images or None,
                    extra_context=live,
                )
        except LLMError:
            logger.exception("LLM failed for chat %s", chat_id)
            parsed = ParsedReply(bubbles=[Bubble(random.choice(FALLBACKS))])
        except Exception:
            logger.exception("reply crashed for chat %s", chat_id)
            return
        finally:
            for uid in {i.user_id for i in items}:
                await self.store.touch_user_message(uid)

        for mins, task_text in parsed.reminders:
            await self.store.add_reminder(
                chat_id, last.user_id, last.sender_name, task_text, time.time() + mins * 60
            )

        await self.deliver(bot, chat_id, parsed, reply_to=last.message if is_group else None,
                           react_to=last.message, want_voice=(want_voice or parsed.want_voice))
        if user:
            await self.store.set_user_field(user.user_id, "last_bot_at", time.time())

    async def deliver(
        self,
        bot: Bot,
        chat_id: int,
        parsed: ParsedReply,
        *,
        reply_to: Message | None = None,
        react_to: Message | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
        want_voice: bool = False,
    ) -> None:
        if parsed.reaction and react_to is not None:
            try:
                await bot.set_message_reaction(
                    chat_id, react_to.message_id, [ReactionTypeEmoji(parsed.reaction)]
                )
            except TelegramError as exc:
                logger.debug("reaction failed: %s", exc)

        if want_voice and self.s.tts_enabled and parsed.bubbles and not any(b.is_code for b in parsed.bubbles):
            spoken = " ".join(b.text for b in parsed.bubbles)
            tts_input = await prepare_voice_text(spoken, self.brain.llm)
            audio = await text_to_voice(
                tts_input,
                eleven_keys=self.s.elevenlabs_api_keys,
                eleven_voice_id=self.s.elevenlabs_voice_id,
                eleven_model=self.s.elevenlabs_model,
            )
            if audio:
                kwargs: dict[str, Any] = {}
                if reply_to is not None:
                    kwargs["reply_to_message_id"] = reply_to.message_id
                    kwargs["allow_sending_without_reply"] = True
                if reply_markup is not None:
                    kwargs["reply_markup"] = reply_markup
                try:
                    await bot.send_voice(chat_id, audio, **kwargs)
                    return
                except TelegramError as exc:
                    logger.warning("send_voice failed in %s: %s", chat_id, exc)

        for idx, bubble in enumerate(parsed.bubbles):
            delay = typing_delay(bubble.text, self.s.typing_cps, self.s.max_typing_delay)
            if bubble.is_code:
                delay = min(delay, 2.5)
            if idx > 0:
                await asyncio.sleep(between_bubbles_delay())
            async with typing(bot, chat_id):
                await asyncio.sleep(delay)
            kwargs: dict[str, Any] = {}
            if idx == 0 and reply_to is not None:
                kwargs["reply_to_message_id"] = reply_to.message_id
                kwargs["allow_sending_without_reply"] = True
            if idx == len(parsed.bubbles) - 1 and reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            try:
                if bubble.is_code:
                    await bot.send_message(
                        chat_id, f"<pre>{html.escape(bubble.text)}</pre>",
                        parse_mode=ParseMode.HTML, **kwargs,
                    )
                else:
                    await bot.send_message(chat_id, bubble.text, **kwargs)
            except Forbidden:
                logger.info("user %s blocked the bot", chat_id)
                # They blocked us: stop proactive messages (not an admin ban).
                if chat_id > 0:
                    await self.store.set_user_field(chat_id, "nudges_on", 0)
                return
            except BadRequest as exc:
                logger.warning("send failed in %s: %s", chat_id, exc)
