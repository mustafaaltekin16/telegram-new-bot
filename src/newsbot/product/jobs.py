"""API'nin worker'a bıraktığı işler. Yapay zekayı ve dış siteleri yalnızca worker çağırır:
API hızlı kalır, hız sınırı ve bütçe tek süreçte sayılır."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from ..clock import to_iso

STALE_RUNNING_MINUTES = 10  # worker iş ortasında kapanırsa iş yeniden kuyruğa girer
KEEP_DAYS = 7


class JobError(Exception):
    """İş tamamlanamadı; mesaj kullanıcıya olduğu gibi gösterilir (Türkçe, teknik ayrıntısız)."""


def enqueue(
    conn: sqlite3.Connection, kind: str, payload: dict, now: datetime, *,
    account_id: int | None = None, user_id: int | None = None,
) -> int:
    return conn.execute(
        "INSERT INTO jobs (kind, account_id, user_id, payload_json, status, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'queued', ?, ?)",
        (kind, account_id, user_id, json.dumps(payload, ensure_ascii=False), to_iso(now), to_iso(now)),
    ).lastrowid


def claim_next(conn: sqlite3.Connection, now: datetime) -> sqlite3.Row | None:
    conn.execute(
        "UPDATE jobs SET status = 'queued' WHERE status = 'running' AND updated_at < ?",
        (to_iso(now - timedelta(minutes=STALE_RUNNING_MINUTES)),),
    )
    return conn.execute(
        "UPDATE jobs SET status = 'running', updated_at = ? "
        "WHERE id = (SELECT id FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1) RETURNING *",
        (to_iso(now),),
    ).fetchone()


def finish(conn: sqlite3.Connection, job_id: int, result: dict, now: datetime) -> None:
    conn.execute(
        "UPDATE jobs SET status = 'done', result_json = ?, error = NULL, updated_at = ? WHERE id = ?",
        (json.dumps(result, ensure_ascii=False), to_iso(now), job_id),
    )


def fail(conn: sqlite3.Connection, job_id: int, message: str, now: datetime) -> None:
    conn.execute(
        "UPDATE jobs SET status = 'failed', error = ?, updated_at = ? WHERE id = ?", (message[:500], to_iso(now), job_id)
    )


def requeue(conn: sqlite3.Connection, job_id: int, now: datetime) -> None:
    conn.execute("UPDATE jobs SET status = 'queued', updated_at = ? WHERE id = ?", (to_iso(now), job_id))


def get(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def public_view(job: sqlite3.Row) -> dict:
    return {
        "id": job["id"],
        "kind": job["kind"],
        "status": job["status"],
        "result": json.loads(job["result_json"]) if job["result_json"] else None,
        "error": job["error"],
    }


def purge_old(conn: sqlite3.Connection, now: datetime) -> int:
    return conn.execute(
        "DELETE FROM jobs WHERE status IN ('done', 'failed') AND updated_at < ?",
        (to_iso(now - timedelta(days=KEEP_DAYS)),),
    ).rowcount
