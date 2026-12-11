"""OpenAI uyumlu sohbet API'leri (Groq, OpenRouter ve benzerleri) için backend.

Bu API'lerin çoğu Gemini'deki gibi şemaya zorlanmış çıktı vermez: şema talimata yazılır, JSON
modu istenir ve dönen metin `LLMClient` içinde Pydantic ile doğrulanır.
"""

from __future__ import annotations

import json
import re

import httpx
from pydantic import BaseModel

from .client import (
    MAX_OUTPUT_TOKENS,
    REQUEST_TIMEOUT_SECONDS,
    BackendFatalError,
    BackendRateLimited,
    BackendResponse,
    BackendTransientError,
)

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)

JSON_INSTRUCTION = (
    "\n\nOutput format: reply with one JSON object only. No prose before or after it, no code fences. "
    "It must validate against this JSON Schema:\n"
)


class OpenAICompatBackend:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        json_mode: bool = True,
        http: httpx.AsyncClient | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}", **(extra_headers or {})}
        self._json_mode = json_mode
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=10.0))

    async def generate(self, *, model: str, system: str, user: str, schema: type[BaseModel]) -> BackendResponse:
        schema_text = json.dumps(schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"))
        body: dict = {
            "model": model,
            "messages": [
                {"role": "system", "content": system + JSON_INSTRUCTION + schema_text},
                {"role": "user", "content": user},
            ],
            "max_tokens": MAX_OUTPUT_TOKENS,
            "temperature": 0.2,
        }
        if self._json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            response = await self._http.post(self._url, json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            raise BackendTransientError(type(exc).__name__) from exc

        if response.status_code == 429:
            raise BackendRateLimited(_retry_after(response))
        if response.status_code >= 500:
            raise BackendTransientError(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            raise BackendFatalError(f"HTTP {response.status_code}: {_error_message(response)}")
        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"] or ""
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise BackendTransientError("unexpected response shape") from exc
        usage = data.get("usage") or {}
        return BackendResponse(
            text=strip_fences(content),
            tokens_in=int(usage.get("prompt_tokens") or 0),
            tokens_out=int(usage.get("completion_tokens") or 0),
        )

    async def aclose(self) -> None:
        await self._http.aclose()


def strip_fences(text: str) -> str:
    """Bazı modeller JSON modunda bile cevabı ```json ... ``` içine koyar."""
    match = _FENCE_RE.match(text)
    return match.group(1) if match else text.strip()


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after")
    try:
        return float(value) if value else None
    except ValueError:
        return None


def _error_message(response: httpx.Response) -> str:
    """Hata gövdesinden kısa bir mesaj; anahtar ya da istek içeriği loglanmaz."""
    try:
        error = response.json().get("error")
    except ValueError:
        return ""
    message = error.get("message", "") if isinstance(error, dict) else str(error or "")
    return message[:200]
