"""Reminder parsing and background delivery loop."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from telegram import Bot
from telegram.error import TelegramError

from .storage import Store

logger = logging.getLogger("chatbot.reminders")

_REL_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(s|sec|m|min|mins|h|hr|hrs|d|day|days)$", re.IGNORECASE)
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def parse_reminder_args(args: list[str], tz_offset_minutes: int = 330) -> tuple[float, str] | None:
    """Parse ['30m', 'chai', 'peena'] or ['21:30', 'dinner'] into (due_epoch, text)."""
    if len(args) < 2:
        return None
    token = args[0].strip()
    text = " ".join(args[1:]).strip()
    if not text:
        return None

    m = _REL_RE.match(token)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        mult = 1.0
        if unit.startswith("m"):
            mult = 60.0
        elif unit.startswith("h"):
            mult = 3600.0
        elif unit.startswith("d"):
            mult = 86400.0
        secs = max(10.0, val * mult)
        return time.time() + secs, text

    tm = _TIME_RE.match(token)
    if tm:
        hh, mm = int(tm.group(1)), int(tm.group(2))
        if 0 <= hh <= 23 and 0 <= mm <= 59:
            tz = timezone(timedelta(minutes=tz_offset_minutes))
            now_local = datetime.now(timezone.utc).astimezone(tz)
            due = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if due <= now_local:
                due += timedelta(days=1)
            return due.timestamp(), text

    return None


async def run_reminders(store: Store, bot: Bot, check_seconds: int = 20) -> None:
    logger.info("reminder loop running every %ds", check_seconds)
    while True:
        try:
            await asyncio.sleep(check_seconds)
            due = await store.due_reminders(time.time())
            for r in due:
                await store.mark_reminder_done(r.id)
                who = r.user_name or "yaar"
                msg = f"oye {who}! yaad dilana tha: {r.text} ⏰"
                try:
                    await bot.send_message(r.chat_id, msg)
                except TelegramError as exc:
                    logger.warning("reminder send failed in %s: %s", r.chat_id, exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("reminder loop error")
