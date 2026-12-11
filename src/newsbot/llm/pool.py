"""Birden fazla ücretsiz LLM sağlayıcısını tek istemci gibi kullanan havuz.

Her iş türünün (eşleştirme, yazım, ajan kurulumu) bir sağlayıcı sırası vardır. İstek sıradaki ilk
kullanılabilir sağlayıcıya gider; kota, kesinti, geçersiz çıktı ya da kalıcı hatada bir sonrakine
geçilir. Her sağlayıcının günlük bütçesi, hız sınırı ve ara verme durumu kendi `LLMClient`'ındadır.

`LLMClient` ile aynı arayüzü sunar (`generate`, `unavailable_reason`, `has_headroom`), bu yüzden
yazar ve diğer çağıranlar değişmeden kullanır.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Literal, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ..clock import Clock
from ..observability import get_logger
from .client import GeminiBackend, LLMClient, LLMError, LLMUnavailable

log = get_logger(__name__)

SchemaT = TypeVar("SchemaT", bound=BaseModel)


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Literal["gemini", "openai"]
    model: str
    base_url: str | None = None  # openai türü için
    daily_budget: int = Field(ge=0)
    min_interval_seconds: float = Field(default=4.0, ge=0)
    writer_reserve: int = Field(default=0, ge=0)
    json_mode: bool = True  # openai türü: sağlayıcı response_format=json_object destekliyor mu
    headers: dict[str, str] = {}


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    providers: list[ProviderConfig]
    # iş türü -> sağlayıcı sırası; "default" tanımsız iş türleri içindir
    routes: dict[str, list[str]] = {}


def load_llm_config(path: Path) -> LLMConfig:
    return LLMConfig(**(yaml.safe_load(path.read_text(encoding="utf-8")) or {}))


class LLMPool:
    def __init__(self, clients: list[LLMClient], routes: dict[str, list[str]]) -> None:
        self._clients = {client.name: client for client in clients}
        self._routes = routes

    @property
    def clients(self) -> list[LLMClient]:
        return list(self._clients.values())

    def route(self, purpose: str) -> list[LLMClient]:
        names = self._routes.get(purpose) or self._routes.get("default") or list(self._clients)
        return [self._clients[name] for name in names if name in self._clients]

    def unavailable_reason(self, purpose: str) -> str | None:
        reasons = []
        for client in self.route(purpose):
            reason = client.unavailable_reason(purpose)
            if reason is None:
                return None
            reasons.append(reason)
        return reasons[0] if reasons else "llm_not_configured"

    def has_headroom(self, burst: int) -> bool:
        return any(client.has_headroom(burst) for client in self._clients.values())

    def requests_today(self) -> int:
        return sum(client.requests_today() for client in self._clients.values())

    async def generate(self, purpose: str, system: str, user: str, schema: type[SchemaT]) -> SchemaT:
        unavailable: LLMUnavailable | None = None
        last_error: LLMError | None = None
        for client in self.route(purpose):
            reason = client.unavailable_reason(purpose)
            if reason:
                unavailable = unavailable or LLMUnavailable(reason)
                continue
            try:
                return await client.generate(purpose, system, user, schema)
            except LLMUnavailable as exc:
                unavailable = exc
            except LLMError as exc:  # geçersiz çıktı ya da kalıcı hata: sıradaki sağlayıcı denenir
                last_error = exc
            log.info("llm provider skipped", _event="llm.fallback", purpose=purpose, provider=client.name)
        # Biri sonra tekrar denenebilecek durumdaysa (kota, kesinti) iş beklesin; değilse hata yükselir.
        if unavailable is not None:
            raise unavailable
        if last_error is not None:
            raise last_error
        raise LLMUnavailable("llm_not_configured")


def build_pool(
    config: LLMConfig,
    api_keys: dict[str, SecretStr | None],
    conn: sqlite3.Connection,
    clock: Clock,
) -> LLMPool | None:
    """Anahtarı tanımlı sağlayıcılarla havuz kurar; hiçbirinin anahtarı yoksa None."""
    clients = []
    for provider in config.providers:
        key = api_keys.get(provider.name)
        if key is None or not key.get_secret_value():
            continue
        if provider.kind == "gemini":
            backend = GeminiBackend(key.get_secret_value())
        else:
            from .openai_compat import OpenAICompatBackend

            if not provider.base_url:
                raise ValueError(f"{provider.name}: openai türü sağlayıcı için base_url gerekli")
            backend = OpenAICompatBackend(
                provider.base_url, key.get_secret_value(), json_mode=provider.json_mode, extra_headers=provider.headers
            )
        clients.append(
            LLMClient(
                backend, conn, clock,
                model=provider.model,
                daily_budget=provider.daily_budget,
                writer_reserve=provider.writer_reserve,
                min_interval_seconds=provider.min_interval_seconds,
                name=provider.name,
            )
        )
    return LLMPool(clients, config.routes) if clients else None
