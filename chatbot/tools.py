"""Lightweight external tools: Edge TTS voice, weather, live web search, song finder."""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import quote_plus

import httpx

logger = logging.getLogger("chatbot.tools")

_WEATHER_RE = re.compile(
    r"\b(weather|mausam|temperature|temp|barish|rain|garmi|sardi|thandi)\b", re.IGNORECASE
)
_LIVE_RE = re.compile(
    r"\b(score|match|cricket|ipl|world\s*cup|news|khabar|price|rate|bitcoin|btc|gold|"
    r"nifty|sensex|winner|won|result|live|latest|aaj\s+ka)\b",
    re.IGNORECASE,
)


_TTS_PROMPT = (
    "Convert this Roman Hinglish chat message into spoken Hindi-English for a Hindi TTS voice. "
    "Write EVERY Hindi word in Devanagari script (including मैं, हूँ, है, नहीं, फिर, कर, रही, रहा, क्या, तो, और, भी, हो, जाती, पी). "
    "Only keep genuine English words (like coffee, shift, movie, sorry, ok) in English. "
    'Example: "fir kya hua, main abhi coffee pi rhi hu, nhi to late ho jati" -> '
    '"फिर क्या हुआ, मैं अभी coffee पी रही हूँ, नहीं तो late हो जाती". '
    "Output ONLY the final text.\n\n"
)


def clean_tts_text(text: str) -> str:
    """Strip emojis/pictographs while preserving Devanagari matras and English punctuation."""
    return re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf]", "", text).strip()


async def prepare_voice_text(text: str, llm: Any = None) -> str:
    """Convert Roman Hinglish into Devanagari-Hindi + English so hi-IN TTS speaks naturally."""
    cleaned = clean_tts_text(text)
    if not cleaned or llm is None:
        return cleaned
    try:
        out = await llm.chat(
            [{"role": "user", "content": _TTS_PROMPT + cleaned}],
            temperature=0.0,
            max_tokens=250,
        )
        return clean_tts_text(out) or cleaned
    except Exception as exc:
        logger.debug("TTS transliteration failed: %s", exc)
        return cleaned


_eleven_idx = 0


async def _elevenlabs_tts(
    text: str,
    *,
    keys: tuple[str, ...],
    voice_id: str,
    model_id: str,
) -> bytes | None:
    global _eleven_idx
    if not keys:
        return None
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    payload = {
        "text": text[:500],
        "model_id": model_id,
        "voice_settings": {
            "stability": 0.35,
            "similarity_boost": 0.80,
            "style": 0.50,
            "use_speaker_boost": True,
        },
    }
    async with httpx.AsyncClient(timeout=15.0) as http:
        for _ in range(len(keys)):
            idx = _eleven_idx % len(keys)
            key = keys[idx]
            try:
                resp = await http.post(
                    url,
                    json=payload,
                    headers={"xi-api-key": key, "Accept": "audio/mpeg"},
                )
                if resp.status_code == 200 and resp.content:
                    return resp.content
                logger.warning("ElevenLabs key #%d failed (%s): %s", idx + 1, resp.status_code, resp.text[:200])
                if resp.status_code in (401, 402, 429):
                    _eleven_idx = (idx + 1) % len(keys)
                    continue
                return None
            except httpx.HTTPError as exc:
                logger.warning("ElevenLabs key #%d network error: %s", idx + 1, exc)
                _eleven_idx = (idx + 1) % len(keys)
    return None


async def text_to_voice(
    text: str,
    *,
    eleven_keys: tuple[str, ...] = (),
    eleven_voice_id: str = "cgSgspJ2msm6clMCkdW9",
    eleven_model: str = "eleven_flash_v2_5",
) -> bytes | None:
    """Synthesize Hindi/Hinglish text into MP3 audio bytes using ElevenLabs only."""
    clean = clean_tts_text(text)
    if not clean or not eleven_keys:
        return None
    return await _elevenlabs_tts(
        clean, keys=eleven_keys, voice_id=eleven_voice_id, model_id=eleven_model
    )


async def fetch_weather(city: str = "Mumbai") -> str | None:
    """Fetch concise current weather from wttr.in."""
    target = quote_plus(city.strip() or "Mumbai")
    url = f"https://wttr.in/{target}?format=%l:+%C,+%t+(feels+%f),+humidity+%h,+wind+%w"
    try:
        async with httpx.AsyncClient(timeout=5.0) as http:
            resp = await http.get(url, headers={"User-Agent": "curl/8.0"})
        if resp.status_code == 200:
            txt = resp.text.strip()
            if txt and "Unknown location" not in txt and "<html" not in txt.lower():
                return txt[:250]
    except httpx.HTTPError as exc:
        logger.debug("weather fetch failed: %s", exc)
    return None


def _extract_city(text: str) -> str:
    m = re.search(
        r"\b(?:in|me|at|of|ka|ki)\s+([A-Za-z][A-Za-z\s]{1,22}?)(?:\s+(?:ka|ki|me|weather|mausam|temp|barish)|[?!.,]|$)",
        text,
        re.IGNORECASE,
    )
    if m:
        candidate = m.group(1).strip()
        if candidate.lower() not in {"aaj", "abhi", "kal", "kya", "kaisa", "kaisi", "idhar", "yaha"}:
            return candidate
    return "Mumbai"


async def web_search(query: str) -> str | None:
    """Fetch quick live snippets via DuckDuckGo Instant Answer + HTML fallback."""
    q = quote_plus(query.strip()[:160])
    try:
        async with httpx.AsyncClient(timeout=5.5, follow_redirects=True) as http:
            resp = await http.get(
                f"https://api.duckduckgo.com/?q={q}&format=json&no_html=1&skip_disambig=1"
            )
            if resp.status_code == 200:
                data = resp.json()
                abstract = (data.get("AbstractText") or data.get("Answer") or "").strip()
                if abstract:
                    return abstract[:350]
                topics = [
                    t.get("Text", "") for t in (data.get("RelatedTopics") or [])[:3]
                    if isinstance(t, dict) and t.get("Text")
                ]
                if topics:
                    return " | ".join(topics)[:350]

            html_resp = await http.get(
                f"https://html.duckduckgo.com/html/?q={q}",
                headers={"User-Agent": "Mozilla/5.0"},
            )
            if html_resp.status_code == 200:
                snippets = re.findall(
                    r'class="result__snippet"[^>]*>(.*?)</a>', html_resp.text, re.DOTALL
                )
                clean = [re.sub(r"<[^>]+>", "", s).strip() for s in snippets[:2]]
                clean = [c for c in clean if c]
                if clean:
                    return " | ".join(clean)[:380]
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("web_search failed: %s", exc)
    return None


async def maybe_live_context(text: str) -> str | None:
    """Return a short live info string when the user asks about weather, scores, or news."""
    if _WEATHER_RE.search(text):
        city = _extract_city(text)
        w = await fetch_weather(city)
        if w:
            return f"Live weather ({city}): {w}"
    if _LIVE_RE.search(text):
        res = await web_search(text)
        if res:
            return f"Live web info: {res}"
    return None


async def search_song(query: str) -> dict[str, Any] | None:
    """Find a song via iTunes Search API + return preview audio URL and YouTube search link."""
    q = query.strip()
    if not q:
        return None
    yt_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}"
    try:
        async with httpx.AsyncClient(timeout=6.0) as http:
            resp = await http.get(
                "https://itunes.apple.com/search",
                params={"term": q, "media": "music", "limit": 1},
            )
        if resp.status_code == 200:
            results = resp.json().get("results") or []
            if results:
                r = results[0]
                return {
                    "title": r.get("trackName") or q,
                    "artist": r.get("artistName") or "Unknown",
                    "album": r.get("collectionName") or "",
                    "preview_url": r.get("previewUrl") or "",
                    "track_url": r.get("trackViewUrl") or yt_url,
                    "yt_url": yt_url,
                }
    except (httpx.HTTPError, ValueError) as exc:
        logger.debug("search_song failed: %s", exc)
    return {"title": q, "artist": "", "album": "", "preview_url": "", "track_url": yt_url, "yt_url": yt_url}
