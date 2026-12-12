# TGChatBot — Hinglish chatbot for Telegram that talks like a real person

Anyone can DM this bot (or tag it in a group) and chat with it the way they'd chat with a friend on WhatsApp: short Hinglish messages, split into separate bubbles, with typing delays, emoji reactions, and memory of past conversations.

## What it does

| Feature | Details |
|---|---|
| **Talks like a person** | A detailed style guide in the prompt: short lines, Roman Hinglish, lowercase, no markdown, no "As an AI…" phrasing, its own opinions, and awareness of the time of day. An output filter also removes markdown, name prefixes, and assistant-style phrases. |
| **4 personas** | `riya` (Delhi, bubbly), `aarav` (Mumbai, sarcastic bro), `meera` (calm, caring), `kabir` (Jaipur, musician, deep talks). Each has a backstory, slang, and the right gender for Hindi verbs. Switch with `/persona`. |
| **Realistic pacing** | Short "reading" pause, a typing indicator that lasts as long as the text would take to type, and multi-line replies sent as separate bubbles. |
| **Message batching** | If you send "hii" / "kya kar rha" / "bore ho rha" quickly, it waits for you to finish and gives one reply to all three. |
| **Reactions** | Sometimes reacts to your message with 🔥 😭 🤣 👀 etc. For "ok" or "gn" it may only react and not reply. |
| **Long-term memory** | Every 6 messages it updates notes about the user (name, city, job, ongoing things). `/memory` shows the notes. |
| **Rolling summary** | Older chat history gets summarized so long conversations stay coherent without hitting token limits. |
| **Photos** | Looks at the photo and comments on it (vision model). |
| **Voice notes** | Converted to text with Whisper (optional `STT_API_KEY`). Without a key, it says casually that it can't listen right now. |
| **Stickers, GIFs, files, location, polls, dice** | Gets a description of what was sent and reacts to it naturally. |
| **Code** | If someone asks for help, code is sent as a properly formatted block. |
| **Proactive check-ins** | After about 20h of silence it sends one "kaha gayab ho" style message that refers to its memory. It stays quiet at night, sends at most one per silence, and users can opt out with `/nudges off`. |
| **Groups** | Replies when tagged, when someone replies to it, or when its name comes up. It reads the rest of the group chat for context. |
| **Safety** | Turns down explicit, hateful, or illegal requests. If someone seriously asks whether it's a bot, it admits it. For self-harm talk it responds with care and gives the Tele-MANAS 14416 helpline. |
| **Admin** | `/stats`, `/broadcast <msg>`, `/ban <id>`, `/unban <id>`; only users listed in `ADMIN_IDS` can use them. |
| **Reliability** | Retries, a fallback model, per-user rate limits, and casual fallback replies if the LLM fails. |

## Setup

```bash
cd TGChatBot
uv venv --python 3.12 .venv            # or: python3.12 -m venv .venv
uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env                   # fill TELEGRAM_BOT_TOKEN and LLM_API_KEY
.venv/bin/python main.py
```

1. **Bot token**: create a bot with [@BotFather](https://t.me/BotFather) → `/newbot`.
2. **LLM key**: by default it uses Google Gemini (free key at https://aistudio.google.com/apikey). Any OpenAI-compatible provider works (OpenAI, Groq, OpenRouter, Ollama); see `.env.example`.
3. **Groups (optional)**: in BotFather → `/setprivacy` → *Disable*. This lets the bot read group messages for context. Without it, the bot only sees messages where it's tagged.

## User commands

`/start` `/persona` `/nickname <naam>` `/memory` `/reset` `/forget` `/nudges on|off` `/help`

## Deploy

- **Docker**: `docker build -t tgchatbot . && docker run -d --env-file .env -v tgchat-data:/data tgchatbot`
- **Railway / Render / Heroku**: the `Procfile` worker runs `python main.py`. Point `DATA_DIR` at a persistent volume, because the SQLite database is stored there.

## Project layout

```
main.py                 entrypoint, handler wiring
chatbot/
  config.py             all settings from env
  personas.py           character definitions
  prompts.py            system prompt (the "human" style guide), memory/summary/nudge prompts
  llm.py                OpenAI-compatible async client with retry + fallback model
  brain.py              context building, LLM calls, memory + summary maintenance
  humanizer.py          LLM output -> clean bubbles, reactions, typing timings
  conversation.py       per-chat debounce queue, typing indicator, delivery
  handlers.py           Telegram message/command/button handlers, admin tools
  media.py              photo -> vision, voice -> Whisper, other media -> context
  nudger.py             proactive check-in loop
  storage.py            SQLite (users, chats, messages)
tests/                  pytest suite (fake LLM + fake Telegram bot)
```

## Tests

```bash
uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

## Tuning the feel

- Reply speed: `TYPING_CHARS_PER_SEC`, `MAX_TYPING_DELAY`, `DEBOUNCE_SECONDS`
- Creativity: `LLM_TEMPERATURE` (0.9–1.0 feels most natural)
- Personality: edit `chatbot/personas.py`, or `STYLE_RULES` in `chatbot/prompts.py`
