"""Thin async client for any OpenAI-compatible /chat/completions endpoint."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

logger = logging.getLogger("chatbot.llm")

Message = dict[str, Any]


class LLMError(RuntimeError):
    pass


class LLMClient:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        fallback_model: str = "",
        temperature: float = 0.9,
        max_tokens: int = 1024,
        timeout: float = 60.0,
    ) -> None:
        self.api_keys = [k.strip() for k in api_key.split(",") if k.strip()]
        self.api_key = self.api_keys[0] if self.api_keys else ""
        self._key_idx = 0
        self.base_url = base_url.rstrip("/") + "/"
        self.model = model
        self.fallback_model = fallback_model
        self.temperature = temperature
        self.max_tokens = max_tokens
        self._http = httpx.AsyncClient(timeout=timeout)

    async def close(self) -> None:
        await self._http.aclose()

    async def chat(
        self,
        messages: list[Message],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        retries: int = 2,
    ) -> str:
        models = [model or self.model]
        if self.fallback_model and self.fallback_model not in models:
            models.append(self.fallback_model)

        last_err: Exception | None = None
        max_attempts = max(retries + 1, len(self.api_keys))
        for mdl in models:
            for attempt in range(max_attempts):
                try:
                    return await self._call(mdl, messages, temperature, max_tokens)
                except LLMError as exc:
                    last_err = exc
                    msg = str(exc)
                    key_err = any(code in msg for code in ("429", "401", "403"))
                    retryable = key_err or any(code in msg for code in ("500", "502", "503", "504"))
                    logger.warning("LLM %s attempt %d failed: %s", mdl, attempt + 1, msg[:300])
                    if not retryable:
                        break
                    if key_err and len(self.api_keys) > 1:
                        self._key_idx = (self._key_idx + 1) % len(self.api_keys)
                        logger.info("Rotating to LLM API key #%d", self._key_idx + 1)
                        continue
                    await asyncio.sleep(1.5 * (attempt + 1))
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_err = exc
                    logger.warning("LLM %s network error: %s", mdl, exc)
                    await asyncio.sleep(1.0 * (attempt + 1))
        raise LLMError(f"all LLM attempts failed: {last_err}")

    async def _call(
        self,
        model: str,
        messages: list[Message],
        temperature: float | None,
        max_tokens: int | None,
    ) -> str:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.temperature if temperature is None else temperature,
            "max_tokens": max_tokens or self.max_tokens,
        }
        key = self.api_keys[self._key_idx] if self.api_keys else ""
        resp = await self._http.post(
            self.base_url + "chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {key}"},
        )
        if resp.status_code >= 400:
            raise LLMError(f"HTTP {resp.status_code}: {resp.text[:500]}")
        data = resp.json()
        try:
            content = data["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"bad response shape: {str(data)[:300]}") from exc
        if isinstance(content, list):  # some providers return content parts
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        content = content.strip()
        if not content:
            raise LLMError("HTTP 503: empty completion")  # treat as retryable
        return content
