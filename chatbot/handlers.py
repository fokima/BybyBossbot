"""Telegram update handlers: messages, commands, inline buttons, admin tools."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .brain import Brain
from .config import Settings
from .conversation import Conversation, Pending, typing
from .llm import LLMError
from .media import describe_non_text, photo_parts, transcribe_voice
from .personas import get_persona, random_about
from .storage import Store, UserRow

logger = logging.getLogger("chatbot.handlers")


@dataclass
class AppCtx:
    settings: Settings
    store: Store
    brain: Brain
    convo: Conversation
    hits: dict[int, deque[float]] = field(default_factory=dict)
    warned: dict[int, float] = field(default_factory=dict)
    group_engaged: dict[tuple[int, int], float] = field(default_factory=dict)


def app_ctx(context: ContextTypes.DEFAULT_TYPE) -> AppCtx:
    return context.application.bot_data["ctx"]  # type: ignore[no-any-return]


# ------------------------------------------------------------------ utils
def _is_group(update: Update) -> bool:
    chat = update.effective_chat
    return bool(chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP))


def rate_ok(ctx: AppCtx, user_id: int) -> bool:
    now = time.time()
    window = ctx.hits.setdefault(user_id, deque())
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= ctx.settings.rate_limit_per_minute:
        return False
    window.append(now)
    return True


async def _register(ctx: AppCtx, update: Update) -> UserRow | None:
    u = update.effective_user
    chat = update.effective_chat
    if u is None or chat is None or u.is_bot:
        return None
    user = await ctx.store.upsert_user(u.id, u.first_name or "", u.username or "")
    await ctx.store.ensure_chat(chat.id, _is_group(update))
    return user


def is_triggered(msg: Message, bot_username: str, bot_id: int, persona_name: str) -> bool:
    text = (msg.text or msg.caption or "").lower()
    if bot_username and f"@{bot_username.lower()}" in text:
        return True
    reply = msg.reply_to_message
    if reply and reply.from_user and reply.from_user.id == bot_id:
        return True
    return bool(re.search(rf"\b{re.escape(persona_name.lower())}\b", text))


def is_engaged_in_group(
    ctx: AppCtx, chat_id: int, user_id: int, msg: Message, bot_id: int
) -> bool:
    """True if this user was just talking with the bot and isn't replying to someone else."""
    reply = msg.reply_to_message
    if reply and reply.from_user and reply.from_user.id != bot_id:
        return False
    last = ctx.group_engaged.get((chat_id, user_id), 0.0)
    return (time.time() - last) <= ctx.settings.group_convo_window


def strip_mention(text: str, bot_username: str) -> str:
    if not bot_username:
        return text
    return re.sub(rf"@{re.escape(bot_username)}\b", "", text, flags=re.IGNORECASE).strip()


async def _send_event(
    ctx: AppCtx,
    update: Update,
    user: UserRow,
    instruction: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    chat = update.effective_chat
    msg = update.effective_message
    if chat is None or msg is None:
        return
    bot = msg.get_bot()
    is_group = _is_group(update)
    async with ctx.convo.lock_for(chat.id):
        try:
            async with typing(bot, chat.id):
                parsed = await ctx.brain.synthetic_reply(
                    chat_id=chat.id, user=user, is_group=is_group, instruction=instruction
                )
        except LLMError:
            logger.exception("event reply failed")
            p = get_persona(user.persona, ctx.settings.default_persona)
            await msg.reply_text(random.choice(p.greeting), reply_markup=reply_markup)
            return
        parsed.reaction = None
        await ctx.convo.deliver(bot, chat.id, parsed, reply_markup=reply_markup)


# --------------------------------------------------------------- messages
async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    user = await _register(ctx, update)
    if user is None or user.blocked:
        return

    is_group = _is_group(update)
    bot = context.bot
    persona = await ctx.brain.persona_for(chat.id, user, is_group)
    triggered = not is_group or is_triggered(msg, bot.username or "", bot.id, persona.name)
    if is_group and not triggered:
        triggered = is_engaged_in_group(ctx, chat.id, user.user_id, msg, bot.id)
    if is_group and not triggered and ctx.settings.group_reply_chance > 0:
        triggered = random.random() < ctx.settings.group_reply_chance
    if is_group and triggered:
        ctx.group_engaged[(chat.id, user.user_id)] = time.time()

    if triggered and not rate_ok(ctx, user.user_id):
        if time.time() - ctx.warned.get(user.user_id, 0) > 60:
            ctx.warned[user.user_id] = time.time()
            await msg.reply_text("arey arey saans to le le 😅 ek min ruk")
        return

    parts: list[str] = []
    if msg.forward_origin is not None:
        parts.append("[forwarded message]")
    reply = msg.reply_to_message
    if reply and (reply.text or reply.caption):
        quoted = (reply.text or reply.caption or "")[:200]
        who = "tera msg" if reply.from_user and reply.from_user.id == bot.id else "ek msg"
        parts.append(f"(reply to {who}: \"{quoted}\")")

    images: list[dict[str, object]] = []
    is_image = bool(msg.photo) or bool(
        msg.document and (msg.document.mime_type or "").startswith("image/")
    )
    if is_image:
        parts.append("[photo bheji]")
        if triggered:
            try:
                images = await photo_parts(msg)  # type: ignore[assignment]
            except TelegramError as exc:
                logger.warning("photo download failed: %s", exc)
    elif msg.voice or msg.audio or msg.video_note:
        transcript = None
        if triggered:
            s = ctx.settings
            transcript = await transcribe_voice(
                msg, api_key=s.stt_api_key, base_url=s.stt_base_url, model=s.stt_model
            )
        if transcript:
            parts.append(f"[voice note]: {transcript}")
        else:
            parts.append(
                (describe_non_text(msg) or "[voice note bheja]")
                + " (tu abhi sun nahi sakta — casually bol ki abhi sun nahi sakta, type kar de)"
            )
    else:
        desc = describe_non_text(msg)
        if desc:
            parts.append(desc)

    body = strip_mention(msg.text or msg.caption or "", bot.username or "")
    if body:
        parts.append(body)
    stored = " ".join(parts).strip()
    if not stored:
        return

    sender = user.nickname or user.first_name or "User"
    if not triggered:
        # Keep group context so the bot knows what's going on when someone tags it.
        await ctx.store.add_message(chat.id, "user", stored, name=sender)
        return

    ctx.convo.enqueue(
        chat.id,
        Pending(text=stored, message=msg, user_id=user.user_id, sender_name=sender,
                image_parts=images),  # type: ignore[arg-type]
        is_group,
    )


# --------------------------------------------------------------- commands
_WELCOME_LINES = (
    "heyy {name}, welcome to the group 🌸 kya scene?",
    "oye {name} aaya/aayi! welcome yaar, chill karo yaha ✨",
    "aao {name} ji, swagat h 😂 chai paani laau?",
    "heyy {name}! group me welcome, mast baat karo sabse",
    "lo {name} bhi aa gaye, ab maza aayega 👀 welcome!",
    "hii {name} 🌸 welcome! apna intro to do zara",
    "welcome {name}! yaha sab chill log h, aaram se baitho ☕",
    "arey {name}!! badi der kar di aane me, welcome 😄",
    "namaste {name}, group me swagat h aapka 🙏✨",
    "heyy {name}, new entry! kya haal chaal?",
    "welcome {name} ❤️ boring mat hona bas, baaki sab set h",
    "aa gaye {name} ji, chalo ab group zinda hua 😅 welcome!",
    "hiii {name}, welcome to the squad 🌸",
    "oye {name}, welcome!! kaha se ho batao zara",
    "swagat h {name} ✨ chill vibes only yaha",
)


def _start_keyboard(bot_username: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if bot_username:
        rows.append([
            InlineKeyboardButton(
                "Add me to a Group ➕",
                url=f"https://t.me/{bot_username}?startgroup=true",
            )
        ])
    rows.append([InlineKeyboardButton("About Venu 🌸", callback_data="about")])
    return InlineKeyboardMarkup(rows)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    user = await _register(ctx, update)
    if user is None or user.blocked:
        return
    if not user.nudges_on and user.msg_count > 0 and not _is_group(update):
        await ctx.store.set_user_field(user.user_id, "nudges_on", 1)
    if user.msg_count == 0:
        instruction = (
            "naya banda/bandi aaya hai, pehli baar baat ho rahi hai (usne /start dabaya). "
            "Ek normal insaan ki tarah casually hi bol, apna naam Venu bata, aur uska haal pooch. "
            "Sirf 1 chhota message. Bot jaisa welcome message bilkul nahi"
        )
    else:
        instruction = "user ne phir se /start dabaya, wapas aaya hai — 1 chhote message me casually greet kar"
    kb = None if _is_group(update) else _start_keyboard(context.bot.username or "")
    await _send_event(ctx, update, user, instruction, reply_markup=kb)
    await ctx.store.touch_user_message(user.user_id)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.effective_message
    if msg is None:
        return
    await msg.reply_text(
        "bas normally baat kar, jaise dost se karta h 🙂\n\n"
        "commands:\n"
        "/about – mere baare me thoda jaan lo\n"
        "/nickname <naam> – tujhe kya bulau\n"
        "/memory – mujhe tere baare me kya yaad h\n"
        "/reset – nayi baat shuru, purani chat clear\n"
        "/forget – sab kuch bhool ja (memory bhi)\n"
        "/nudges on|off – main khud se msg karu ya nahi\n"
        "/welcome on|off – group me naye members ko welcome (sirf groups ke liye)\n\n"
        "photo, sticker, voice note sab bhej sakta h. group me add karke mujhe tag kar ya mere "
        "msg pe reply kar."
    )


async def cmd_about(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    user = await _register(ctx, update)
    msg = update.effective_message
    if user is None or msg is None:
        return
    await msg.reply_text(random_about())


async def cmd_call_venu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle /venu or /BybyBossBot (with optional text) as a direct trigger."""
    ctx = app_ctx(context)
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    user = await _register(ctx, update)
    if user is None or user.blocked:
        return
    is_group = _is_group(update)
    if not rate_ok(ctx, user.user_id):
        if time.time() - ctx.warned.get(user.user_id, 0) > 60:
            ctx.warned[user.user_id] = time.time()
            await msg.reply_text("arey arey saans to le le 😅 ek min ruk")
        return

    body = " ".join(context.args or []).strip()
    parts: list[str] = []
    reply = msg.reply_to_message
    if reply and (reply.text or reply.caption):
        quoted = (reply.text or reply.caption or "")[:200]
        who = "tera msg" if reply.from_user and reply.from_user.id == context.bot.id else "ek msg"
        parts.append(f"(reply to {who}: \"{quoted}\")")
    parts.append(body or "heyy")
    stored = " ".join(parts).strip()

    if is_group:
        ctx.group_engaged[(chat.id, user.user_id)] = time.time()
    sender = user.nickname or user.first_name or "User"
    ctx.convo.enqueue(
        chat.id,
        Pending(text=stored, message=msg, user_id=user.user_id, sender_name=sender),
        is_group,
    )


async def on_about_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    await query.answer()
    msg = query.message
    if msg is not None:
        await msg.reply_text(random_about())


async def _is_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if chat is None or user is None:
        return False
    ctx = app_ctx(context)
    if user.id in ctx.settings.admin_ids:
        return True
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except TelegramError:
        return False


async def cmd_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    if not _is_group(update):
        await msg.reply_text("ye command sirf groups ke liye h 😅")
        return
    await _register(ctx, update)
    if not await _is_group_admin(update, context):
        await msg.reply_text("sirf group admin ya owner hi /welcome change kar sakta h")
        return

    arg = context.args[0].lower() if context.args else ""
    if arg not in {"on", "off"}:
        chat_row = await ctx.store.get_chat(chat.id)
        state = "on" if chat_row.get("welcome_on") else "off"
        await msg.reply_text(f"group welcome abhi {state} h. likh /welcome on ya /welcome off")
        return

    enabled = arg == "on"
    await ctx.store.set_chat_welcome(chat.id, enabled)
    await msg.reply_text(
        "done 🌸 ab is group me naye members ko welcome karungi" if enabled
        else "ok, is group ka welcome message band kar diya"
    )


async def on_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None or not msg.new_chat_members or not _is_group(update):
        return
    await ctx.store.ensure_chat(chat.id, True)
    chat_row = await ctx.store.get_chat(chat.id)
    for member in msg.new_chat_members:
        if member.id == context.bot.id:
            await msg.reply_text("heyy sabko! main Venu 🌸 baat karni ho to tag kar dena")
            continue
        if member.is_bot or not chat_row.get("welcome_on"):
            continue
        name = member.first_name or member.username or "dost"
        line = random.choice(_WELCOME_LINES).format(name=name)
        try:
            await msg.reply_text(line)
            ctx.group_engaged[(chat.id, member.id)] = time.time()
        except TelegramError as exc:
            logger.warning("welcome failed in %s: %s", chat.id, exc)


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    chat = update.effective_chat
    msg = update.effective_message
    if chat is None or msg is None:
        return
    await ctx.store.clear_chat(chat.id)
    await msg.reply_text("chal fresh start 🙂 bol kya chal rha")


async def cmd_forget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    user = await _register(ctx, update)
    chat = update.effective_chat
    msg = update.effective_message
    if user is None or chat is None or msg is None:
        return
    await ctx.store.clear_chat(chat.id)
    await ctx.store.set_user_field(user.user_id, "profile", "")
    await ctx.store.set_user_field(user.user_id, "nickname", "")
    p = get_persona(user.persona, ctx.settings.default_persona)
    await msg.reply_text(p.g("done, sab bhool gayi.", "done, sab bhool gaya.")
                         + " hum ajnabi hain ab 😶 hi?")


async def cmd_memory(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    user = await _register(ctx, update)
    msg = update.effective_message
    if user is None or msg is None:
        return
    if _is_group(update):
        await msg.reply_text("ye personal h, DM me pooch 😉")
        return
    if user.msg_count >= 3:
        persona = get_persona(user.persona, ctx.settings.default_persona)
        try:
            async with typing(msg.get_bot(), msg.chat_id):
                await ctx.brain.update_memory(user, persona)
        except LLMError:
            pass
        user = await ctx.store.get_user(user.user_id) or user
    nick = f"\nnickname: {user.nickname}" if user.nickname else ""
    if not user.profile.strip():
        await msg.reply_text("abhi tak kuch khaas nahi pata tere baare me 😅 thodi baat to kar" + nick)
        return
    await msg.reply_text("ye sab yaad h mujhe tere baare me 👇\n\n" + user.profile + nick)


async def cmd_nickname(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    user = await _register(ctx, update)
    msg = update.effective_message
    if user is None or msg is None:
        return
    name = " ".join(context.args or []).strip()[:40]
    if not name:
        await msg.reply_text("aise likh: /nickname Golu")
        return
    await ctx.store.set_user_field(user.user_id, "nickname", name)
    await msg.reply_text(f"done 😄 ab se {name}")


async def cmd_nudges(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    user = await _register(ctx, update)
    msg = update.effective_message
    if user is None or msg is None:
        return
    arg = (context.args[0].lower() if context.args else "")
    if arg not in {"on", "off"}:
        state = "on" if user.nudges_on else "off"
        await msg.reply_text(f"abhi {state} h. likh /nudges on ya /nudges off")
        return
    await ctx.store.set_user_field(user.user_id, "nudges_on", int(arg == "on"))
    p = get_persona(user.persona, ctx.settings.default_persona)
    await msg.reply_text(
        p.g("theek h, kabhi kabhi main bhi msg kar dungi 😊",
            "theek h, kabhi kabhi main bhi msg kar dunga 😊") if arg == "on"
        else p.g("ok, khud se disturb nahi karungi 🤐", "ok, khud se disturb nahi karunga 🤐")
    )


# ------------------------------------------------------------------ admin
def _is_admin(ctx: AppCtx, update: Update) -> bool:
    u = update.effective_user
    return bool(u and u.id in ctx.settings.admin_ids)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    msg = update.effective_message
    if msg is None or not _is_admin(ctx, update):
        return
    s = await ctx.store.stats()
    await msg.reply_text(
        f"users: {s['users']}\nactive 24h: {s['active_24h']}\n"
        f"messages stored: {s['messages']}\ngroups: {s['groups']}"
    )


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    ctx = app_ctx(context)
    msg = update.effective_message
    if msg is None or not _is_admin(ctx, update):
        return
    text = " ".join(context.args or []).strip()
    if not text:
        await msg.reply_text("usage: /broadcast <message>")
        return
    ok = fail = 0
    for uid in await ctx.store.all_user_ids():
        try:
            await context.bot.send_message(uid, text)
            ok += 1
        except TelegramError:
            fail += 1
        await asyncio.sleep(0.05)
    await msg.reply_text(f"broadcast done. sent {ok}, failed {fail}")


async def _set_ban(update: Update, context: ContextTypes.DEFAULT_TYPE, value: int) -> None:
    ctx = app_ctx(context)
    msg = update.effective_message
    if msg is None or not _is_admin(ctx, update):
        return
    if not context.args or not context.args[0].lstrip("-").isdigit():
        await msg.reply_text("usage: /ban <user_id>  or  /unban <user_id>")
        return
    uid = int(context.args[0])
    if await ctx.store.get_user(uid) is None:
        await ctx.store.upsert_user(uid, "", "")
    await ctx.store.set_user_field(uid, "blocked", value)
    await msg.reply_text(f"user {uid} {'banned' if value else 'unbanned'}")


async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_ban(update, context, 1)


async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _set_ban(update, context, 0)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("unhandled error", exc_info=context.error)
