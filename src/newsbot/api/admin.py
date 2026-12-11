"""Yönetim uçları: yalnızca admin rolündeki kullanıcılar."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from ..clock import pacific_date, to_iso
from ..db import kv_get, tx
from ..managed_sources import effective_sources, set_enabled
from ..pipeline import LAST_TICK_KEY
from .deps import ApiError, Viewer, admin, db, state

router = APIRouter(prefix="/admin")


@router.get("/overview")
async def overview(request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(admin)) -> dict:
    now = state(request).clock.now()
    usage = conn.execute(
        "SELECT provider, purpose, SUM(requests) AS requests, SUM(http_429) AS rate_limited, "
        "SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out FROM llm_usage WHERE pacific_date = ? "
        "GROUP BY provider, purpose ORDER BY provider, purpose",
        (pacific_date(now),),
    ).fetchall()
    counts = {
        name: conn.execute(sql).fetchone()[0]
        for name, sql in {
            "users": "SELECT COUNT(*) FROM users",
            "agents": "SELECT COUNT(*) FROM channels WHERE account_id IS NOT NULL",
            "templates": "SELECT COUNT(*) FROM channels WHERE account_id IS NULL",
            "subscriptions": "SELECT COUNT(*) FROM subscriptions",
            "stories": "SELECT COUNT(*) FROM stories",
            "matched": "SELECT COUNT(*) FROM channel_stories WHERE matched = 1",
            "queued_jobs": "SELECT COUNT(*) FROM jobs WHERE status IN ('queued', 'running')",
        }.items()
    }
    by = conn.execute(
        "SELECT matched_by, COUNT(*) AS n FROM channel_stories WHERE decided_at >= ? GROUP BY matched_by",
        (to_iso(now.replace(hour=0, minute=0, second=0, microsecond=0)),),
    ).fetchall()
    alerts = conn.execute(
        "SELECT id, key, message, created_at FROM alerts WHERE resolved_at IS NULL ORDER BY id DESC LIMIT 20"
    ).fetchall()
    return {
        "last_tick_at": kv_get(conn, LAST_TICK_KEY),
        "llm_usage": [dict(row) for row in usage],
        "decisions_today": {row["matched_by"]: row["n"] for row in by},
        "counts": counts,
        "alerts": [dict(row) for row in alerts],
    }


@router.get("/sources")
async def sources(request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(admin)) -> dict:
    api = state(request)
    settings = {row["source_id"]: row for row in conn.execute("SELECT * FROM source_settings")}
    health = {row["source_id"]: row for row in conn.execute("SELECT * FROM source_state")}
    linked = {
        row[0]: row[1]
        for row in conn.execute("SELECT source_id, COUNT(*) FROM channel_sources GROUP BY source_id")
    }
    items = []
    for source in effective_sources(api.app.sources, conn):
        row = health.get(source.id)
        setting = settings.get(source.id)
        items.append({
            "id": source.id,
            "name": source.name,
            "url": source.url,
            "kind": source.kind,
            "enabled": source.enabled,
            "origin": setting["origin"] if setting is not None else "admin",
            "channels": linked.get(source.id, 0),
            "last_ok_at": row["last_ok_at"] if row else None,
            "last_error": row["last_error"] if row else None,
            "failures": row["consecutive_failures"] if row else 0,
        })
    # Arızalı kaynaklar önce.
    items.sort(key=lambda s: (-s["failures"], s["name"].lower()))
    return {"items": items}


class SourcePatch(BaseModel):
    enabled: bool


@router.patch("/sources/{source_id}")
async def patch_source(
    source_id: str, body: SourcePatch, request: Request, conn: sqlite3.Connection = Depends(db),
    who: Viewer = Depends(admin),
) -> dict:
    if source_id not in {source.id for source in effective_sources(state(request).app.sources, conn)}:
        raise HTTPException(404, "Bu kaynak bulunamadı.")
    with tx(conn):
        set_enabled(conn, source_id, body.enabled, None, state(request).clock.now())
    return {"id": source_id, "enabled": body.enabled}


class ChannelPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|paused)$")
    visibility: str | None = Field(default=None, pattern="^(public|private)$")
    sort_order: int | None = Field(default=None, ge=0, le=10000)


@router.get("/channels")
async def channels(conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(admin)) -> dict:
    rows = conn.execute(
        "SELECT c.id, c.slug, c.title, c.account_id, c.visibility, c.status, c.sort_order, c.last_matched_at, "
        "(SELECT COUNT(*) FROM subscriptions s WHERE s.channel_id = c.id) AS subscribers, "
        "(SELECT COUNT(*) FROM channel_stories x WHERE x.channel_id = c.id AND x.matched = 1) AS matched "
        "FROM channels c ORDER BY c.account_id IS NOT NULL, c.sort_order, c.id"
    ).fetchall()
    return {"items": [{**dict(row), "template": row["account_id"] is None} for row in rows]}


@router.patch("/channels/{slug}")
async def patch_channel(
    slug: str, body: ChannelPatch, request: Request, conn: sqlite3.Connection = Depends(db),
    who: Viewer = Depends(admin),
) -> dict:
    row = conn.execute("SELECT id, account_id FROM channels WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        raise HTTPException(404, "Bu kanal bulunamadı.")
    changes = body.model_dump(exclude_none=True)
    if changes.get("visibility") == "public" and row["account_id"] is not None:
        # Kişisel ajanın kalıbı ve kaynakları sahibinin verisidir; yönetici herkese açamaz.
        raise ApiError(400, "agent_not_public", "Kişisel ajanlar herkese açılamaz.")
    if changes:
        sets = ", ".join(f"{column} = ?" for column in changes)  # sütun adları modelden gelir
        with tx(conn):
            conn.execute(
                f"UPDATE channels SET {sets}, updated_at = ? WHERE id = ?",
                [*changes.values(), to_iso(state(request).clock.now()), row["id"]],
            )
    return {"slug": slug, **changes}


@router.get("/users")
async def users(conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(admin)) -> dict:
    rows = conn.execute(
        "SELECT u.id, u.email, u.name, u.role, u.created_at, u.last_seen_at, "
        "(SELECT COUNT(*) FROM subscriptions s WHERE s.user_id = u.id) AS subscriptions, "
        "(SELECT COUNT(*) FROM channels c JOIN account_members m ON m.account_id = c.account_id "
        " WHERE m.user_id = u.id) AS agents "
        "FROM users u ORDER BY u.id DESC LIMIT 500"
    ).fetchall()
    return {"items": [dict(row) for row in rows]}
