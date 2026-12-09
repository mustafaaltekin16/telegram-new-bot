"""Herkese açık Telegram kanalı adaptörü.

Kanalın web önizlemesi (t.me/s/<kanal>) giriş gerektirmeden son gönderileri verir. Yalnızca
herkese açık kanallar okunabilir; özel kanallar ve gruplar bu yolla izlenemez.
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime

import httpx

from ..clock import UTC
from ..config import SourceConfig
from ..normalize import is_http_url, url_host
from .base import FetchError, FetchResult, RawItem, SourceState, fetch_bytes, parse_html

CHANNEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
MIN_TEXT_CHARS = 40  # yalnızca görsel ya da tek satırlık gönderiler haber sayılmaz
TITLE_CHARS = 140
SNIPPET_CHARS = 1000
BODY_CHARS = 6000
FULL_TEXT_MIN_CHARS = 400
_TELEGRAM_HOSTS = ("t.me", "telegram.me", "telegram.org")


def channel_name(value: str) -> str | None:
    """'@kanal', 't.me/kanal' ya da 't.me/s/kanal' yazımından kanal adını çıkarır."""
    text = value.strip()
    if text.startswith("@"):
        name = text[1:]
    else:
        match = re.match(r"^(?:https?://)?(?:t|telegram)\.me/(?:s/)?([A-Za-z0-9_]+)/?(?:\?.*)?$", text)
        name = match.group(1) if match else ""
    return name if CHANNEL_RE.match(name) else None


def preview_url(name: str) -> str:
    return f"https://t.me/s/{name}"


async def fetch(source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime) -> FetchResult:
    _status, body, _headers = await fetch_bytes(http, source.url)
    _title, items = await asyncio.to_thread(parse_channel, body)
    if not items and b"tgme_channel_info" not in body:
        raise FetchError("kanal önizlemesi alınamadı (kanal kapatılmış ya da özel olabilir)")
    return FetchResult(items=items)


def parse_channel(body: bytes) -> tuple[str, list[RawItem]]:
    """(kanal adı, gönderiler) döner. Metni olmayan gönderiler atlanır."""
    root = parse_html(body)
    titles = root.xpath("//meta[@property='og:title']/@content")
    items = []
    for post in root.xpath("//div[@data-post]"):
        blocks = post.xpath(".//div[contains(concat(' ', normalize-space(@class), ' '), ' js-message_text ')]")
        if not blocks:
            continue
        block = blocks[-1]
        for line_break in block.xpath(".//br"):
            line_break.tail = "\n" + (line_break.tail or "")
        lines = [" ".join(line.split()) for line in block.text_content().split("\n")]
        lines = [line for line in lines if line]
        text = " ".join(lines)
        if len(text) < MIN_TEXT_CHARS:
            continue
        post_id = post.get("data-post")
        # Gönderi bir habere link veriyorsa haberin adresi kullanılır: başka kaynaklardaki aynı haberle
        # birleşir ve makale metni oradan okunur.
        external = next(
            (href for href in block.xpath(".//a/@href") if is_http_url(href) and url_host(href) not in _TELEGRAM_HOSTS),
            None,
        )
        stamps = post.xpath(".//a[contains(@class, 'tgme_widget_message_date')]//time/@datetime")
        items.append(
            RawItem(
                external_id=post_id,
                url=external or f"https://t.me/{post_id}",
                title=_title(lines[0]),
                snippet=text[:SNIPPET_CHARS],
                body_text=text[:BODY_CHARS] if len(text) >= FULL_TEXT_MIN_CHARS else None,
                published_at=_parse_time(stamps[-1]) if stamps else None,
            )
        )
    return (titles[0].strip() if titles else ""), items


def _title(first_line: str) -> str:
    if len(first_line) <= TITLE_CHARS:
        return first_line
    sentence = re.match(r"(.{30,%d}?[.!?])\s" % TITLE_CHARS, first_line)
    return sentence.group(1) if sentence else first_line[: TITLE_CHARS - 1].rstrip() + "…"


def _parse_time(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except ValueError:
        return None
