"""Okuma, abonelik ve ajan uçları."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..clock import to_iso
from ..config import AppConfig
from ..db import tx
from ..managed_sources import effective_sources
from ..product import jobs
from ..product.accounts import account_plan
from ..product.agents import MAX_CRITERIA_CHARS, create_agent
from ..product.channels import channel_by_slug, channel_sources, is_visible
from ..product.limits import limit, take, used_today
from . import views
from .deps import ApiError, Viewer, app_config, db, signed_in, state, viewer

router = APIRouter()


# --- herkese açık ------------------------------------------------------------


@router.get("/channels")
async def list_channels(request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(viewer)) -> dict:
    now = state(request).clock.now()
    rows = conn.execute(
        "SELECT * FROM channels WHERE account_id IS NULL AND visibility = 'public' AND status = 'active' "
        "ORDER BY sort_order, id"
    ).fetchall()
    return {"items": [views.channel_summary(conn, row, user_id=who.user_id, now=now) for row in rows]}


@router.get("/channels/{slug}")
async def get_channel(
    slug: str, request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(viewer),
    app: AppConfig = Depends(app_config),
) -> dict:
    channel = _visible_channel(conn, slug, who)
    summary = views.channel_summary(conn, channel, user_id=who.user_id, now=state(request).clock.now())
    summary["criteria"] = channel["criteria_text"]
    summary["sources"] = [
        {"id": source_id, "name": source.name if (source := app.source(source_id)) else source_id}
        for source_id in channel_sources(conn, channel["id"])
    ]
    summary["owned"] = channel["account_id"] is not None and channel["account_id"] in who.accounts
    return summary


@router.get("/channels/{slug}/stories")
async def channel_stories(
    slug: str, cursor: str | None = None, page_size: int = Query(20, alias="limit", ge=1, le=50),
    conn: sqlite3.Connection = Depends(db),
    who: Viewer = Depends(viewer), app: AppConfig = Depends(app_config),
) -> dict:
    channel = _visible_channel(conn, slug, who)
    return views.channel_feed(conn, app, channel["id"], cursor=cursor, limit=page_size)


@router.get("/highlights")
async def get_highlights(request: Request, conn: sqlite3.Connection = Depends(db), app: AppConfig = Depends(app_config)) -> dict:
    return {"items": views.highlights(conn, app, state(request).clock.now())}


@router.get("/stories/{story_id}")
async def get_story(
    story_id: int, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(viewer),
    app: AppConfig = Depends(app_config),
) -> dict:
    detail = views.story_detail(conn, app, story_id, who.accounts)
    if detail is None:
        raise HTTPException(404, "Bu haber bulunamadı.")
    return detail


def _visible_channel(conn: sqlite3.Connection, slug: str, who: Viewer) -> sqlite3.Row:
    channel = channel_by_slug(conn, slug)
    # Başkasının özel ajanı "yok" gibi görünür: varlığı da sızdırılmaz.
    if channel is None or not is_visible(channel, who.accounts):
        raise HTTPException(404, "Bu kanal bulunamadı.")
    return channel


# --- oturum açmış kullanıcı --------------------------------------------------


@router.get("/me/feed")
async def my_feed(
    request: Request, cursor: str | None = None, today: bool = False, conn: sqlite3.Connection = Depends(db),
    who: Viewer = Depends(signed_in), app: AppConfig = Depends(app_config),
) -> dict:
    since = state(request).clock.now() - timedelta(hours=24) if today else None
    return views.user_feed(conn, app, who.user_id, cursor=cursor, since=since)


@router.get("/me/subscriptions")
async def my_subscriptions(request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    now = state(request).clock.now()
    rows = conn.execute(
        "SELECT c.* FROM subscriptions s JOIN channels c ON c.id = s.channel_id WHERE s.user_id = ? "
        "ORDER BY c.account_id IS NOT NULL, c.sort_order, c.title",
        (who.user_id,),
    ).fetchall()
    return {"items": [views.channel_summary(conn, row, user_id=who.user_id, now=now) for row in rows if is_visible(row, who.accounts)]}


@router.get("/me/account")
async def my_account(request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    now = state(request).clock.now()
    plan = account_plan(conn, who.account_id)
    agents = conn.execute("SELECT COUNT(*) FROM channels WHERE account_id = ?", (who.account_id,)).fetchone()[0]
    return {
        "plan": plan,
        "limits": {
            "agents": {"used": agents, "max": limit(plan, "agents")},
            "preview_per_day": {"used": used_today(conn, who.account_id, "preview", now), "max": limit(plan, "preview_per_day")},
            "discover_per_day": {"used": used_today(conn, who.account_id, "discover", now), "max": limit(plan, "discover_per_day")},
        },
    }


@router.put("/channels/{slug}/subscription")
async def subscribe(slug: str, request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    channel = _visible_channel(conn, slug, who)
    with tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO subscriptions (user_id, channel_id, created_at) VALUES (?, ?, ?)",
            (who.user_id, channel["id"], to_iso(state(request).clock.now())),
        )
    return {"subscribed": True}


@router.delete("/channels/{slug}/subscription")
async def unsubscribe(slug: str, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    channel = _visible_channel(conn, slug, who)
    with tx(conn):
        conn.execute("DELETE FROM subscriptions WHERE user_id = ? AND channel_id = ?", (who.user_id, channel["id"]))
    return {"subscribed": False}


# --- ajanlar -----------------------------------------------------------------


class DiscoverRequest(BaseModel):
    url: str = Field(min_length=3, max_length=500)


class PreviewRequest(BaseModel):
    discover_job_id: int
    criteria: str = Field(min_length=1, max_length=MAX_CRITERIA_CHARS)


class CreateAgentRequest(BaseModel):
    preview_job_id: int
    title: str = Field(min_length=1, max_length=80)


class UpdateAgentRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    status: str | None = Field(default=None, pattern="^(active|paused)$")


def _quota(conn: sqlite3.Connection, who: Viewer, metric: str, key: str, now) -> None:
    cap = limit(account_plan(conn, who.account_id), key)
    if not take(conn, who.account_id, metric, now, cap):
        raise ApiError(429, "quota_exceeded", f"Bugünkü hakkınız doldu ({cap}). Yarın yeniden deneyebilirsiniz.")


@router.post("/agents/discover", status_code=202)
async def discover(body: DiscoverRequest, request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    now = state(request).clock.now()
    with tx(conn):
        _quota(conn, who, "discover", "discover_per_day", now)
        job_id = jobs.enqueue(conn, "discover", {"url": body.url}, now, account_id=who.account_id, user_id=who.user_id)
    return {"job_id": job_id}


@router.post("/agents/preview", status_code=202)
async def preview(body: PreviewRequest, request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    now = state(request).clock.now()
    discovery = _own_done_job(conn, body.discover_job_id, "discover", who)
    with tx(conn):
        _quota(conn, who, "preview", "preview_per_day", now)
        job_id = jobs.enqueue(
            conn, "preview", {"criteria": body.criteria, "discovery": discovery}, now,
            account_id=who.account_id, user_id=who.user_id,
        )
    return {"job_id": job_id}


@router.get("/jobs/{job_id}")
async def get_job(job_id: int, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    job = jobs.get(conn, job_id)
    if job is None or job["user_id"] != who.user_id:
        raise HTTPException(404, "Bulunamadı.")
    return jobs.public_view(job)


def _own_done_job(conn: sqlite3.Connection, job_id: int, kind: str, who: Viewer) -> dict:
    job = jobs.get(conn, job_id)
    if job is None or job["user_id"] != who.user_id or job["kind"] != kind:
        raise HTTPException(404, "Bulunamadı.")
    if job["status"] != "done":
        raise ApiError(409, "step_not_ready", "Önceki adım henüz tamamlanmadı.")
    return json.loads(job["result_json"])


@router.post("/agents", status_code=201)
async def create(body: CreateAgentRequest, request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    api = state(request)
    now = api.clock.now()
    preview_result = _own_done_job(conn, body.preview_job_id, "preview", who)
    with tx(conn):
        cap = limit(account_plan(conn, who.account_id), "agents")
        owned = conn.execute("SELECT COUNT(*) FROM channels WHERE account_id = ?", (who.account_id,)).fetchone()[0]
        if owned >= cap:
            raise ApiError(403, "agent_limit", f"En fazla {cap} ajan kurabilirsiniz. Kullanmadığınız bir ajanı silip yeniden deneyin.")
        channel = create_agent(
            conn, effective_sources(api.app.sources, conn), preview_result, title=body.title,
            account_id=who.account_id, user_id=who.user_id, now=now,
        )
    return views.channel_summary(conn, channel, user_id=who.user_id, now=now)


@router.get("/agents")
async def list_agents(request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    now = state(request).clock.now()
    rows = conn.execute(
        "SELECT * FROM channels WHERE account_id IN (%s) ORDER BY created_at DESC" % ",".join("?" * len(who.accounts)),
        list(who.accounts),
    ).fetchall() if who.accounts else []
    return {"items": [{**views.channel_summary(conn, row, user_id=who.user_id, now=now), "criteria": row["criteria_text"]} for row in rows]}


def _own_agent(conn: sqlite3.Connection, slug: str, who: Viewer) -> sqlite3.Row:
    channel = channel_by_slug(conn, slug)
    if channel is None or channel["account_id"] not in who.accounts:
        raise HTTPException(404, "Bu ajan bulunamadı.")
    return channel


@router.patch("/agents/{slug}")
async def update_agent(slug: str, body: UpdateAgentRequest, request: Request, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> dict:
    now = state(request).clock.now()
    channel = _own_agent(conn, slug, who)
    with tx(conn):
        if body.title is not None:
            conn.execute("UPDATE channels SET title = ?, updated_at = ? WHERE id = ?", (" ".join(body.title.split()), to_iso(now), channel["id"]))
        if body.status is not None:
            conn.execute("UPDATE channels SET status = ?, updated_at = ? WHERE id = ?", (body.status, to_iso(now), channel["id"]))
    return views.channel_summary(conn, channel_by_slug(conn, slug), user_id=who.user_id, now=now)


@router.delete("/agents/{slug}", status_code=204)
async def delete_agent(slug: str, conn: sqlite3.Connection = Depends(db), who: Viewer = Depends(signed_in)) -> None:
    channel = _own_agent(conn, slug, who)
    with tx(conn):
        conn.execute("DELETE FROM channels WHERE id = ?", (channel["id"],))
