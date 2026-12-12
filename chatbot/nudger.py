"""Proactive check-ins: like a friend who texts 'kaha gayab ho' after a while."""

from __future__ import annotations

import asyncio
import logging
import random
import time

from telegram import Bot
from telegram.error import Forbidden, TelegramError

from .handlers import AppCtx
from .prompts import now_local
from .storage import UserRow

logger = logging.getLogger("chatbot.nudger")


def in_quiet_hours(hour: int, start: int, end: int) -> bool:
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


async def run_nudger(ctx: AppCtx, bot: Bot) -> None:
    s = ctx.settings
    if not s.nudges_enabled:
        logger.info("nudges disabled")
        return
    logger.info("nudger running every %d min", s.nudge_check_minutes)
    while True:
        try:
            await asyncio.sleep(s.nudge_check_minutes * 60)
            hour = now_local(s.tz_offset_minutes).hour
            if in_quiet_hours(hour, s.quiet_start_hour, s.quiet_end_hour):
                continue
            # Jitter the threshold per user so it doesn't feel scheduled.
            candidates = await ctx.store.nudge_candidates(s.nudge_after_hours * 3600)
            for user in candidates:
                idle_h = (time.time() - user.last_user_at) / 3600
                if idle_h < s.nudge_after_hours * random.uniform(1.0, 1.6):
                    continue
                if ctx.convo.lock_for(user.user_id).locked():
                    continue
                await _nudge_one(ctx, bot, user)
                await asyncio.sleep(random.uniform(2, 6))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("nudger loop error")


async def _nudge_one(ctx: AppCtx, bot: Bot, user: UserRow) -> None:
    async with ctx.convo.lock_for(user.user_id):
        try:
            parsed = await ctx.brain.nudge(user)
        except Exception:
            logger.exception("nudge generation failed for %s", user.user_id)
            return
        await ctx.store.set_user_field(user.user_id, "last_nudge_at", time.time())
        if not parsed.bubbles:
            return
        try:
            await ctx.convo.deliver(bot, user.user_id, parsed)
            logger.info("nudged user %s", user.user_id)
        except Forbidden:
            await ctx.store.set_user_field(user.user_id, "nudges_on", 0)
        except TelegramError as exc:
            logger.warning("nudge send failed for %s: %s", user.user_id, exc)
