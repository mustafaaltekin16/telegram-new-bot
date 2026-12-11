"""Yazım: en az bir kanala giren hikâyeye Türkçe başlık ve kısa özet.

Kaynağı zaten Türkçe olan haber için yapay zeka çağrılmaz: başlığı ve kaynağın kendi kısa özeti
kullanılır. Diğerleri gazetenin yazarıyla, genel okur talimatıyla yazılır. Önce çok aboneli ve
yeni hikâyeler yazılır; yazılana kadar haber kaynak dilindeki başlıkla görünür.
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from ..clock import from_iso, to_iso
from ..config import AppConfig
from ..db import tx
from ..llm.prompts import PRODUCT_WRITER_SYSTEM
from ..llm.writer import SUMMARY_CHARS, TITLE_CHARS, try_write
from ..normalize import strip_html, truncate
from ..stories import primary_item

WRITE_WINDOW_HOURS = 72
WRITE_WAIT_MINUTES = 15  # tek hikâye bile bu kadar bekleyince yazılır
MAX_BATCHES_PER_TICK = 2
MAX_ATTEMPTS = 2


def unwritten(conn: sqlite3.Connection, now) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT s.id, MIN(cs.decided_at) AS matched_at, COUNT(DISTINCT sub.user_id) AS subscribers "
        "FROM stories s "
        "JOIN channel_stories cs ON cs.story_id = s.id AND cs.matched = 1 "
        "LEFT JOIN subscriptions sub ON sub.channel_id = cs.channel_id "
        "WHERE s.tr_title IS NULL AND s.write_attempts < ? AND s.last_seen_at >= ? "
        "GROUP BY s.id ORDER BY subscribers DESC, matched_at DESC",
        (MAX_ATTEMPTS, to_iso(now - timedelta(hours=WRITE_WINDOW_HOURS))),
    ).fetchall()


def source_is_turkish(conn: sqlite3.Connection, story_id: int, app: AppConfig) -> sqlite3.Row | None:
    item = primary_item(conn, story_id, app)
    if item is None:
        return None
    source = app.source(item["source_id"])
    return item if source is not None and source.lang == "tr" else None


async def write_stage(ctx, *, force: bool = False) -> dict:
    conn, now = ctx.conn, ctx.clock.now()
    rows = unwritten(conn, now)
    if not rows:
        return {}

    local = 0
    foreign: list[sqlite3.Row] = []
    with tx(conn):
        for row in rows:
            item = source_is_turkish(conn, row["id"], ctx.app)
            if item is None:
                foreign.append(row)
                continue
            conn.execute(
                "UPDATE stories SET tr_title = ?, tr_summary = ?, tr_details = '[]', grounded = 1, written_at = ? "
                "WHERE id = ?",
                (
                    truncate(item["title"], TITLE_CHARS),
                    truncate(strip_html(item["snippet"] or ""), SUMMARY_CHARS) or None,
                    to_iso(now),
                    row["id"],
                ),
            )
            local += 1

    summary: dict = {"written_local": local}
    if not foreign:
        return summary
    batch_size = ctx.app.scoring.writer_batch_size
    oldest = min(from_iso(row["matched_at"]) for row in foreign)
    if not force and len(foreign) < batch_size and now - oldest < timedelta(minutes=WRITE_WAIT_MINUTES):
        summary["write_waiting"] = len(foreign)
        return summary

    story_ids = [row["id"] for row in foreign[: batch_size * MAX_BATCHES_PER_TICK]]
    stats = await try_write(conn, ctx.llm, ctx.http, ctx.app, ctx.clock, story_ids, system=PRODUCT_WRITER_SYSTEM)
    summary.update({"written_llm": stats.written, "write_error": stats.error})
    return summary
