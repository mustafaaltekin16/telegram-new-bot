"""Triage: bekleyen haberlerin toplu sınıflandırılması ve puanlanması."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..clock import Clock, from_iso, local_day_start, to_iso
from ..config import AppConfig
from ..db import tx
from ..routing import route_story
from ..stories import apply_triage, recent_stories
from .client import LLMClient, LLMInvalidOutput
from .prompts import build_triage_system
from .schemas import TriageItem, triage_schema

SNIPPET_CHARS = 400
MAX_TRIAGE_ATTEMPTS = 3
LATE_TRIAGE_HOURS = 24  # bu kadar geç sınıflanan haber artık anlık bildirim olmaz
MAX_REQUESTS_PER_BATCH = 8  # geçersiz çıktıda bölerek denemenin istek tavanı


@dataclass
class TriageStats:
    requested: int = 0
    triaged: int = 0
    failed: int = 0
    touched_stories: set[int] = field(default_factory=set)


def pending_items(conn: sqlite3.Connection, app: AppConfig, now: datetime) -> list[sqlite3.Row]:
    """Triage bekleyen haberler: önce 1. kademe kaynaklar, sonra geliş sırası.
    Kaynak başına günlük üst sınırı aşanlar kuyrukta kalır."""
    day_start = to_iso(local_day_start(now, app.scoring.tz))
    used_today = {
        row["source_id"]: row["n"]
        for row in conn.execute(
            "SELECT source_id, COUNT(*) AS n FROM items WHERE triaged_at >= ? GROUP BY source_id", (day_start,)
        )
    }
    rows = conn.execute("SELECT * FROM items WHERE status = 'pending_triage' ORDER BY fetched_at, id").fetchall()

    selected = []
    for row in rows:
        source = app.source(row["source_id"])
        cap = source.daily_cap if source else 15
        if used_today.get(row["source_id"], 0) >= cap:
            continue
        used_today[row["source_id"]] = used_today.get(row["source_id"], 0) + 1
        selected.append(row)
    selected.sort(key=lambda row: (_tier(app, row), row["fetched_at"], row["id"]))
    return selected


def should_fire(pending: list[sqlite3.Row], app: AppConfig, now: datetime, *, headroom: bool = False) -> bool:
    """Anlık akış payı varsa (`headroom`) bekleyen haber hemen sınıflandırılır. Pay yoksa istek
    sayısını düşük tutmak için haberler biriktirilir; resmi kaynak haberi daha kısa bekler."""
    if not pending:
        return False
    if headroom:
        return True
    cfg = app.scoring
    if len(pending) >= cfg.triage_min_pending:
        return True
    tier1_wait = timedelta(minutes=cfg.triage_tier1_wait_minutes)
    if any(_tier(app, row) == 1 and now - from_iso(row["fetched_at"]) >= tier1_wait for row in pending):
        return True
    oldest = min(from_iso(row["fetched_at"]) for row in pending)
    return now - oldest >= timedelta(minutes=cfg.triage_max_wait_minutes)


async def run_triage(
    conn: sqlite3.Connection, llm: LLMClient, app: AppConfig, clock: Clock, *, force: bool = False
) -> TriageStats:
    """LLMUnavailable çağırana yükselir; o ana kadar işlenen gruplar kaydedilmiş olur."""
    cfg = app.scoring
    stats = TriageStats()
    now = clock.now()

    conn.execute(
        "UPDATE items SET no_instant = 1 WHERE status = 'pending_triage' AND fetched_at < ?",
        (to_iso(now - timedelta(hours=LATE_TRIAGE_HOURS)),),
    )
    pending = pending_items(conn, app, now)
    if not (force and pending) and not should_fire(pending, app, now, headroom=llm.has_headroom(cfg.flow_burst)):
        return stats

    batches = [pending[i : i + cfg.triage_batch_size] for i in range(0, len(pending), cfg.triage_batch_size)]
    for batch in batches[: cfg.triage_max_batches_per_tick]:
        labeled = [(f"I{index}", row) for index, row in enumerate(batch, start=1)]
        batch_titles = [row["title_norm"] for row in batch]
        recent = {f"S{row['id']}": row for row in recent_stories(conn, clock.now(), cfg, batch_titles)}
        stats.requested += len(labeled)

        results = await _classify(llm, app, labeled, recent, [MAX_REQUESTS_PER_BATCH])

        now = clock.now()
        done = [(label, row) for label, row in labeled if label in results]
        missing = [row for label, row in labeled if label not in results]
        with tx(conn):
            touched = apply_triage(conn, done, results, recent, app, now)
            for story_id in touched:
                route_story(conn, story_id, app, now)
            for row in missing:
                conn.execute(
                    "UPDATE items SET triage_attempts = triage_attempts + 1, "
                    "status = CASE WHEN triage_attempts + 1 >= ? THEN 'error' ELSE status END WHERE id = ?",
                    (MAX_TRIAGE_ATTEMPTS, row["id"]),
                )
        stats.triaged += len(done)
        stats.failed += len(missing)
        stats.touched_stories |= touched
    return stats


async def _classify(
    llm: LLMClient,
    app: AppConfig,
    labeled: list[tuple[str, sqlite3.Row]],
    recent: dict[str, sqlite3.Row],
    requests_left: list[int],
) -> dict[str, TriageItem]:
    """Geçersiz çıktıda grubu ikiye bölerek dener. Toplam istek sayısı `requests_left` ile sınırlıdır:
    model sürekli geçersiz çıktı veriyorsa günlük bütçe tek grupta tükenmesin. Sonuç alınamayan
    haberler sonraki döngüde yeniden denenir (haber başına en fazla MAX_TRIAGE_ATTEMPTS)."""
    if requests_left[0] <= 0:
        return {}
    requests_left[0] -= 1
    try:
        return await _request(llm, app, labeled, recent)
    except LLMInvalidOutput:
        if len(labeled) == 1:
            return {}
        middle = len(labeled) // 2
        first = await _classify(llm, app, labeled[:middle], recent, requests_left)
        second = await _classify(llm, app, labeled[middle:], recent, requests_left)
        return {**first, **second}


async def _request(
    llm: LLMClient, app: AppConfig, labeled: list[tuple[str, sqlite3.Row]], recent: dict[str, sqlite3.Row]
) -> dict[str, TriageItem]:
    payload = {
        "RECENT_STORIES": [{"id": label, "title": row["title_en"]} for label, row in recent.items()],
        "ITEMS": [_item_payload(label, row, app) for label, row in labeled],
    }
    batch = await llm.generate(
        "triage", build_triage_system(app), json.dumps(payload, ensure_ascii=False), triage_schema(app.section_ids)
    )
    wanted = {label for label, _ in labeled}
    # Model fazladan ya da uydurma id dönerse yok sayılır; eksik kalanlar yeniden kuyruğa girer.
    return {item.id: item for item in batch.items if item.id in wanted}


def _item_payload(label: str, row: sqlite3.Row, app: AppConfig) -> dict:
    source = app.source(row["source_id"])
    payload = {
        "id": label,
        "source": source.name if source else row["source_id"],
        "title": row["title"],
        "snippet": (row["snippet"] or "")[:SNIPPET_CHARS],
    }
    if source and source.section_hint:
        payload["section_hint"] = source.section_hint
    metrics = json.loads(row["metrics"] or "{}")
    signals = {key: metrics[key] for key in ("points", "upvotes") if metrics.get(key)}
    if signals:
        payload["signals"] = signals
    return payload


def _tier(app: AppConfig, row: sqlite3.Row) -> int:
    source = app.source(row["source_id"])
    return source.tier if source else 2
