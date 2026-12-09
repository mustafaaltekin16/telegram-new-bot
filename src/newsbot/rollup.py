"""Gürültülü kaynaklar (ör. günlük sürüm feed'leri) için günde tek sentetik haber üretir."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime

from .clock import to_iso
from .config import AppConfig
from .db import kv_get, kv_set
from .normalize import normalize_title

ROLLUP_DATE_KEY = "rollup_date"
BODY_CHARS = 6000
SNIPPET_CHARS = 1000
TITLE_CHARS = 240


def rollup_due(conn: sqlite3.Connection, app: AppConfig, now: datetime) -> str | None:
    local = now.astimezone(app.scoring.tz)
    if local.hour < app.scoring.rollup_hour:
        return None
    day = local.date().isoformat()
    return None if kv_get(conn, ROLLUP_DATE_KEY) == day else day


def _title(name: str, style: str, titles: list[str]) -> str:
    """Toplu haberin başlığı. Sürüm feed'inde aralık; kayıt listesinde (açıklar vb.) ilk kayıt ve sayı."""
    if style == "list":
        if len(titles) == 1:
            return f"{name}: {titles[0]}"[:TITLE_CHARS]
        return f"{name}: {len(titles)} new entries, including {titles[0]}"[:TITLE_CHARS]
    if len(titles) == 1:
        return f"{name} release: {titles[0]}"
    return f"{name} releases: {titles[0]} – {titles[-1]}"


def build_rollups(conn: sqlite3.Connection, app: AppConfig, now: datetime, day: str) -> int:
    """Bekletilen haberleri kaynak başına tek habere toplar. Çağıran taraf işlemi (tx) açmış olmalıdır."""
    created = 0
    for source in app.enabled_sources:
        if source.mode != "rollup":
            continue
        held = conn.execute(
            "SELECT * FROM items WHERE source_id = ? AND status = 'held_rollup' ORDER BY published_at, id",
            (source.id,),
        ).fetchall()
        if not held:
            continue

        title = _title(source.name, source.rollup_style, [row["title"] for row in held])
        notes = "\n\n".join(f"{row['title']}: {row['body_text'] or row['snippet'] or ''}".strip() for row in held)

        cursor = conn.execute(
            "INSERT OR IGNORE INTO items (source_id, external_id, url, url_hash, title, title_norm, snippet, "
            "body_text, published_at, fetched_at, status, no_instant) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_triage', 1)",
            (
                source.id,
                f"rollup:{day}",
                source.rollup_url,
                # Sayfa URL'si her gün aynıdır; günlük haberler birbirinin URL kopyası sayılmasın.
                hashlib.sha256(f"rollup:{source.id}:{day}".encode()).hexdigest()[:32],
                title,
                normalize_title(title),
                notes[:SNIPPET_CHARS],
                notes[:BODY_CHARS],
                held[-1]["published_at"],
                to_iso(now),
            ),
        )
        if not cursor.rowcount:
            continue  # bugünün toplu haberi zaten var; bekleyenler yarına kalır
        conn.executemany("UPDATE items SET status = 'rolled_up' WHERE id = ?", [(row["id"],) for row in held])
        created += 1
    kv_set(conn, ROLLUP_DATE_KEY, day)
    return created
