"""Feed'i olmayan haber sayfası adaptörü: sayfadaki haber linklerini izler.

Sayfa her çekimde okunur; daha önce görülmemiş bir haber linki yeni haber sayılır. Tarih bilgisi
olmadığı için ilk görülme zamanı kullanılır ve kaynağın ilk çekiminde sayfadaki her şey "görüldü"
kabul edilir. Sezgisel bir yöntemdir: gürültülü çıkarsa kaynak Telegram'dan kapatılır.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from urllib.parse import urljoin, urlsplit

import httpx

from ..config import SourceConfig
from ..normalize import canonical_url, url_host
from .base import FetchError, FetchResult, RawItem, SourceState, fetch_bytes, parse_html

MAX_PAGE_BYTES = 3_000_000
MAX_LINKS = 60
MIN_TITLE_CHARS = 25
MIN_TITLE_WORDS = 4
TITLE_CHARS = 200
# Haber olmayan bölümler: gezinme, etiket ve yazar sayfaları, hesap işlemleri.
_SKIP_PARTS = {
    "tag", "tags", "category", "categories", "author", "authors", "page", "login", "signin", "signup", "register",
    "account", "about", "contact", "privacy", "terms", "careers", "jobs", "search", "legal", "cookie", "cookies",
}


async def fetch(source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime) -> FetchResult:
    status, body, headers = await fetch_bytes(
        http, source.url, etag=state.etag, last_modified=state.last_modified, max_bytes=MAX_PAGE_BYTES
    )
    if status == 304:
        return FetchResult(items=[], etag=state.etag, last_modified=state.last_modified, not_modified=True)
    _title, links = await asyncio.to_thread(parse_links, body, source.url)
    if not links:
        raise FetchError("sayfada haber linki bulunamadı (sayfa yapısı değişmiş olabilir)")
    items = [RawItem(external_id=canonical_url(url), url=url, title=title) for url, title in links]
    return FetchResult(items=items, etag=headers.get("etag"), last_modified=headers.get("last-modified"))


def parse_links(body: bytes, page_url: str) -> tuple[str, list[tuple[str, str]]]:
    """(sayfa başlığı, [(adres, başlık)]) döner: sayfayla aynı sitede, başlığı haber başlığına benzeyen linkler."""
    root = parse_html(body)
    host = url_host(page_url)
    page_key = canonical_url(page_url)
    found: dict[str, tuple[str, str]] = {}
    for anchor in root.xpath("//a[@href]"):
        url = urljoin(page_url, anchor.get("href").strip())
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or url_host(url) != host:
            continue
        segments = [segment.lower() for segment in parts.path.split("/") if segment]
        if not segments or _SKIP_PARTS.intersection(segments):
            continue
        key = canonical_url(url)
        if key == page_key:
            continue
        # Kart biçimindeki linkte başlık, linkin içindeki başlık etiketidir; yoksa linkin metni.
        headings = anchor.xpath(".//h1|.//h2|.//h3|.//h4")
        title = " ".join((headings[0] if headings else anchor).text_content().split())
        if len(title) < MIN_TITLE_CHARS or len(title.split()) < MIN_TITLE_WORDS:
            continue
        known = found.get(key)
        if known is None or len(title) > len(known[1]):
            found[key] = (url.split("#", 1)[0], title[:TITLE_CHARS])
        if len(found) >= MAX_LINKS:
            break
    titles = root.xpath("//title/text()")
    return (" ".join(titles[0].split()) if titles else ""), list(found.values())
