"""Sağlayıcı havuzu: sıralı deneme, sağlayıcı başına bütçe ve ara verme, OpenAI uyumlu backend."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel

from newsbot.llm.client import (
    BackendFatalError,
    BackendRateLimited,
    BackendResponse,
    BackendTransientError,
    LLMClient,
    LLMError,
    LLMInvalidOutput,
    LLMUnavailable,
)
from newsbot.llm.openai_compat import OpenAICompatBackend, strip_fences
from newsbot.llm.pool import LLMPool, load_llm_config

from conftest import no_sleep


class Answer(BaseModel):
    value: int


class ScriptedBackend:
    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.calls = 0

    async def generate(self, *, model, system, user, schema):
        self.calls += 1
        response = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(response, Exception):
            raise response
        return BackendResponse(text=response)


def client(conn, clock, name, backend, budget=10) -> LLMClient:
    return LLMClient(
        backend, conn, clock, model=f"{name}-model", daily_budget=budget, writer_reserve=0,
        min_interval_seconds=0, sleep=no_sleep, name=name,
    )


async def test_first_available_provider_answers(conn, clock):
    first, second = ScriptedBackend('{"value": 1}'), ScriptedBackend('{"value": 2}')
    pool = LLMPool([client(conn, clock, "a", first), client(conn, clock, "b", second)], {"default": ["a", "b"]})

    assert (await pool.generate("match", "s", "{}", Answer)).value == 1
    assert second.calls == 0


async def test_fatal_error_falls_through_and_blocks_only_that_provider(conn, clock):
    broken, healthy = ScriptedBackend(BackendFatalError("HTTP 401")), ScriptedBackend('{"value": 2}')
    pool = LLMPool([client(conn, clock, "a", broken), client(conn, clock, "b", healthy)], {"default": ["a", "b"]})

    assert (await pool.generate("match", "s", "{}", Answer)).value == 2
    assert pool.route("match")[0].unavailable_reason("match") == "blocked_after_errors"
    assert pool.route("match")[1].unavailable_reason("match") is None
    providers = {row["provider"] for row in conn.execute("SELECT provider FROM llm_usage WHERE requests > 0")}
    assert providers == {"a", "b"}


async def test_budget_is_counted_per_provider(conn, clock):
    small, large = ScriptedBackend('{"value": 1}'), ScriptedBackend('{"value": 2}')
    pool = LLMPool([client(conn, clock, "a", small, budget=1), client(conn, clock, "b", large)], {"default": ["a", "b"]})

    assert (await pool.generate("match", "s", "{}", Answer)).value == 1
    assert (await pool.generate("match", "s", "{}", Answer)).value == 2  # a'nın bütçesi doldu
    assert pool.requests_today() == 2


async def test_invalid_output_everywhere_raises_invalid_output(conn, clock):
    pool = LLMPool(
        [client(conn, clock, "a", ScriptedBackend("not json")), client(conn, clock, "b", ScriptedBackend("{}"))],
        {"default": ["a", "b"]},
    )
    with pytest.raises(LLMInvalidOutput):
        await pool.generate("match", "s", "{}", Answer)


async def test_rate_limited_provider_makes_work_wait(conn, clock):
    pool = LLMPool(
        [client(conn, clock, "a", ScriptedBackend(BackendRateLimited(1))),
         client(conn, clock, "b", ScriptedBackend(BackendFatalError("HTTP 400")))],
        {"default": ["a", "b"]},
    )
    with pytest.raises(LLMUnavailable):  # biri sonra denenebilir: iş kaybolmaz, bekler
        await pool.generate("match", "s", "{}", Answer)


async def test_routes_follow_purpose(conn, clock):
    a, b = ScriptedBackend('{"value": 1}'), ScriptedBackend('{"value": 2}')
    pool = LLMPool([client(conn, clock, "a", a), client(conn, clock, "b", b)], {"writer": ["b", "a"], "default": ["a"]})

    assert (await pool.generate("writer", "s", "{}", Answer)).value == 2
    assert (await pool.generate("match", "s", "{}", Answer)).value == 1
    assert [c.name for c in pool.route("match")] == ["a"]


async def test_empty_pool_is_unavailable(conn, clock):
    pool = LLMPool([], {})
    assert pool.unavailable_reason("match") == "llm_not_configured"
    with pytest.raises(LLMUnavailable):
        await pool.generate("match", "s", "{}", Answer)


def test_bundled_llm_config_is_valid():
    config = load_llm_config(Path(__file__).parents[1] / "config" / "llm.yaml")
    names = {provider.name for provider in config.providers}
    assert names >= {"gemini", "groq", "openrouter"}
    for route in config.routes.values():
        assert set(route) <= names


# --- OpenAI uyumlu backend ---------------------------------------------------


def _backend(handler) -> OpenAICompatBackend:
    return OpenAICompatBackend(
        "https://api.example/v1", "secret", http=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )


async def test_openai_backend_sends_schema_and_parses_answer():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["auth"] = request.headers["authorization"]
        return httpx.Response(200, json={
            "choices": [{"message": {"content": '```json\n{"value": 7}\n```'}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3},
        })

    response = await _backend(handler).generate(model="m", system="sys", user="{}", schema=Answer)

    assert json.loads(response.text) == {"value": 7}
    assert (response.tokens_in, response.tokens_out) == (11, 3)
    assert seen["auth"] == "Bearer secret"
    assert seen["body"]["response_format"] == {"type": "json_object"}
    assert '"value"' in seen["body"]["messages"][0]["content"]  # şema talimatta


@pytest.mark.parametrize(
    "status, expected",
    [(429, BackendRateLimited), (503, BackendTransientError), (401, BackendFatalError), (400, BackendFatalError)],
)
async def test_openai_backend_maps_errors(status, expected):
    backend = _backend(lambda request: httpx.Response(status, headers={"retry-after": "12"}, json={"error": {"message": "no"}}))
    with pytest.raises(expected) as info:
        await backend.generate(model="m", system="s", user="{}", schema=Answer)
    if status == 429:
        assert info.value.retry_after == 12.0


def test_strip_fences():
    assert strip_fences('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert strip_fences('  {"a": 1} ') == '{"a": 1}'


async def test_gazette_client_keeps_its_single_budget(conn, clock):
    """İsimsiz istemci (Telegram gazetesi) eskisi gibi tüm kullanımı tek bütçe sayar."""
    gazette = LLMClient(
        ScriptedBackend('{"value": 1}'), conn, clock, model="m", daily_budget=5, writer_reserve=0,
        min_interval_seconds=0, sleep=no_sleep,
    )
    await gazette.generate("triage", "s", "{}", Answer)
    other = client(conn, clock, "groq", ScriptedBackend('{"value": 1}'))
    await other.generate("match", "s", "{}", Answer)
    assert gazette.requests_today() == 2 and other.requests_today() == 1
    with pytest.raises(LLMError):
        await client(conn, clock, "x", ScriptedBackend(BackendFatalError("bad"))).generate("m", "s", "{}", Answer)
