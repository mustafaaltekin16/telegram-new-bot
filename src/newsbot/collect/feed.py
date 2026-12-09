"""RSS / Atom adaptörü."""

from __future__ import annotations

import asyncio
import calendar
from datetime import datetime

import feedparser
import httpx

from ..clock import UTC
from ..config import SourceConfig
from ..normalize import strip_html
from .base import FetchError, FetchResult, RawItem, SourceState, fetch_bytes

SNIPPET_CHARS = 1000
BODY_CHARS = 6000
FULL_TEXT_MIN_CHARS = 1500  # bundan uzun içerik "tam metin" sayılır ve yazar aşamasında kullanılır


async def fetch(source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime) -> FetchResult:
    status, body, headers = await fetch_bytes(
        http, source.url, etag=state.etag, last_modified=state.last_modified
    )
    if status == 304:
        return FetchResult(items=[], etag=state.etag, last_modified=state.last_modified, not_modified=True)

    parsed = await asyncio.to_thread(feedparser.parse, body)
    if parsed.bozo and not parsed.entries:
        raise FetchError(f"feed ayrıştırılamadı: {type(parsed.bozo_exception).__name__}")

    items = [item for entry in parsed.entries if (item := _to_item(entry, source)) is not None]
    return FetchResult(items=items, etag=headers.get("etag"), last_modified=headers.get("last-modified"))


def _to_item(entry: feedparser.FeedParserDict, source: SourceConfig) -> RawItem | None:
    link = (entry.get("link") or "").strip()
    title = strip_html(entry.get("title"))
    if not link or not title:
        return None

    content_html = ""
    contents = entry.get("content") or []
    if contents:
        content_html = contents[0].get("value") or ""
    content_text = strip_html(content_html)
    summary_text = strip_html(entry.get("summary"))

    body_text = None
    # Sürüm notları kısa olsa da tam metindir; rollup haberi bunlardan derlenir.
    if content_text and (source.mode == "rollup" or len(content_text) >= FULL_TEXT_MIN_CHARS):
        body_text = content_text[:BODY_CHARS]

    return RawItem(
        external_id=(entry.get("id") or link).strip(),
        url=link,
        title=title,
        snippet=(summary_text or content_text)[:SNIPPET_CHARS],
        body_text=body_text,
        published_at=_entry_date(entry),
    )


def _entry_date(entry: feedparser.FeedParserDict) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    try:
        return datetime.fromtimestamp(calendar.timegm(parsed), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None
