"""Environment-driven settings. Nothing secret or tunable is hard-coded elsewhere."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on", "y"}


def _ids(name: str) -> set[int]:
    out: set[int] = set()
    for part in os.getenv(name, "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


@dataclass(frozen=True)
class Settings:
    bot_token: str
    # LLM (any OpenAI-compatible endpoint: Gemini, OpenAI, Groq, OpenRouter, Ollama...)
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_vision_model: str
    llm_fallback_model: str
    llm_temperature: float
    llm_max_tokens: int
    llm_timeout: float
    # speech-to-text (OpenAI-compatible /audio/transcriptions, e.g. Groq or OpenAI whisper)
    stt_api_key: str
    stt_base_url: str
    stt_model: str
    # text-to-speech (ElevenLabs only)
    tts_enabled: bool
    elevenlabs_api_keys: tuple[str, ...]
    elevenlabs_voice_id: str
    elevenlabs_model: str
    # behaviour
    default_persona: str
    history_turns: int
    summarize_after: int
    debounce_seconds: float
    typing_cps: float
    max_typing_delay: float
    reaction_chance: float
    rate_limit_per_minute: int
    group_reply_chance: float
    group_convo_window: float
    nudges_enabled: bool
    nudge_after_hours: float
    nudge_check_minutes: int
    quiet_start_hour: int
    quiet_end_hour: int
    tz_offset_minutes: int
    # storage / admin
    db_path: Path
    mongo_uri: str = ""
    mongo_db: str = "tgchatbot"
    admin_ids: set[int] = field(default_factory=set)


def _split_keys(*env_names: str) -> tuple[str, ...]:
    seen: list[str] = []
    for var in env_names:
        for part in os.getenv(var, "").replace(";", ",").split(","):
            k = part.strip()
            if k and k not in seen:
                seen.append(k)
    return tuple(seen)


def _llm_keys() -> str:
    return ",".join(_split_keys("LLM_API_KEY", "LLM_API_KEYS", "GEMINI_API_KEY"))


def load_settings() -> Settings:
    data_dir = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data"))).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    model = os.getenv("LLM_MODEL", "gemini-3.5-flash-lite").strip()
    return Settings(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        llm_api_key=_llm_keys(),
        llm_base_url=os.getenv(
            "LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"
        ).strip(),
        llm_model=model,
        llm_vision_model=os.getenv("LLM_VISION_MODEL", "").strip() or model,
        llm_fallback_model=os.getenv("LLM_FALLBACK_MODEL", "").strip(),
        llm_temperature=_float("LLM_TEMPERATURE", 0.95),
        llm_max_tokens=_int("LLM_MAX_TOKENS", 1024),
        llm_timeout=_float("LLM_TIMEOUT", 60.0),
        stt_api_key=os.getenv("STT_API_KEY", "").strip(),
        stt_base_url=os.getenv("STT_BASE_URL", "https://api.groq.com/openai/v1/").strip(),
        stt_model=os.getenv("STT_MODEL", "whisper-large-v3").strip(),
        tts_enabled=_bool("TTS_ENABLED", True),
        elevenlabs_api_keys=_split_keys("ELEVENLABS_API_KEY", "ELEVENLABS_API_KEYS"),
        elevenlabs_voice_id=os.getenv("ELEVENLABS_VOICE_ID", "cgSgspJ2msm6clMCkdW9").strip() or "cgSgspJ2msm6clMCkdW9",
        elevenlabs_model=os.getenv("ELEVENLABS_MODEL", "eleven_flash_v2_5").strip() or "eleven_flash_v2_5",
        default_persona=os.getenv("DEFAULT_PERSONA", "venu").strip().lower(),
        history_turns=_int("HISTORY_TURNS", 30),
        summarize_after=_int("SUMMARIZE_AFTER", 40),
        debounce_seconds=_float("DEBOUNCE_SECONDS", 0.25),
        typing_cps=_float("TYPING_CHARS_PER_SEC", 80.0),
        max_typing_delay=_float("MAX_TYPING_DELAY", 0.4),
        reaction_chance=_float("REACTION_CHANCE", 0.25),
        rate_limit_per_minute=_int("RATE_LIMIT_PER_MINUTE", 20),
        group_reply_chance=_float("GROUP_RANDOM_REPLY_CHANCE", 0.0),
        group_convo_window=_float("GROUP_CONVO_WINDOW_SECONDS", 120.0),
        nudges_enabled=_bool("NUDGES_ENABLED", True),
        nudge_after_hours=_float("NUDGE_AFTER_HOURS", 20.0),
        nudge_check_minutes=_int("NUDGE_CHECK_MINUTES", 30),
        quiet_start_hour=_int("QUIET_START_HOUR", 23),
        quiet_end_hour=_int("QUIET_END_HOUR", 9),
        tz_offset_minutes=_int("TZ_OFFSET_MINUTES", 330),
        db_path=data_dir / os.getenv("DB_FILE", "chatbot.db"),
        mongo_uri=os.getenv("MONGO_URI", "").strip(),
        mongo_db=os.getenv("MONGO_DB", "tgchatbot").strip() or "tgchatbot",
        admin_ids=_ids("ADMIN_IDS"),
    )
