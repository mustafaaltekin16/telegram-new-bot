"""Adaptörlerin ortak veri tipleri ve HTTP yardımcıları."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import httpx

MAX_RESPONSE_BYTES = 5_000_000
USER_AGENT = "newsbot/0.1 (feed reader)"


class FetchError(Exception):
    """Kaynak çekilemedi ya da içerik işlenemedi."""


@dataclass
class RawItem:
    external_id: str
    url: str
    title: str
    snippet: str = ""
    body_text: str | None = None
    published_at: datetime | None = None
    discussion_url: str | None = None
    metrics: dict = field(default_factory=dict)


@dataclass
class SourceState:
    etag: str | None = None
    last_modified: str | None = None


@dataclass
class FetchResult:
    items: list[RawItem]
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False


class BlockedAddress(httpx.RequestError):
    """İstek genel ağda olmayan bir adrese gidiyordu (yerel ağ, localhost, bulut meta verisi)."""


async def _require_public(request: httpx.Request) -> None:
    from ..extract import is_public_http_url

    if not await is_public_http_url(str(request.url)):
        raise BlockedAddress("adres genel ağda değil", request=request)


def make_http_client(
    *, public_only: bool = False, transport: httpx.AsyncBaseTransport | None = None
) -> httpx.AsyncClient:
    """`public_only`: her istek, yönlendirmelerin her adımı dahil, gönderilmeden önce denetlenir.
    Kullanıcıların girdiği adresleri çeken süreçler (web ürünü) böyle bir istemci kullanır."""
    return httpx.AsyncClient(
        timeout=httpx.Timeout(20.0, connect=10.0),
        follow_redirects=True,
        max_redirects=5,
        headers={"User-Agent": USER_AGENT},
        event_hooks={"request": [_require_public]} if public_only else None,
        transport=transport,
    )


def parse_html(body: bytes):
    """HTML'i ayrıştırır. Karakter kümesini bildirmeyen sayfalar UTF-8 ise öyle okunur (lxml aksi halde
    Latin-1 varsayar ve Türkçe harfleri bozar)."""
    import lxml.etree
    import lxml.html

    try:
        body.decode("utf-8")
        parser = lxml.html.HTMLParser(encoding="utf-8")
    except UnicodeDecodeError:
        parser = lxml.html.HTMLParser()
    try:
        return lxml.html.fromstring(body, parser=parser)
    except (ValueError, lxml.etree.ParserError) as exc:
        raise FetchError(f"sayfa ayrıştırılamadı: {type(exc).__name__}") from exc


async def fetch_bytes(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> tuple[int, bytes, httpx.Headers]:
    """Gövdeyi boyut sınırıyla okur. 304 dışındaki 2xx olmayan yanıtlar FetchError olur."""
    headers = {}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    try:
        async with http.stream("GET", url, params=params, headers=headers) as response:
            if response.status_code == 304:
                return 304, b"", response.headers
            if response.status_code >= 400:
                raise FetchError(f"HTTP {response.status_code}")
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise FetchError(f"yanıt {max_bytes} bayt sınırını aştı")
                chunks.append(chunk)
            return response.status_code, b"".join(chunks), response.headers
    except httpx.HTTPError as exc:
        raise FetchError(f"{type(exc).__name__}: {exc}") from exc
