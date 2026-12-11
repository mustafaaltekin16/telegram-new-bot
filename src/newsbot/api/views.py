"""Hikâye kartları ve akış sorguları. Kart, haberin tam metnini değil başlık, kısa özet ve özgün
kaynağa linki taşır."""

from __future__ import annotations

import base64
import json
import sqlite3
from datetime import datetime, timedelta

from ..clock import to_iso
from ..config import AppConfig
from ..normalize import strip_html, truncate
from ..stories import primary_item

PAGE_SIZE = 20
MAX_PAGE_SIZE = 50
CARD_SNIPPET_CHARS = 280


def encode_cursor(decided_at: str, story_id: int) -> str:
    return base64.urlsafe_b64encode(f"{decided_at}|{story_id}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None) -> tuple[str, int] | None:
    if not cursor:
        return None
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        decided_at, story_id = raw.split("|", 1)
        return decided_at, int(story_id)
    except (ValueError, UnicodeDecodeError):
        return None


def story_card(conn: sqlite3.Connection, app: AppConfig, story: sqlite3.Row) -> dict:
    item = primary_item(conn, story["id"], app)
    source = app.source(item["source_id"]) if item else None
    translated = story["tr_title"] is not None and not (source is not None and source.lang == "tr")
    summary = story["tr_summary"]
    if not summary and item is not None:
        summary = truncate(strip_html(item["snippet"] or ""), CARD_SNIPPET_CHARS) or None
    groups = {
        (app.source(row["source_id"]).group if app.source(row["source_id"]) else row["source_id"])
        for row in conn.execute("SELECT source_id FROM items WHERE story_id = ?", (story["id"],))
    }
    return {
        "id": story["id"],
        "title": story["tr_title"] or story["title_en"],
        "original_title": story["title_en"],
        "summary": summary,
        "why": story["tr_why"],
        "details": json.loads(story["tr_details"] or "[]"),
        "translated": translated,
        "written": story["tr_title"] is not None,
        "source": {"name": source.name if source else (item["source_id"] if item else ""), "url": item["url"] if item else None},
        "source_count": len(groups),
        "published_at": story["first_seen_at"],
        "score": story["llm_score"],
    }


def _page(rows: list[sqlite3.Row], limit: int) -> tuple[list[sqlite3.Row], str | None]:
    if len(rows) <= limit:
        return rows, None
    last = rows[limit - 1]
    return rows[:limit], encode_cursor(last["decided_at"], last["id"])


def channel_feed(
    conn: sqlite3.Connection, app: AppConfig, channel_id: int, *, cursor: str | None, limit: int = PAGE_SIZE
) -> dict:
    limit = max(1, min(limit, MAX_PAGE_SIZE))
    after = decode_cursor(cursor)
    sql = (
        "SELECT s.*, x.decided_at, x.score AS match_score FROM channel_stories x JOIN stories s ON s.id = x.story_id "
        "WHERE x.channel_id = ? AND x.matched = 1 "
    )
    params: list = [channel_id]
    if after:
        sql += "AND (x.decided_at < ? OR (x.decided_at = ? AND s.id < ?)) "
        params += [after[0], after[0], after[1]]
    sql += "ORDER BY x.decided_at DESC, s.id DESC LIMIT ?"
    rows, next_cursor = _page(conn.execute(sql, (*params, limit + 1)).fetchall(), limit)
    return {"items": [story_card(conn, app, row) for row in rows], "next_cursor": next_cursor}


def user_feed(
    conn: sqlite3.Connection, app: AppConfig, user_id: int, *, cursor: str | None, limit: int = PAGE_SIZE,
    since: datetime | None = None,
) -> dict:
    """Kullanıcının abone olduğu kanallara giren hikâyeler; her hikâye bir kez, hangi kanallardan geldiğiyle."""
    limit = max(1, min(limit, MAX_PAGE_SIZE))
    after = decode_cursor(cursor)
    sql = (
        "SELECT s.*, MAX(x.decided_at) AS decided_at, GROUP_CONCAT(x.channel_id) AS channel_ids "
        "FROM channel_stories x JOIN subscriptions sub ON sub.channel_id = x.channel_id AND sub.user_id = ? "
        "JOIN stories s ON s.id = x.story_id WHERE x.matched = 1 "
    )
    params: list = [user_id]
    if since is not None:
        sql += "AND x.decided_at >= ? "
        params.append(to_iso(since))
    sql += "GROUP BY s.id "
    if after:
        sql += "HAVING (MAX(x.decided_at) < ? OR (MAX(x.decided_at) = ? AND s.id < ?)) "
        params += [after[0], after[0], after[1]]
    sql += "ORDER BY decided_at DESC, s.id DESC LIMIT ?"
    rows, next_cursor = _page(conn.execute(sql, (*params, limit + 1)).fetchall(), limit)
    titles = {row["id"]: (row["slug"], row["title"]) for row in conn.execute("SELECT id, slug, title FROM channels")}
    items = []
    for row in rows:
        card = story_card(conn, app, row)
        card["channels"] = [
            {"slug": titles[int(cid)][0], "title": titles[int(cid)][1]}
            for cid in dict.fromkeys(row["channel_ids"].split(","))
            if int(cid) in titles
        ]
        items.append(card)
    return {"items": items, "next_cursor": next_cursor}


def highlights(conn: sqlite3.Connection, app: AppConfig, now: datetime, limit: int = 12) -> list[dict]:
    """Herkese açık kanallarda son 24 saatin en önemli hikâyeleri."""
    rows = conn.execute(
        "SELECT s.*, MAX(x.score) AS top_score, MAX(x.decided_at) AS decided_at FROM channel_stories x "
        "JOIN channels c ON c.id = x.channel_id AND c.visibility = 'public' AND c.status = 'active' "
        "JOIN stories s ON s.id = x.story_id WHERE x.matched = 1 AND x.decided_at >= ? "
        "GROUP BY s.id ORDER BY top_score DESC, decided_at DESC LIMIT ?",
        (to_iso(now - timedelta(hours=24)), limit),
    ).fetchall()
    return [story_card(conn, app, row) for row in rows]


def story_visible(conn: sqlite3.Connection, story_id: int, account_ids: set[int]) -> bool:
    """Hikâye herkese açık bir kanala ya da kullanıcının hesabının bir kanalına girdiyse görünür."""
    for row in conn.execute(
        "SELECT c.visibility, c.account_id FROM channel_stories x JOIN channels c ON c.id = x.channel_id "
        "WHERE x.story_id = ? AND x.matched = 1",
        (story_id,),
    ):
        if row["visibility"] == "public" or row["account_id"] in account_ids:
            return True
    return False


def story_detail(conn: sqlite3.Connection, app: AppConfig, story_id: int, account_ids: set[int]) -> dict | None:
    story = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    if story is None or not story_visible(conn, story_id, account_ids):
        return None
    card = story_card(conn, app, story)
    seen: set[str] = set()
    sources = []
    for row in conn.execute(
        "SELECT source_id, url, title, published_at FROM items WHERE story_id = ? ORDER BY published_at", (story_id,)
    ):
        if row["url"] in seen:
            continue
        seen.add(row["url"])
        source = app.source(row["source_id"])
        sources.append({
            "name": source.name if source else row["source_id"], "url": row["url"], "title": row["title"],
            "published_at": row["published_at"], "trusted": bool(source and source.trusted),
        })
    card["sources"] = sources  # aynı haberi veren kaynaklar ("kim nasıl verdi" ekranının temeli)
    card["channels"] = [
        {"slug": row["slug"], "title": row["title"]}
        for row in conn.execute(
            "SELECT c.slug, c.title, c.visibility, c.account_id FROM channel_stories x "
            "JOIN channels c ON c.id = x.channel_id WHERE x.story_id = ? AND x.matched = 1 ORDER BY c.sort_order",
            (story_id,),
        )
        if row["visibility"] == "public" or row["account_id"] in account_ids
    ]
    return card


def channel_summary(conn: sqlite3.Connection, channel: sqlite3.Row, *, user_id: int | None, now: datetime) -> dict:
    subscribers = conn.execute("SELECT COUNT(*) FROM subscriptions WHERE channel_id = ?", (channel["id"],)).fetchone()[0]
    week = conn.execute(
        "SELECT COUNT(*) FROM channel_stories WHERE channel_id = ? AND matched = 1 AND decided_at >= ?",
        (channel["id"], to_iso(now - timedelta(days=7))),
    ).fetchone()[0]
    subscribed = bool(
        user_id
        and conn.execute(
            "SELECT 1 FROM subscriptions WHERE user_id = ? AND channel_id = ?", (user_id, channel["id"])
        ).fetchone()
    )
    return {
        "slug": channel["slug"],
        "title": channel["title"],
        "description": channel["description"],
        "category": channel["category"],
        "kind": "template" if channel["account_id"] is None else "agent",
        "visibility": channel["visibility"],
        "status": channel["status"],
        "subscribers": subscribers,
        "stories_week": week,
        "last_matched_at": channel["last_matched_at"],
        "subscribed": subscribed,
    }
