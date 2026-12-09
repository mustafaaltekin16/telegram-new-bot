"""Geri bildirim: üyelerin gönderilere verdiği tepkiler ve bunlardan çıkan rapor.

Telegram'da bir gönderiye 👍 ya da 👎 bırakmak yeterlidir; bot bunu kaydeder. Tepkiler kimin neyi
beğendiğini göstermek için değil, hangi bölümün ve hangi kaynağın işe yaradığını görmek için tutulur.
"""

from __future__ import annotations

import html
import sqlite3
from datetime import datetime, timedelta

from .clock import pacific_date, to_iso
from .config import AppConfig
from .telegram.format import channel_message_url
from .telegram.inbox import IncomingReaction

NEGATIVE = {"👎", "💩", "🤮", "🥱", "😴", "🤡", "😡", "🤬"}
REPORT_DAYS = 7

_POSTS = (
    "FROM outbox o JOIN outbox_stories os ON os.outbox_id = o.id JOIN stories s ON s.id = os.story_id "
    "LEFT JOIN items i ON i.id = s.primary_item_id "
    "LEFT JOIN reactions r ON r.chat_id = o.chat_id AND r.message_id = o.tg_message_id "
    "WHERE o.kind = 'post' AND o.created_at >= ? "
)
_LIKES = "COALESCE(SUM(r.value = 1), 0) AS likes, COALESCE(SUM(r.value = -1), 0) AS dislikes"


def record_reaction(conn: sqlite3.Connection, reaction: IncomingReaction, chat_id: str, now: datetime) -> bool:
    """Gazete grubundaki tepkiyi kaydeder; tepki geri alındıysa siler. Anonim tepkiler sayılmaz."""
    if reaction.chat_id != chat_id or reaction.user_id is None:
        return False
    key = (reaction.chat_id, reaction.message_id, reaction.user_id)
    if not reaction.emojis:
        conn.execute("DELETE FROM reactions WHERE chat_id = ? AND message_id = ? AND user_id = ?", key)
        return True
    value = -1 if NEGATIVE.intersection(reaction.emojis) else 1
    conn.execute(
        "INSERT INTO reactions (chat_id, message_id, user_id, value, updated_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_id, message_id, user_id) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (*key, value, to_iso(now)),
    )
    return True


def likes_for(conn: sqlite3.Connection, chat_id: str, message_id: int | None) -> int:
    if not message_id:
        return 0
    return conn.execute(
        "SELECT COUNT(*) FROM reactions WHERE chat_id = ? AND message_id = ? AND value = 1", (chat_id, message_id)
    ).fetchone()[0]


def source_stats(conn: sqlite3.Connection, since: datetime) -> dict[str, sqlite3.Row]:
    """Kaynağa göre: paylaşılan gönderi sayısı ve aldığı tepkiler."""
    rows = conn.execute(
        f"SELECT i.source_id AS source_id, COUNT(DISTINCT s.id) AS posts, {_LIKES} {_POSTS} GROUP BY i.source_id",
        (to_iso(since),),
    )
    return {row["source_id"]: row for row in rows if row["source_id"]}


def weekly_report(conn: sqlite3.Connection, app: AppConfig, now: datetime, daily_budget: int) -> str:
    since = now - timedelta(days=REPORT_DAYS)
    since_iso = to_iso(since)
    posts = conn.execute("SELECT COUNT(*) FROM stories WHERE posted_at >= ?", (since_iso,)).fetchone()[0]
    headlines = conn.execute("SELECT COUNT(*) FROM outbox WHERE kind = 'headline' AND created_at >= ?", (since_iso,)).fetchone()[0]
    shares = conn.execute(
        "SELECT COUNT(*) FROM shared_links WHERE status = 'commented' AND created_at >= ?", (since_iso,)
    ).fetchone()[0]
    reacted = conn.execute("SELECT COUNT(*), COUNT(DISTINCT user_id) FROM reactions WHERE updated_at >= ?", (since_iso,)).fetchone()
    usage = conn.execute(
        "SELECT COALESCE(SUM(requests), 0), COUNT(DISTINCT pacific_date) FROM llm_usage WHERE pacific_date >= ?",
        (pacific_date(since),),
    ).fetchone()
    lines = [
        f"<b>Son {REPORT_DAYS} günün raporu</b>",
        f"{posts} gönderi · {headlines} Manşet duyurusu · {shares} üye paylaşımı",
        f"{reacted[0]} tepki ({reacted[1]} kişiden) · LLM günde ortalama {usage[0] // max(usage[1], 1)} / {daily_budget} istek",
    ]

    by_section = conn.execute(
        f"SELECT s.section AS section, COUNT(DISTINCT s.id) AS posts, {_LIKES} {_POSTS} GROUP BY s.section", (since_iso,)
    ).fetchall()
    if by_section:
        counts = {row["section"]: row for row in by_section}
        lines += ["", "<b>Bölümler</b>"]
        for section in app.sections:
            row = counts.get(section.id)
            if row:
                lines.append(f"{html.escape(section.label)}: {row['posts']} gönderi · 👍 {row['likes']} · 👎 {row['dislikes']}")

    top = conn.execute(
        f"SELECT s.tr_title, s.title_en, o.chat_id, o.tg_message_id, o.thread_id, {_LIKES} {_POSTS} "
        "GROUP BY s.id HAVING likes > 0 ORDER BY likes DESC, s.id DESC LIMIT 5",
        (since_iso,),
    ).fetchall()
    if top:
        lines += ["", "<b>En çok beğenilenler</b>"]
        for row in top:
            title = html.escape((row["tr_title"] or row["title_en"])[:90])
            url = channel_message_url(row["chat_id"], row["tg_message_id"], row["thread_id"]) if row["tg_message_id"] else None
            lines.append(f"👍 {row['likes']} · " + (f'<a href="{html.escape(url, quote=True)}">{title}</a>' if url else title))

    stats = source_stats(conn, since)
    if stats:
        lines += ["", "<b>Kaynaklar</b> (gönderi · 👍 · 👎)"]
        ranked = sorted(stats.values(), key=lambda row: (-row["posts"], row["source_id"]))
        for row in ranked[:10]:
            source = app.source(row["source_id"])
            name = html.escape(source.name if source else row["source_id"])
            lines.append(f"{name}: {row['posts']} · {row['likes']} · {row['dislikes']}")
    silent = [source.name for source in app.enabled_sources if source.id not in stats]
    if silent and posts:
        shown = ", ".join(html.escape(name) for name in silent[:12])
        lines += ["", f"<b>Bu sürede hiç haberi paylaşılmayan {len(silent)} kaynak:</b> {shown}" + ("…" if len(silent) > 12 else "")]
    if not posts:
        lines += ["", "Bu sürede paylaşılan haber yok."]
    return "\n".join(lines)
