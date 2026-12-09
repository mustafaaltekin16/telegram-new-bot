"""Konu takibi: üye bir kelimeyi takip eder; o kelimenin geçtiği bir haber paylaşılınca bot
özelden haber verir.

Takipler yalnızca kişinin kendisine görünür. Bildirim, haberin gruptaki gönderisi gönderildikten
sonra çıkar (link gönderiye gider) ve üye başına günlük bir sınırı vardır.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from .clock import local_day_start, to_iso
from .normalize import fold_tr
from .observability import get_logger
from .stories import post_ref, story_url
from .telegram.format import render_follow_notice
from .telegram.keyboard import action_button, dump, url_button

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

MIN_CHARS, MAX_CHARS = 2, 40
WINDOW_HOURS = 24  # bundan eski gönderiler için bildirim çıkmaz
SHORT_TERM = 3  # bu uzunluğa kadar olan kelimeler tam eşleşmelidir ("go", "ai", "k8s")


def clean_term(text: str) -> str | None:
    """Üyenin yazdığı takip kelimesi; geçersizse None."""
    term = " ".join(text.replace("#", " ").split())[:MAX_CHARS].strip()
    if len(term) < MIN_CHARS or not any(char.isalnum() for char in term):
        return None
    return term


def add(conn: sqlite3.Connection, user_id: int, text: str, now: datetime, max_terms: int) -> tuple[str, str]:
    """(sonuç, kelime) döner; sonuç: added | exists | limit | invalid."""
    term = clean_term(text)
    if term is None:
        return "invalid", ""
    folded = fold_tr(term)
    if conn.execute("SELECT 1 FROM follows WHERE user_id = ? AND term_fold = ?", (user_id, folded)).fetchone():
        return "exists", term
    if conn.execute("SELECT COUNT(*) FROM follows WHERE user_id = ?", (user_id,)).fetchone()[0] >= max_terms:
        return "limit", term
    conn.execute(
        "INSERT INTO follows (user_id, term, term_fold, created_at) VALUES (?, ?, ?, ?)", (user_id, term, folded, to_iso(now))
    )
    return "added", term


def remove(conn: sqlite3.Connection, user_id: int, text: str) -> bool:
    return bool(conn.execute(
        "DELETE FROM follows WHERE user_id = ? AND term_fold = ?", (user_id, fold_tr(" ".join(text.replace("#", " ").split())))
    ).rowcount)


def remove_by_id(conn: sqlite3.Connection, user_id: int, follow_id: int) -> str | None:
    row = conn.execute("SELECT term FROM follows WHERE id = ? AND user_id = ?", (follow_id, user_id)).fetchone()
    if row is None:
        return None
    conn.execute("DELETE FROM follows WHERE id = ?", (follow_id,))
    return row["term"]


def forget_user(conn: sqlite3.Connection, user_id: int) -> int:
    return conn.execute("DELETE FROM follows WHERE user_id = ?", (user_id,)).rowcount


def list_for(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM follows WHERE user_id = ? ORDER BY id", (user_id,)).fetchall()


def popular(conn: sqlite3.Connection, limit: int = 8) -> list[sqlite3.Row]:
    """En çok takip edilen konular (kimin takip ettiği olmadan)."""
    return conn.execute(
        "SELECT MIN(term) AS term, COUNT(*) AS followers FROM follows GROUP BY term_fold "
        "ORDER BY followers DESC, term_fold LIMIT ?", (limit,),
    ).fetchall()


def matches(term_fold: str, haystack: str) -> bool:
    """Kelime, sadeleştirilmiş metinde kelime başından itibaren geçiyor mu ("kubernetes" ->
    "kubernetes'in"). Çok kısa kelimeler tam eşleşmelidir ("go", "google" içinde aranmaz)."""
    pattern = r"(?<![a-z0-9])" + re.escape(term_fold)
    if len(term_fold) <= SHORT_TERM:
        pattern += r"(?![a-z0-9])"
    return re.search(pattern, haystack) is not None


def haystack_for(story: sqlite3.Row, section_label: str = "") -> str:
    return fold_tr(" ".join([
        story["tr_title"] or "", story["title_en"] or "", story["tr_summary"] or "",
        " ".join(json.loads(story["tags"] or "[]")), section_label,
    ]))


def process_follows(ctx: Context) -> dict:
    """Yeni paylaşılan hikâyeleri takiplerle karşılaştırır; eşleşen üyelere özel bildirim kuyruğa alır."""
    conn, now = ctx.conn, ctx.clock.now()
    stories = conn.execute(
        "SELECT * FROM stories WHERE status = 'posted' AND follow_checked = 0 AND posted_at >= ? ORDER BY id",
        (to_iso(now - timedelta(hours=WINDOW_HOURS)),),
    ).fetchall()
    if not stories:
        return {}
    follows = conn.execute("SELECT * FROM follows ORDER BY id").fetchall()
    notices = 0
    for story in stories:
        post = post_ref(conn, story["id"])
        if post is not None and post["state"] in ("pending", "sending"):
            continue  # gönderinin linki oluşunca bildirilecek
        if follows:
            notices += _notify(ctx, story, follows, now)
        conn.execute("UPDATE stories SET follow_checked = 1 WHERE id = ?", (story["id"],))
    if notices:
        log.info("follow notices queued", _event="follow.notified", notices=notices)
    return {"follow_notices": notices}


def _notify(ctx: Context, story: sqlite3.Row, follows: list[sqlite3.Row], now: datetime) -> int:
    conn, cfg = ctx.conn, ctx.app.scoring
    section = ctx.app.section(story["section"])
    haystack = haystack_for(story, section.label if section else "")
    matched: dict[int, sqlite3.Row] = {}  # üye -> eşleşen ilk takip
    for follow in follows:
        if follow["user_id"] not in matched and matches(follow["term_fold"], haystack):
            matched[follow["user_id"]] = follow
    if not matched:
        return 0
    url = story_url(conn, story["id"], ctx.app)
    if url is None:
        return 0
    row = [url_button("📰 Habere git", url)]
    if story["longread_json"]:
        row.append(action_button("⚡ Uzun okuma", f"lr:{story['id']}"))
    text_for = lambda term: render_follow_notice(term, story["tr_title"] or story["title_en"], story["tr_summary"] or "")  # noqa: E731
    day_start = to_iso(local_day_start(now, cfg.tz))
    queued = 0
    for user_id, follow in matched.items():
        sent_today = conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE dedup_key LIKE 'follow:%' AND chat_id = ? AND created_at >= ?",
            (str(user_id), day_start),
        ).fetchone()[0]
        if sent_today >= cfg.follow_daily_cap:
            continue
        queued += conn.execute(
            "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, text_html, buttons_json, silent, state, created_at) "
            "VALUES (?, 'admin', ?, ?, ?, 0, 'pending', ?)",
            (
                f"follow:{story['id']}:{user_id}", str(user_id), text_for(follow["term"]),
                dump([row, [action_button(f"🔕 Takibi bırak: {follow['term']}", f"fn:{follow['id']}")]]), to_iso(now),
            ),
        ).rowcount
    return queued
