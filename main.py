"""Entrypoint: python main.py"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys

from telegram import BotCommand, Update
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    filters,
)

from chatbot import handlers as h
from chatbot.brain import Brain
from chatbot.config import load_settings
from chatbot.conversation import Conversation
from chatbot.llm import LLMClient
from chatbot.nudger import run_nudger
from chatbot.reminders import run_reminders
from chatbot.storage import Store

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger("chatbot")

COMMANDS = [
    BotCommand("start", "baat shuru karo"),
    BotCommand("about", "Venu ke baare me jaano"),
    BotCommand("voice", "voice note me baat karo"),
    BotCommand("remind", "reminder set karo"),
    BotCommand("reminders", "pending reminders dekho"),
    BotCommand("song", "gaana dhundho"),
    BotCommand("roast", "funny roast"),
    BotCommand("truth", "truth question"),
    BotCommand("dare", "dare challenge"),
    BotCommand("ship", "compatibility check"),
    BotCommand("shayari", "Hinglish shayari"),
    BotCommand("joke", "Hinglish joke"),
    BotCommand("nickname", "tumhe kya bulaye"),
    BotCommand("memory", "Venu ko tumhare baare me kya yaad hai"),
    BotCommand("welcome", "group me new members welcome on/off"),
    BotCommand("reset", "chat fresh start"),
    BotCommand("forget", "sab kuch bhool jao"),
    BotCommand("nudges", "khud se msg on/off"),
    BotCommand("help", "help"),
]


async def _handle_health(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(Exception):
        req = await asyncio.wait_for(reader.read(1024), timeout=2.0)
        is_head = req.lstrip().upper().startswith(b"HEAD ")
        body = b'{"status":"ok"}\n'
        resp = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(body)}\r\n".encode()
            + b"Connection: close\r\n\r\n"
            + (b"" if is_head else body)
        )
        writer.write(resp)
        await writer.drain()
    with contextlib.suppress(Exception):
        writer.close()
        await writer.wait_closed()


async def _start_health_server() -> asyncio.Server | None:
    raw = os.getenv("PORT", "").strip()
    if not raw.isdigit():
        return None
    port = int(raw)
    server = await asyncio.start_server(_handle_health, "0.0.0.0", port)
    logger.info("Health server listening on 0.0.0.0:%d", port)
    return server


def build_app() -> Application:
    settings = load_settings()
    missing = [k for k, v in {
        "TELEGRAM_BOT_TOKEN": settings.bot_token, "LLM_API_KEY": settings.llm_api_key,
    }.items() if not v]
    if missing:
        logger.error("Missing env vars: %s (copy .env.example to .env)", ", ".join(missing))
        sys.exit(1)

    store = Store(settings.db_path, mongo_uri=settings.mongo_uri, mongo_db=settings.mongo_db)
    llm = LLMClient(
        api_key=settings.llm_api_key, base_url=settings.llm_base_url,
        model=settings.llm_model, fallback_model=settings.llm_fallback_model,
        temperature=settings.llm_temperature, max_tokens=settings.llm_max_tokens,
        timeout=settings.llm_timeout,
    )
    brain = Brain(settings, store, llm)
    ctx = h.AppCtx(settings=settings, store=store, brain=brain,
                   convo=Conversation(settings, store, brain))

    async def post_init(app: Application) -> None:
        await store.open()
        app.bot_data["ctx"] = ctx
        with contextlib.suppress(Exception):
            await app.bot.set_my_commands(COMMANDS)
        app.bot_data["nudger"] = asyncio.create_task(run_nudger(ctx, app.bot))
        app.bot_data["reminders"] = asyncio.create_task(run_reminders(store, app.bot))
        app.bot_data["health_server"] = await _start_health_server()
        me = await app.bot.get_me()
        logger.info("Bot @%s up | model=%s | db=%s", me.username, settings.llm_model,
                    settings.db_path)

    async def post_shutdown(app: Application) -> None:
        server = app.bot_data.get("health_server")
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()
        for key in ("nudger", "reminders"):
            task = app.bot_data.get(key)
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        await llm.close()
        await store.close()

    app = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .concurrent_updates(True)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler("start", h.cmd_start))
    app.add_handler(CommandHandler("help", h.cmd_help))
    app.add_handler(CommandHandler("about", h.cmd_about))
    app.add_handler(CommandHandler(["venu", "bybybossbot"], h.cmd_call_venu))
    app.add_handler(CommandHandler("voice", h.cmd_voice))
    app.add_handler(CommandHandler("remind", h.cmd_remind))
    app.add_handler(CommandHandler("reminders", h.cmd_reminders))
    app.add_handler(CommandHandler("song", h.cmd_song))
    app.add_handler(CommandHandler("roast", h.cmd_roast))
    app.add_handler(CommandHandler("truth", h.cmd_truth))
    app.add_handler(CommandHandler("dare", h.cmd_dare))
    app.add_handler(CommandHandler("ship", h.cmd_ship))
    app.add_handler(CommandHandler("shayari", h.cmd_shayari))
    app.add_handler(CommandHandler("joke", h.cmd_joke))
    app.add_handler(CommandHandler("welcome", h.cmd_welcome))
    app.add_handler(CommandHandler("reset", h.cmd_reset))
    app.add_handler(CommandHandler("forget", h.cmd_forget))
    app.add_handler(CommandHandler("memory", h.cmd_memory))
    app.add_handler(CommandHandler("nickname", h.cmd_nickname))
    app.add_handler(CommandHandler("nudges", h.cmd_nudges))
    app.add_handler(CommandHandler("stats", h.cmd_stats))
    app.add_handler(CommandHandler("broadcast", h.cmd_broadcast))
    app.add_handler(CommandHandler("ban", h.cmd_ban))
    app.add_handler(CommandHandler("unban", h.cmd_unban))
    app.add_handler(CallbackQueryHandler(h.on_about_button, pattern=r"^about$"))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, h.on_new_member))
    app.add_handler(MessageHandler(
        (~filters.COMMAND) & (~filters.StatusUpdate.ALL) & (~filters.UpdateType.EDITED),
        h.on_message,
    ))
    app.add_error_handler(h.on_error)
    return app


def main() -> None:
    app = build_app()
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
