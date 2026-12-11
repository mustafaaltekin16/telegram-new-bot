"""Telegram'dan yönetilen kaynaklar.

Yapılandırma dosyasındaki (sources.yaml) kaynaklar temel listedir. Yönetici Telegram'dan bir
kaynağı kapatıp açabilir ya da yeni bir RSS/Atom kaynağı ekleyebilir; bu ayarlar veritabanında
durur ve süreç yeniden başlasa da geçerlidir. Dosyadaki kaynak silinemez, yalnızca kapatılır.
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx
from pydantic import ValidationError

from .clock import to_iso
from .collect import page, telegram_channel
from .collect.base import FetchError, fetch_bytes
from .config import SourceConfig
from .extract import is_public_http_url
from .normalize import strip_html, url_host
from .observability import get_logger

log = get_logger(__name__)

MAX_MANAGED_SOURCES = 100
FEED_TYPES = ("application/rss+xml", "application/atom+xml", "application/feed+json", "application/xml", "text/xml")
PREVIEW_TITLES = 3
# Telegram'dan eklenen kaynak resmi sayılmaz: tek başına duyuru üretemez, puanı ve hacmi sınırlıdır.
DEFAULTS = {"tier": 2, "max_score": 7, "daily_cap": 5, "poll_minutes": 30}
MIN_PAGE_LINKS = 5  # feed'i olmayan sayfa, en az bu kadar haber linki varsa izlenebilir
GITHUB_REPO_RE = re.compile(r"^(?:https?://)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


class SourceError(Exception):
    """Kaynak eklenemedi ya da değiştirilemedi; mesaj yöneticiye gösterilir."""


@dataclass
class FeedInfo:
    """İzlenebilir bir kaynak: feed, Telegram kanalı ya da haber sayfası."""

    url: str
    title: str
    recent_titles: list[str]
    kind: str = "feed"  # feed | telegram_channel | page
    slug: str | None = None  # kaynak kimliği için; yoksa adresin alan adından üretilir


def effective_sources(base: list[SourceConfig], conn: sqlite3.Connection) -> list[SourceConfig]:
    """Dosyadaki kaynaklar + veritabanındaki açık/kapalı ayarları + Telegram'dan eklenen kaynaklar."""
    settings = {row["source_id"]: row for row in conn.execute("SELECT * FROM source_settings")}
    result: list[SourceConfig] = []
    for source in base:
        row = settings.pop(source.id, None)
        result.append(source.model_copy(update={"enabled": bool(row["enabled"])}) if row else source)
    for row in settings.values():
        if not row["config_json"]:
            continue  # dosyadan kaldırılmış bir kaynağın eski ayarı
        try:
            source = SourceConfig.model_validate_json(row["config_json"])
        except ValidationError:
            log.warning("managed source ignored", _event="source.invalid_definition", source_id=row["source_id"])
            continue
        result.append(source.model_copy(update={"enabled": bool(row["enabled"])}))
    return result


def refresh_sources(ctx) -> None:
    """Veritabanındaki kaynak ayarlarını çalışan yapılandırmaya uygular (`ctx`: pipeline.Context)."""
    if ctx.base_sources is None:
        ctx.base_sources = list(ctx.app.sources)
    ctx.app.sources = effective_sources(ctx.base_sources, ctx.conn)


def is_managed(conn: sqlite3.Connection, source_id: str) -> bool:
    row = conn.execute("SELECT config_json FROM source_settings WHERE source_id = ?", (source_id,)).fetchone()
    return bool(row and row["config_json"])


def set_enabled(conn: sqlite3.Connection, source_id: str, enabled: bool, actor: int | None, now: datetime) -> None:
    conn.execute(
        "INSERT INTO source_settings (source_id, enabled, updated_by, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET enabled = excluded.enabled, updated_by = excluded.updated_by, "
        "updated_at = excluded.updated_at",
        (source_id, int(enabled), actor, to_iso(now)),
    )


def add_source(
    conn: sqlite3.Connection,
    existing: list[SourceConfig],
    feed: FeedInfo,
    section_hint: str | None,
    actor: int | None,
    now: datetime,
) -> SourceConfig:
    managed = conn.execute("SELECT COUNT(*) FROM source_settings WHERE config_json IS NOT NULL").fetchone()[0]
    if managed >= MAX_MANAGED_SOURCES:
        raise SourceError(f"En fazla {MAX_MANAGED_SOURCES} kaynak eklenebilir; önce kullanılmayanları silin.")
    if any(source.url.rstrip("/") == feed.url.rstrip("/") for source in existing):
        raise SourceError("Bu feed zaten kaynak listesinde.")

    host = url_host(feed.url) or "kaynak"
    slug = re.sub(r"[^a-z0-9]+", "_", (feed.slug or host).lower()).strip("_")[:40] or "kaynak"
    taken = {source.id for source in existing}
    source_id = next(candidate for n in range(1, 1000) if (candidate := f"tg_{slug}" + ("" if n == 1 else f"_{n}")) not in taken)
    source = SourceConfig(
        id=source_id, name=feed.title[:60] or host, kind=feed.kind, url=feed.url, group=slug,
        section_hint=section_hint, **DEFAULTS,
    )
    conn.execute(
        "INSERT INTO source_settings (source_id, enabled, config_json, updated_by, updated_at) VALUES (?, 1, ?, ?, ?)",
        (source.id, source.model_dump_json(), actor, to_iso(now)),
    )
    return source


def remove_source(conn: sqlite3.Connection, source_id: str) -> None:
    """Yalnızca Telegram'dan eklenmiş kaynak silinir."""
    if not is_managed(conn, source_id):
        raise SourceError("Bu kaynak yapılandırma dosyasında tanımlı; silinemez, yalnızca kapatılabilir.")
    conn.execute("DELETE FROM source_settings WHERE source_id = ?", (source_id,))


class _FeedLinkFinder(HTMLParser):
    """Sayfanın <head> bölümündeki feed bağlantısını (link rel="alternate") bulur."""

    def __init__(self) -> None:
        super().__init__()
        self.href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "link" or self.href:
            return
        values = {key.lower(): (value or "") for key, value in attrs}
        if "alternate" in values.get("rel", "").lower() and values.get("type", "").lower() in FEED_TYPES:
            self.href = values.get("href") or None


async def discover_feed(http: httpx.AsyncClient, url: str) -> FeedInfo:
    """Adresin nasıl izlenebileceğini bulur. Sırayla: herkese açık Telegram kanalı, GitHub deposunun
    sürümleri, RSS/Atom feed'i, sayfanın gösterdiği feed, son olarak sayfadaki haber linkleri."""
    channel = telegram_channel.channel_name(url)
    if channel:
        return await _telegram_channel(http, channel)
    repo = GITHUB_REPO_RE.match(url.strip())
    if repo:
        return await _github_releases(http, repo.group(1), repo.group(2))
    if not urlsplit(url).scheme:
        url = "https://" + url
    feed = await _try_feed(http, url)
    if isinstance(feed, FeedInfo):
        return feed
    finder = _FeedLinkFinder()
    try:
        finder.feed(feed)
    except (ValueError, AssertionError):
        finder.href = None
    if finder.href:
        linked = await _try_feed(http, urljoin(url, finder.href))
        if isinstance(linked, FeedInfo):
            return linked
    try:
        title, links = await asyncio.to_thread(page.parse_links, feed.encode("utf-8"), url)
    except FetchError:
        links = []
    if len(links) >= MIN_PAGE_LINKS:
        return FeedInfo(
            url=url, title=title or url_host(url) or url, recent_titles=[text for _url, text in links[:PREVIEW_TITLES]],
            kind="page",
        )
    raise SourceError(
        "Bu adreste izlenebilecek bir şey bulamadım: RSS/Atom feed'i yok ve sayfada yeterince haber linki "
        "görünmüyor (sayfa içeriğini JavaScript ile yüklüyor olabilir). Sitenin feed adresini (çoğunlukla "
        "/feed, /rss ya da /atom.xml) ya da haber listesi sayfasını deneyin."
    )


async def _telegram_channel(http: httpx.AsyncClient, name: str) -> FeedInfo:
    url = telegram_channel.preview_url(name)
    try:
        _status, body, _headers = await fetch_bytes(http, url, max_bytes=3_000_000)
        title, items = await asyncio.to_thread(telegram_channel.parse_channel, body)
    except FetchError as exc:
        raise SourceError(f"Kanal okunamadı: {exc}") from exc
    if not items:
        raise SourceError(
            f"@{name} kanalını okuyamadım. Yalnızca herkese açık kanallar izlenebilir; özel kanallar, gruplar ve "
            "önizlemesi kapalı kanallar izlenemez."
        )
    return FeedInfo(
        url=url, title=title or f"@{name}", recent_titles=[item.title for item in items[-PREVIEW_TITLES:]][::-1],
        kind="telegram_channel", slug=f"t_{name}",
    )


async def _github_releases(http: httpx.AsyncClient, owner: str, repo: str) -> FeedInfo:
    missing = SourceError(f"{owner}/{repo} deposunda yayınlanmış sürüm bulamadım (ya da depo herkese açık değil).")
    try:
        feed = await _try_feed(http, f"https://github.com/{owner}/{repo}/releases.atom")
    except SourceError as exc:
        raise missing from exc
    if not isinstance(feed, FeedInfo):
        raise missing
    feed.title, feed.slug = f"{owner}/{repo} sürümleri", f"github_{owner}_{repo}"
    return feed


async def _try_feed(http: httpx.AsyncClient, url: str) -> FeedInfo | str:
    """Feed ise bilgisini, değilse sayfanın metnini (feed bağlantısı aramak için) döner."""
    if not await is_public_http_url(url):
        raise SourceError("Adres geçersiz ya da genel ağda değil.")
    try:
        _status, body, _headers = await fetch_bytes(http, url, max_bytes=3_000_000)
    except FetchError as exc:
        raise SourceError(f"Adres çekilemedi: {exc}") from exc
    parsed = await asyncio.to_thread(feedparser.parse, body)
    titles = [title for entry in parsed.entries if (title := strip_html(entry.get("title")))]
    if titles and parsed.get("version"):
        return FeedInfo(
            url=url, title=strip_html(parsed.feed.get("title")) or url_host(url) or url, recent_titles=titles[:PREVIEW_TITLES]
        )
    return body[:500_000].decode("utf-8", errors="replace")
