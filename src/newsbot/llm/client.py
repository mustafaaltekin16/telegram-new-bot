"""Gemini sarmalayıcısı: hız sınırı, günlük bütçe, 429 yönetimi, yeniden deneme, JSON doğrulama.

Gemini'ye özgü her şey `GeminiBackend` içindedir; başka bir API'ye (ör. Interactions) geçiş
yalnızca bu sınıfı değiştirir. Testler sahte bir backend verir.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from ..clock import PACIFIC, Clock, from_iso, pacific_date, to_iso
from ..db import kv_get, kv_set
from ..observability import get_logger

log = get_logger(__name__)

BLOCKED_UNTIL_KEY = "llm_blocked_until"
MAX_ATTEMPTS = 3
REQUEST_TIMEOUT_SECONDS = 120
MAX_OUTPUT_TOKENS = 8192

SchemaT = TypeVar("SchemaT", bound=BaseModel)


class LLMError(Exception):
    """Yeniden denemeyle düzelmeyecek hata (yanlış model adı, geçersiz anahtar vb.)."""


class LLMUnavailable(LLMError):
    """Kota, bütçe ya da geçici kesinti. İş kuyrukta kalır, sonraki döngüde tekrar denenir."""


class LLMInvalidOutput(LLMError):
    """Model şemaya uymayan çıktı verdi."""


class BackendRateLimited(Exception):
    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("rate limited")
        self.retry_after = retry_after


class BackendTransientError(Exception):
    pass


class BackendFatalError(Exception):
    pass


@dataclass
class BackendResponse:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0


class Backend(Protocol):
    async def generate(self, *, model: str, system: str, user: str, schema: type[BaseModel]) -> BackendResponse: ...


def _transport_errors() -> tuple[type[BaseException], ...]:
    """SDK, kurulu olana göre farklı HTTP istemcileri kullanır; ağ hataları hepsinden gelebilir."""
    import importlib

    found: list[type[BaseException]] = [TimeoutError, OSError]
    for module_name, attribute in (("httpx", "HTTPError"), ("httpx2", "HTTPError"), ("aiohttp", "ClientError")):
        try:
            found.append(getattr(importlib.import_module(module_name), attribute))
        except (ImportError, AttributeError):
            continue  # bu istemci kurulu değil; SDK onu kullanamaz
    return tuple(found)


class GeminiBackend:
    def __init__(self, api_key: str) -> None:
        from google import genai

        self._client = genai.Client(api_key=api_key)

    async def generate(self, *, model: str, system: str, user: str, schema: type[BaseModel]) -> BackendResponse:
        from google.genai import errors, types

        config = types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            response_schema=schema,
            max_output_tokens=MAX_OUTPUT_TOKENS,
        )
        try:
            response = await asyncio.wait_for(
                self._client.aio.models.generate_content(model=model, contents=user, config=config),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except errors.APIError as exc:
            code = getattr(exc, "code", None)
            if code == 429:
                raise BackendRateLimited() from exc
            if isinstance(code, int) and code >= 500:
                raise BackendTransientError(f"HTTP {code}") from exc
            raise BackendFatalError(f"HTTP {code}: {getattr(exc, 'message', '')}") from exc
        except _transport_errors() as exc:
            raise BackendTransientError(type(exc).__name__) from exc

        usage = response.usage_metadata
        return BackendResponse(
            text=response.text or "",
            tokens_in=getattr(usage, "prompt_token_count", 0) or 0,
            tokens_out=getattr(usage, "candidates_token_count", 0) or 0,
        )


class LLMClient:
    def __init__(
        self,
        backend: Backend,
        conn: sqlite3.Connection,
        clock: Clock,
        *,
        model: str,
        daily_budget: int,
        writer_reserve: int,
        min_interval_seconds: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        name: str | None = None,
    ) -> None:
        # `name` verilirse istemci bir sağlayıcı havuzunun üyesidir: bütçesi ve ara verme durumu
        # yalnızca kendi kullanımından sayılır. Verilmezse (gazete) tüm kullanım tek bütçedir.
        self.name = name
        self._blocked_key = BLOCKED_UNTIL_KEY if name is None else f"{BLOCKED_UNTIL_KEY}:{name}"
        self._backend = backend
        self._conn = conn
        self._clock = clock
        self._model = model
        self._daily_budget = daily_budget
        self._writer_reserve = writer_reserve
        self._min_interval = min_interval_seconds
        self._sleep = sleep
        self._last_request_at = 0.0
        self._lock = asyncio.Lock()  # aynı anda tek istek

    def unavailable_reason(self, purpose: str) -> str | None:
        """İstek atılamayacaksa nedenini, atılabilecekse None döner."""
        blocked_until = kv_get(self._conn, self._blocked_key)
        if blocked_until and from_iso(blocked_until) > self._clock.now():
            return "blocked_after_errors"
        # Son istekler yazara ayrılır: triage ya da uzun okuma bütçeyi bitirirse gönderiler yazılamaz.
        limit = self._daily_budget - (0 if purpose == "writer" else self._writer_reserve)
        if self.requests_today() >= limit:
            return "daily_budget_exhausted"
        return None

    def has_headroom(self, burst: int) -> bool:
        """Anlık akış payı var mı? Günlük bütçe güne eşit yayılmış sayılır; harcama bu çizginin en
        fazla `burst` istek önüne geçebilir. Böylece sakin saatlerde biriken pay yoğun saatlerde
        beklemeden kullanılır, ama gün ortasında bütçe bitmez."""
        if burst <= 0:
            return False
        local = self._clock.now().astimezone(PACIFIC)
        elapsed = (local.hour * 3600 + local.minute * 60 + local.second) / 86400
        allowed = min(self._daily_budget * elapsed + burst, self._daily_budget - self._writer_reserve)
        return self.requests_today() < allowed

    def requests_today(self) -> int:
        day = pacific_date(self._clock.now())
        if self.name is None:
            row = self._conn.execute("SELECT COALESCE(SUM(requests), 0) FROM llm_usage WHERE pacific_date = ?", (day,))
        else:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(requests), 0) FROM llm_usage WHERE pacific_date = ? AND provider = ?",
                (day, self.name),
            )
        return row.fetchone()[0]

    @property
    def daily_budget(self) -> int:
        return self._daily_budget

    @property
    def model(self) -> str:
        return self._model

    async def generate(self, purpose: str, system: str, user: str, schema: type[SchemaT]) -> SchemaT:
        async with self._lock:
            return await self._generate(purpose, system, user, schema)

    async def _generate(self, purpose: str, system: str, user: str, schema: type[SchemaT]) -> SchemaT:
        started = time.monotonic()
        attempts = 0
        outcome = "error"
        tokens_in = tokens_out = 0
        try:
            for attempt in range(1, MAX_ATTEMPTS + 1):
                reason = self.unavailable_reason(purpose)
                if reason:
                    outcome = reason
                    raise LLMUnavailable(reason)
                await self._pace()
                attempts = attempt
                self._record(purpose, requests=1)
                try:
                    response = await self._backend.generate(
                        model=self._model, system=system, user=user, schema=schema
                    )
                except BackendRateLimited as exc:
                    self._record(purpose, http_429=1)
                    outcome = "rate_limited"
                    if attempt == MAX_ATTEMPTS:
                        self._block_for(timedelta(hours=1))
                        raise LLMUnavailable("rate_limited") from exc
                    await self._sleep(min(exc.retry_after or 20.0, 60.0))
                    continue
                except BackendTransientError as exc:
                    outcome = "transient_error"
                    if attempt == MAX_ATTEMPTS:
                        # Kesinti sürerken her döngüde bütçe harcanmasın diye kısa bir ara verilir.
                        self._block_for(timedelta(minutes=10))
                        raise LLMUnavailable(f"transient: {exc}") from exc
                    await self._sleep(5.0 * attempt)
                    continue
                except BackendFatalError as exc:
                    outcome = "fatal_error"
                    # Yanlış model adı ya da anahtar: düzeltilene kadar her döngüde denemek anlamsız.
                    self._block_for(timedelta(minutes=30))
                    raise LLMError(str(exc)) from exc

                tokens_in, tokens_out = response.tokens_in, response.tokens_out
                self._record(purpose, tokens_in=tokens_in, tokens_out=tokens_out)
                try:
                    parsed = schema.model_validate_json(response.text)
                except ValidationError as exc:
                    outcome = "invalid_output"
                    raise LLMInvalidOutput(f"{exc.error_count()} doğrulama hatası") from exc
                outcome = "ok"
                return parsed
            raise LLMUnavailable(outcome)
        finally:
            # Dış çağrı başına tek satır; prompt ve yanıt içeriği loglanmaz.
            log.info(
                "llm request completed",
                _event="llm.request",
                purpose=purpose,
                provider=self.name,
                model=self._model,
                outcome=outcome,
                attempts=attempts,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

    async def _pace(self) -> None:
        wait = self._min_interval - (time.monotonic() - self._last_request_at)
        if self._last_request_at and wait > 0:
            await self._sleep(wait)
        self._last_request_at = time.monotonic()

    def _block_for(self, duration: timedelta) -> None:
        kv_set(self._conn, self._blocked_key, to_iso(self._clock.now() + duration))

    def _record(self, purpose: str, **increments: int) -> None:
        columns = {"requests": 0, "tokens_in": 0, "tokens_out": 0, "http_429": 0, **increments}
        self._conn.execute(
            "INSERT INTO llm_usage (pacific_date, model, purpose, requests, tokens_in, tokens_out, http_429, provider) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(pacific_date, model, purpose) DO UPDATE SET "
            "requests = requests + excluded.requests, tokens_in = tokens_in + excluded.tokens_in, "
            "tokens_out = tokens_out + excluded.tokens_out, http_429 = http_429 + excluded.http_429",
            (
                pacific_date(self._clock.now()),
                self._model,
                purpose,
                columns["requests"],
                columns["tokens_in"],
                columns["tokens_out"],
                columns["http_429"],
                self.name or "gemini",
            ),
        )
