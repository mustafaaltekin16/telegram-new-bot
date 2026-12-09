"""Haftanın Özeti ve "haftanın haberi" anketi.

Haftada bir (varsayılan Cuma 17:00) Manşet'e son yedi günün öne çıkan haberleri gider: önce en çok
beğenilenler, sonra en yüksek puanlılar. Ardından Sohbet konusuna, aynı haberler arasından
"haftanın haberi"ni seçtiren bir anket düşer. Bir sonraki hafta anket kapatılır ve kazanan haber
özetin sonunda duyurulur. Günün Özeti gibi zamanlayıcıya değil veritabanı durumuna bakar.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .clock import to_iso
from .config import AppConfig
from .db import tx
from .digest import draw_cover, enqueue_parts
from .feedback import likes_for
from .observability import get_logger
from .stories import post_ref, story_url
from .telegram.format import MONTHS, WeeklyEntry, WeeklyView, render_weekly, weekly_intro
from .telegram.inbox import ActionError
from .telegram.topics import CHAT, FRONT, thread_for, topics_for

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

WINDOW_DAYS = 7
MAX_PER_SECTION = 3
POLL_OPTIONS = 6
POLL_QUESTION = "Haftanın haberi hangisiydi?"
OPTION_CHARS = 100  # Telegram'ın anket seçeneği sınırı


def week_key(now: datetime, app: AppConfig) -> str:
    year, week, _weekday = now.astimezone(app.scoring.tz).isocalendar()
    return f"{year}-W{week:02d}"


def weekly_due(conn: sqlite3.Connection, app: AppConfig, now: datetime) -> str | None:
    """Haftalık özetin vadesi geldiyse hafta anahtarını döner."""
    cfg = app.scoring
    local = now.astimezone(cfg.tz)
    if not cfg.weekly_digest or local.weekday() != cfg.weekly_weekday or local.hour < cfg.weekly_hour:
        return None
    week = week_key(now, app)
    if conn.execute("SELECT 1 FROM weekly WHERE week = ?", (week,)).fetchone():
        return None
    return week


def select_stories(conn: sqlite3.Connection, app: AppConfig, now: datetime) -> list[tuple[sqlite3.Row, int]]:
    """Son yedi günün öne çıkanları: (hikâye, beğeni). Önce beğeni, sonra puan; bölüm başına sınırlı."""
    rows = conn.execute(
        "SELECT * FROM stories WHERE status = 'posted' AND posted_at >= ?",
        (to_iso(now - timedelta(days=WINDOW_DAYS)),),
    ).fetchall()
    ranked = []
    for row in rows:
        post = post_ref(conn, row["id"])
        likes = likes_for(conn, post["chat_id"], post["tg_message_id"]) if post is not None else 0
        ranked.append((row, likes))
    ranked.sort(key=lambda pair: (-pair[1], -(pair[0]["final_score"] or 0), pair[0]["posted_at"], pair[0]["id"]))
    selected: list[tuple[sqlite3.Row, int]] = []
    per_section: dict[str, int] = {}
    for row, likes in ranked:
        section = row["section"] or ""
        if per_section.get(section, 0) >= MAX_PER_SECTION:
            continue
        per_section[section] = per_section.get(section, 0) + 1
        selected.append((row, likes))
        if len(selected) >= app.scoring.weekly_size:
            break
    return selected


def span_text(now: datetime, app: AppConfig) -> str:
    """"7–13 Aralık 2026" ya da ay değişiyorsa "28 Kasım – 4 Aralık 2026"."""
    end = now.astimezone(app.scoring.tz).date()
    start = end - timedelta(days=WINDOW_DAYS - 1)
    if start.month == end.month:
        return f"{start.day}–{end.day} {MONTHS[end.month - 1]} {end.year}"
    return f"{start.day} {MONTHS[start.month - 1]} – {end.day} {MONTHS[end.month - 1]} {end.year}"


async def previous_winner(ctx: Context) -> tuple[WeeklyEntry | None, int]:
    """Bir önceki haftanın anketini kapatır (henüz kapatılmadıysa) ve kazanan haberi döner."""
    conn = ctx.conn
    last = conn.execute("SELECT * FROM weekly WHERE status = 'sent' ORDER BY week DESC LIMIT 1").fetchone()
    if last is None:
        return None, 0
    votes = json.loads(last["poll_results"]) if last["poll_results"] else None
    if votes is None and ctx.receiver is not None:
        poll = conn.execute(
            "SELECT chat_id, tg_message_id FROM outbox WHERE dedup_key = ? AND state = 'sent'",
            (f"weekly_poll:{last['week']}",),
        ).fetchone()
        if poll is not None and poll["tg_message_id"]:
            try:
                votes = await ctx.receiver.stop_poll(poll["chat_id"], poll["tg_message_id"])
            except ActionError as exc:  # anket silinmiş ya da zaten kapatılmış olabilir
                log.warning("weekly poll not closed", _event="weekly.poll_close_failed", week=last["week"], error=str(exc)[:100])
                votes = []
            conn.execute("UPDATE weekly SET poll_results = ? WHERE week = ?", (json.dumps(votes), last["week"]))
    story_ids = json.loads(last["story_ids"] or "[]")[:POLL_OPTIONS]
    if not votes or max(votes) == 0 or len(votes) > len(story_ids):
        return None, 0
    best = max(range(len(votes)), key=lambda index: votes[index])
    story = conn.execute("SELECT * FROM stories WHERE id = ?", (story_ids[best],)).fetchone()
    url = story_url(conn, story["id"], ctx.app) if story else None
    if story is None or url is None:
        return None, 0
    return WeeklyEntry(title=story["tr_title"] or story["title_en"], url=url), votes[best]


async def run_weekly(ctx: Context, week: str) -> dict:
    """Haftanın Özeti'ni (ve anketini) kuyruğa alır, haftayı kapatır. Döngü özeti döner."""
    conn, app, now = ctx.conn, ctx.app, ctx.clock.now()
    cfg = app.scoring
    now_iso = to_iso(now)
    selected = select_stories(conn, app, now)
    entries: list[WeeklyEntry] = []
    story_ids: list[int] = []
    for story, likes in selected:
        url = story_url(conn, story["id"], app)
        if url is None:
            continue
        entries.append(WeeklyEntry(title=story["tr_title"] or story["title_en"], url=url, likes=likes))
        story_ids.append(story["id"])
    if not entries:
        conn.execute(
            "INSERT OR IGNORE INTO weekly (week, status, prepared_at) VALUES (?, 'skipped_empty', ?)", (week, now_iso)
        )
        return {"weekly": "empty"}

    winner, winner_votes = await previous_winner(ctx)
    since = to_iso(now - timedelta(days=WINDOW_DAYS))
    topics = topics_for(conn, ctx.chat_id)
    with_poll = cfg.weekly_poll and len(entries) >= 2
    poll_topic = (CHAT if CHAT in topics else FRONT) if topics else None
    view = WeeklyView(
        span=span_text(now, app),
        posts=conn.execute("SELECT COUNT(*) FROM stories WHERE status = 'posted' AND posted_at >= ?", (since,)).fetchone()[0],
        reactions=conn.execute("SELECT COUNT(*) FROM reactions WHERE updated_at >= ?", (since,)).fetchone()[0],
        shares=conn.execute(
            "SELECT COUNT(*) FROM shared_links WHERE status = 'commented' AND origin IN ('group', 'published') "
            "AND created_at >= ?", (since,),
        ).fetchone()[0],
        entries=entries, winner=winner, winner_votes=winner_votes,
        poll_topic=(topics[poll_topic]["name"] if poll_topic else "bu sohbette") if with_poll else "",
    )
    cover = None
    if cfg.digest_cover and not ctx.dry_run:
        cover = draw_cover(
            ctx.settings.data_dir / "media", f"weekly-{week}", label="Haftanın Özeti", date_text=view.span,
            headlines=[entry.title for entry in entries[:3]], stats=weekly_intro(view).rstrip("."), weekly=True,
        )
    text = render_weekly(view)
    with tx(conn):
        enqueue_parts(
            conn, f"weekly:{week}", ctx.chat_id, thread_for(conn, ctx.chat_id, FRONT), now_iso,
            messages=[text], cover=cover, caption=f"<b>Haftanın Özeti · {view.span}</b>",
        )
        if with_poll:
            poll = {"question": POLL_QUESTION, "options": [_option(entry.title) for entry in entries[:POLL_OPTIONS]]}
            conn.execute(
                "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, poll_json, silent, state, "
                "created_at) VALUES (?, 'digest', ?, ?, ?, ?, 1, 'pending', ?)",
                (
                    f"weekly_poll:{week}", ctx.chat_id, thread_for(conn, ctx.chat_id, poll_topic) if poll_topic else None,
                    POLL_QUESTION, json.dumps(poll, ensure_ascii=False), now_iso,
                ),
            )
        conn.execute(
            "INSERT OR IGNORE INTO weekly (week, status, story_ids, prepared_at) VALUES (?, 'sent', ?, ?)",
            (week, json.dumps(story_ids), now_iso),
        )
    log.info(
        "weekly digest queued", _event="weekly.queued", week=week, stories=len(entries), poll=with_poll,
        cover=cover is not None, previous_winner=winner is not None,
    )
    return {"weekly": "queued"}


def _option(title: str) -> str:
    return title if len(title) <= OPTION_CHARS else title[: OPTION_CHARS - 1].rstrip() + "…"
