"""Turns raw LLM output into natural chat bubbles + realistic timing."""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field

from .prompts import ALLOWED_REACTIONS

TG_LIMIT = 4000
MAX_BUBBLES = 4

_REACT_RE = re.compile(r"^\s*\[react\s*:\s*([^\]\s]+)\s*\]\s*", re.IGNORECASE)
_STRAY_REACT_RE = re.compile(r"\[react\s*:[^\]]*\]", re.IGNORECASE)
_REMIND_RE = re.compile(r"\[remind\s*:\s*(\d+)\s*\|\s*([^\]]+?)\s*\]", re.IGNORECASE)
_VOICE_RE = re.compile(r"\[voice\]", re.IGNORECASE)
_CODE_RE = re.compile(r"```[a-zA-Z0-9_+-]*\n?(.*?)```", re.DOTALL)

_AI_TELLS = re.compile(
    r"(as an ai|as a language model|i'?m an ai|main ek ai|ai language model|"
    r"i am here to help|main yahan aapki madad|how can i (help|assist) you today|"
    r"kya main aapki (aur )?(koi )?madad)",
    re.IGNORECASE,
)


@dataclass
class Bubble:
    text: str
    is_code: bool = False


@dataclass
class ParsedReply:
    reaction: str | None = None
    bubbles: list[Bubble] = field(default_factory=list)
    reminders: list[tuple[int, str]] = field(default_factory=list)
    want_voice: bool = False


def _normalize_emoji(e: str) -> str:
    return e.replace("\ufe0f", "")


_ALLOWED_NORM = {_normalize_emoji(e): e for e in ALLOWED_REACTIONS}


def extract_reaction(text: str) -> tuple[str | None, str]:
    m = _REACT_RE.match(text)
    reaction = None
    if m:
        reaction = _ALLOWED_NORM.get(_normalize_emoji(m.group(1)))
        text = text[m.end():]
    text = _STRAY_REACT_RE.sub("", text)
    return reaction, text


def strip_markdown(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", text)
    text = re.sub(r"`([^`\n]+)`", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*•]\s+", "", text, flags=re.MULTILINE)
    return text


def strip_name_prefix(text: str, name: str) -> str:
    return re.sub(rf"^\s*{re.escape(name)}\s*:\s*", "", text, flags=re.IGNORECASE)


def drop_ai_tells(lines: list[str]) -> list[str]:
    kept = [ln for ln in lines if not _AI_TELLS.search(ln)]
    return kept or lines  # never return nothing


def _chunk(text: str, limit: int = TG_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    out, buf = [], ""
    for para in re.split(r"(\s+)", text):
        if len(buf) + len(para) > limit:
            out.append(buf.strip())
            buf = ""
        buf += para
    if buf.strip():
        out.append(buf.strip())
    return out


def _text_to_bubbles(text: str, name: str) -> list[str]:
    text = strip_markdown(strip_name_prefix(text, name))
    lines = [ln.strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    lines = drop_ai_tells(lines)
    if len(lines) > MAX_BUBBLES:
        # Keep the first few short ones separate, glue the rest into one message.
        head = lines[: MAX_BUBBLES - 1]
        tail = "\n".join(lines[MAX_BUBBLES - 1:])
        lines = [*head, tail]
    out: list[str] = []
    for ln in lines:
        out.extend(_chunk(ln))
    return out


def parse_reply(raw: str, persona_name: str) -> ParsedReply:
    cleaned = raw.strip()
    if re.fullmatch(r"\[skip\]\.?", cleaned, re.IGNORECASE):
        return ParsedReply()
    reminders = [(max(1, int(m.group(1))), m.group(2).strip()) for m in _REMIND_RE.finditer(cleaned)]
    cleaned = _REMIND_RE.sub("", cleaned).strip()
    want_voice = bool(_VOICE_RE.search(cleaned))
    cleaned = _VOICE_RE.sub("", cleaned).strip()
    reaction, text = extract_reaction(cleaned)
    result = ParsedReply(reaction=reaction, reminders=reminders, want_voice=want_voice)
    pos = 0
    for m in _CODE_RE.finditer(text):
        for b in _text_to_bubbles(text[pos:m.start()], persona_name):
            result.bubbles.append(Bubble(b))
        code = m.group(1).strip("\n")
        if code.strip():
            for chunk in _chunk(code, TG_LIMIT - 20):
                result.bubbles.append(Bubble(chunk, is_code=True))
        pos = m.end()
    for b in _text_to_bubbles(text[pos:], persona_name):
        result.bubbles.append(Bubble(b))
    return result


def read_delay(incoming_len: int) -> float:
    """Minimal read pause (typing indicator runs during LLM call anyway)."""
    return 0.0


def typing_delay(text: str, cps: float, max_delay: float) -> float:
    base = len(text) / max(cps, 1.0)
    return max(0.15, min(base * random.uniform(0.8, 1.15), max_delay))


def between_bubbles_delay() -> float:
    return random.uniform(0.15, 0.35)
