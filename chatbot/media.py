"""Media helpers: photos -> vision parts, voice -> text, everything else -> context text."""

from __future__ import annotations

import base64
import logging
from typing import Any

import httpx
from telegram import Message

logger = logging.getLogger("chatbot.media")

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_AUDIO_BYTES = 20 * 1024 * 1024


async def photo_parts(msg: Message) -> list[dict[str, Any]]:
    """Download the photo (or image document) and return OpenAI-style image_url parts."""
    file_id = None
    mime = "image/jpeg"
    if msg.photo:
        file_id = msg.photo[-1].file_id
    elif msg.document and (msg.document.mime_type or "").startswith("image/"):
        file_id = msg.document.file_id
        mime = msg.document.mime_type or mime
    elif msg.sticker and not msg.sticker.is_animated and not msg.sticker.is_video:
        file_id = msg.sticker.file_id
        mime = "image/webp"
    if not file_id:
        return []
    tg_file = await msg.get_bot().get_file(file_id)
    if tg_file.file_size and tg_file.file_size > MAX_IMAGE_BYTES:
        return []
    data = bytes(await tg_file.download_as_bytearray())
    b64 = base64.b64encode(data).decode()
    return [{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}]


async def transcribe_voice(
    msg: Message, *, api_key: str, base_url: str, model: str, timeout: float = 60.0
) -> str | None:
    """Speech-to-text via an OpenAI-compatible endpoint. Returns None if unavailable."""
    media = msg.voice or msg.audio or msg.video_note
    if media is None or not api_key:
        return None
    if media.file_size and media.file_size > MAX_AUDIO_BYTES:
        return None
    tg_file = await msg.get_bot().get_file(media.file_id)
    data = bytes(await tg_file.download_as_bytearray())
    filename = "voice.ogg" if msg.voice else ("audio.mp3" if msg.audio else "note.mp4")
    try:
        async with httpx.AsyncClient(timeout=timeout) as http:
            resp = await http.post(
                base_url.rstrip("/") + "/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                data={"model": model},
                files={"file": (filename, data)},
            )
        if resp.status_code >= 400:
            logger.warning("STT failed %s: %s", resp.status_code, resp.text[:300])
            return None
        text = str(resp.json().get("text", "")).strip()
        return text or None
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("STT error: %s", exc)
        return None


def describe_non_text(msg: Message) -> str | None:
    """Context text for message types we don't deeply process."""
    if msg.sticker:
        emo = msg.sticker.emoji or ""
        return f"[sticker bheja {emo}]".replace(" ]", "]")
    if msg.animation:
        return "[GIF bheja]"
    if msg.video:
        return "[video bheja]"
    if msg.video_note:
        return "[video note bheja]"
    if msg.voice or msg.audio:
        return "[voice note bheja]"
    if msg.document:
        return f"[file bheji: {msg.document.file_name or 'document'}]"
    if msg.location:
        return "[apni location bheji]"
    if msg.contact:
        return f"[contact bheja: {msg.contact.first_name or ''}]"
    if msg.poll:
        return f"[poll bheja: {msg.poll.question}]"
    if msg.dice:
        return f"[{msg.dice.emoji} dice roll kiya, value {msg.dice.value}]"
    return None
