"""Kullanıcıların girdiği adresleri çeken istemci yerel ağa istek atmaz, yönlendirmeyle de."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx
import pytest

from newsbot import extract
from newsbot.collect.base import FetchError, fetch_bytes, make_http_client


@pytest.fixture
def fake_dns(monkeypatch):
    async def is_public(url: str) -> bool:
        return urlsplit(url).hostname not in ("127.0.0.1", "169.254.169.254", "intranet.local")

    monkeypatch.setattr(extract, "is_public_http_url", is_public)


def _transport(seen: list[str]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "news.example":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8000/admin"})
        return httpx.Response(200, content=b"<rss/>")

    return httpx.MockTransport(handler)


async def test_redirect_to_private_address_is_blocked(fake_dns):
    seen: list[str] = []
    async with make_http_client(public_only=True, transport=_transport(seen)) as http:
        with pytest.raises(FetchError):
            await fetch_bytes(http, "https://news.example/feed")
    assert seen == ["https://news.example/feed"]  # yerel adrese hiç gidilmedi


async def test_private_address_is_blocked_directly(fake_dns):
    seen: list[str] = []
    async with make_http_client(public_only=True, transport=_transport(seen)) as http:
        with pytest.raises(FetchError):
            await fetch_bytes(http, "http://169.254.169.254/latest/meta-data")
    assert seen == []


async def test_public_address_passes(fake_dns):
    seen: list[str] = []
    async with make_http_client(public_only=True, transport=_transport(seen)) as http:
        status, body, _headers = await fetch_bytes(http, "https://other.example/feed")
    assert status == 200 and body == b"<rss/>"


async def test_default_client_is_unchanged(fake_dns):
    seen: list[str] = []
    async with make_http_client(transport=_transport(seen)) as http:
        await fetch_bytes(http, "https://news.example/feed")
    assert seen == ["https://news.example/feed", "http://127.0.0.1:8000/admin"]
