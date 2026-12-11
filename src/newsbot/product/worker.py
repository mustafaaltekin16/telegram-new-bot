"""Ürün worker'ı: topla -> rollup -> kümele -> eşleştir -> yaz -> bakım. Arada kullanıcı işlerini
(site keşfi, ajan önizlemesi) birkaç saniyede bir yoklar; kullanıcı bir dakika beklemez."""

from __future__ import annotations

import asyncio
import json
import time

from ..clock import to_iso
from ..db import kv_set, tx
from ..managed_sources import refresh_sources
from ..observability import get_logger
from ..pipeline import (
    LAST_TICK_KEY,
    Context,
    collect_sources,
    due_sources,
    housekeeping_stage,
    rollup_stage,
    run_stages,
)
from . import jobs
from .accounts import purge_expired_sessions
from .agents import HANDLERS, RETRY
from .cluster import cluster_pending
from .matching import match_stage
from .writing import write_stage

log = get_logger(__name__)

TICK_SECONDS = 60
JOB_POLL_SECONDS = 2.0
MAX_JOBS_PER_POLL = 3


def linked_source_ids(ctx: Context) -> set[str]:
    return {
        row[0]
        for row in ctx.conn.execute(
            "SELECT DISTINCT cs.source_id FROM channel_sources cs JOIN channels c ON c.id = cs.channel_id "
            "WHERE c.status = 'active'"
        )
    }


async def collect_stage(ctx: Context) -> dict:
    """Yalnızca en az bir etkin kanala bağlı kaynaklar çekilir; kimsenin izlemediği kaynak boşuna çekilmez."""
    linked = linked_source_ids(ctx)
    sources = [source for source in due_sources(ctx) if source.id in linked]
    if not sources:
        return {}
    reports = await collect_sources(ctx, sources)
    return {
        "sources_polled": len(reports),
        "sources_failed": sum(report.outcome == "failed" for report in reports),
        "items_new": sum(report.new for report in reports),
    }


async def cluster_stage(ctx: Context) -> dict:
    return cluster_pending(ctx.conn, ctx.app, ctx.clock.now())


async def product_housekeeping(ctx: Context) -> dict:
    now = ctx.clock.now()
    with tx(ctx.conn):
        sessions = purge_expired_sessions(ctx.conn, now)
        old_jobs = jobs.purge_old(ctx.conn, now)
    result = await housekeeping_stage(ctx)
    return {**result, "sessions_purged": sessions, "jobs_purged": old_jobs}


async def tick(ctx: Context, *, force: bool = False) -> dict:
    refresh_sources(ctx)  # API'den eklenen kaynaklar
    summary = await run_stages(
        ctx,
        [
            ("collect", lambda: collect_stage(ctx)),
            ("rollup", lambda: rollup_stage(ctx)),
            ("cluster", lambda: cluster_stage(ctx)),
            ("match", lambda: match_stage(ctx, force=force)),
            ("write", lambda: write_stage(ctx, force=force)),
            ("housekeeping", lambda: product_housekeeping(ctx)),
        ],
    )
    kv_set(ctx.conn, LAST_TICK_KEY, to_iso(ctx.clock.now()))
    return summary


async def process_jobs(ctx: Context, limit: int = MAX_JOBS_PER_POLL) -> int:
    done = 0
    for _ in range(limit):
        job = jobs.claim_next(ctx.conn, ctx.clock.now())
        if job is None:
            break
        await run_job(ctx, job)
        done += 1
    return done


async def run_job(ctx: Context, job) -> None:
    handler = HANDLERS.get(job["kind"])
    started = time.monotonic()
    outcome = "done"
    try:
        if handler is None:
            raise jobs.JobError("Bilinmeyen iş.")
        result = await handler(ctx, json.loads(job["payload_json"]))
        jobs.finish(ctx.conn, job["id"], result, ctx.clock.now())
    except RETRY:
        outcome = "llm_unavailable"
        jobs.fail(ctx.conn, job["id"], "Yapay zeka şu anda yoğun. Birkaç dakika sonra yeniden deneyin.", ctx.clock.now())
    except jobs.JobError as exc:
        outcome = "rejected"
        jobs.fail(ctx.conn, job["id"], str(exc), ctx.clock.now())
    except Exception:
        outcome = "crashed"
        log.error("job crashed", _event="job.crashed", job_id=job["id"], kind=job["kind"], exc_info=True)
        jobs.fail(ctx.conn, job["id"], "Beklenmeyen bir sorun oldu. Biraz sonra yeniden deneyin.", ctx.clock.now())
    log.info(
        "job completed", _event="job.completed", job_id=job["id"], kind=job["kind"], outcome=outcome,
        duration_ms=int((time.monotonic() - started) * 1000),
    )


async def run_forever(ctx: Context) -> None:
    next_tick = 0.0
    while True:
        if time.monotonic() >= next_tick:
            try:
                await tick(ctx)
            except Exception:
                log.error("worker tick crashed", _event="worker.tick_crashed", exc_info=True)
            next_tick = time.monotonic() + TICK_SECONDS
        try:
            await process_jobs(ctx)
        except Exception:
            log.error("job polling crashed", _event="worker.jobs_crashed", exc_info=True)
        await asyncio.sleep(JOB_POLL_SECONDS)
