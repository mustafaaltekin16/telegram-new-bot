"""Toplanan haberlerin veritabanına alınması: tekillik, bootstrap, sel koruması, tekrar eşleme."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .clock import to_iso
from .collect import RawItem
from .config import AppConfig, SourceConfig
from .normalize import normalize_title, url_hash
from .prefilter import clamp_published, initial_status
from .stories import attach_untriaged, find_story_by_title


@dataclass
class IngestStats:
    new: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    touched_stories: set[int] = field(default_factory=set)
    flood: bool = False

    def count(self, status: str) -> None:
        self.new += 1
        self.by_status[status] = self.by_status.get(status, 0) + 1


def ingest_items(
    conn: sqlite3.Connection, source: SourceConfig, raw_items: list[RawItem], app: AppConfig, now: datetime
) -> IngestStats:
    """Çağıran taraf işlemi (tx) açmış olmalıdır."""
    cfg = app.scoring
    stats = IngestStats()
    fresh: list[tuple[RawItem, datetime]] = []
    seen_ids: set[str] = set()

    for raw in raw_items:
        if not raw.external_id or not raw.url or not raw.title or raw.external_id in seen_ids:
            continue
        seen_ids.add(raw.external_id)
        existing = conn.execute(
            "SELECT id, metrics, story_id FROM items WHERE source_id = ? AND external_id = ?",
            (source.id, raw.external_id),
        ).fetchone()
        if existing is None:
            fresh.append((raw, clamp_published(raw.published_at, now)))
            continue
        # Bilinen haber: puan / oy gibi ölçümler güncellenir, hikâyesi yeniden puanlanır.
        metrics_json = json.dumps(raw.metrics, sort_keys=True) if raw.metrics else None
        if metrics_json and metrics_json != existing["metrics"]:
            conn.execute("UPDATE items SET metrics = ? WHERE id = ?", (metrics_json, existing["id"]))
            if existing["story_id"]:
                stats.touched_stories.add(existing["story_id"])

    state = conn.execute("SELECT bootstrapped_at FROM source_state WHERE source_id = ?", (source.id,)).fetchone()
    bootstrapped = bool(state and state["bootstrapped_at"])

    process: list[tuple[RawItem, datetime]] = fresh
    no_instant = False
    if not bootstrapped:
        # İlk çekim: sadece son 24 saatin birkaç haberi işlenir, gerisi "görüldü" diye kaydedilir.
        # Tarihi olmayan haber ilk çekimde yeni sayılmaz: feed tarih vermiyorsa hepsi "şimdi" görünürdü.
        cutoff = now - timedelta(hours=cfg.bootstrap_max_age_hours)
        recent = sorted(
            (pair for pair in fresh if pair[0].published_at is not None and pair[1] >= cutoff),
            key=lambda pair: pair[1], reverse=True,
        )
        process = recent[: cfg.bootstrap_max_items]
        no_instant = True
    elif len(fresh) > cfg.flood_guard_items:
        # Feed id şemasını değiştirdiğinde eski haberlerin hepsi yeni görünür.
        process = []
        stats.flood = True

    kept = {id(raw) for raw, _ in process}
    for raw, published_at in fresh:
        if id(raw) not in kept:
            _insert(conn, source, raw, published_at, now, status="bootstrap", no_instant=False)
            stats.count("bootstrap")
            continue
        status = _ingest_one(conn, source, raw, published_at, app, now, no_instant, stats)
        stats.count(status)

    conn.execute(
        "INSERT INTO source_state (source_id, bootstrapped_at) VALUES (?, ?) "
        "ON CONFLICT(source_id) DO UPDATE SET bootstrapped_at = COALESCE(bootstrapped_at, excluded.bootstrapped_at)",
        (source.id, to_iso(now)),
    )
    return stats


def _ingest_one(
    conn: sqlite3.Connection,
    source: SourceConfig,
    raw: RawItem,
    published_at: datetime,
    app: AppConfig,
    now: datetime,
    no_instant: bool,
    stats: IngestStats,
) -> str:
    status = initial_status(
        source=source, url=raw.url, title=raw.title, published_at=published_at, now=now, cfg=app.scoring
    )
    if status != "pending_triage":
        _insert(conn, source, raw, published_at, now, status=status, no_instant=no_instant)
        return status

    # Aynı URL daha önce görüldüyse haber LLM'e gitmez; ilk haberin hikâyesini doğrular.
    original = conn.execute(
        "SELECT id, story_id FROM items WHERE url_hash = ? ORDER BY id LIMIT 1", (url_hash(raw.url),)
    ).fetchone()
    if original is not None:
        _insert(
            conn, source, raw, published_at, now,
            status="url_dup", no_instant=no_instant, dup_of=original["id"], story_id=original["story_id"],
        )
        if original["story_id"]:
            stats.touched_stories.add(original["story_id"])
        return "url_dup"

    item_id = _insert(conn, source, raw, published_at, now, status="pending_triage", no_instant=no_instant)
    story_id = find_story_by_title(conn, normalize_title(raw.title), now, app.scoring)
    if story_id is not None:
        attach_untriaged(conn, item_id, story_id, now)
        stats.touched_stories.add(story_id)
        return "attached"
    return "pending_triage"


def _insert(
    conn: sqlite3.Connection,
    source: SourceConfig,
    raw: RawItem,
    published_at: datetime,
    now: datetime,
    *,
    status: str,
    no_instant: bool,
    dup_of: int | None = None,
    story_id: int | None = None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO items (source_id, external_id, url, url_hash, discussion_url, title, title_norm, snippet, "
        "body_text, published_at, fetched_at, metrics, status, no_instant, dup_of, story_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source.id,
            raw.external_id,
            raw.url,
            url_hash(raw.url),
            raw.discussion_url,
            raw.title,
            normalize_title(raw.title),
            raw.snippet,
            raw.body_text,
            to_iso(published_at),
            to_iso(now),
            json.dumps(raw.metrics, sort_keys=True) if raw.metrics else None,
            status,
            int(no_instant),
            dup_of,
            story_id,
        ),
    )
    return cursor.lastrowid
