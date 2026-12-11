"""Paket sınırları ve hesap başına günlük kullanım.

Ücretsiz katmanda yapay zeka hakkı kıttır; kullanıcı tetiklemeli işler (önizleme, keşif) hesap
başına sınırlanır. Ücretli paket ileride yalnızca bu tablodaki değerleri değiştirir.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

PLANS: dict[str, dict[str, int]] = {
    "free": {"agents": 5, "preview_per_day": 15, "discover_per_day": 30},
    "pro": {"agents": 50, "preview_per_day": 100, "discover_per_day": 200},
    "team": {"agents": 200, "preview_per_day": 300, "discover_per_day": 500},
}


def limit(plan: str, key: str) -> int:
    return PLANS.get(plan, PLANS["free"])[key]


def used_today(conn: sqlite3.Connection, account_id: int, metric: str, now: datetime) -> int:
    row = conn.execute(
        "SELECT count FROM account_usage WHERE account_id = ? AND day = ? AND metric = ?",
        (account_id, now.date().isoformat(), metric),
    ).fetchone()
    return row["count"] if row else 0


def take(conn: sqlite3.Connection, account_id: int, metric: str, now: datetime, cap: int) -> bool:
    """Hakkı varsa bir kullanım yazar ve True döner. Çağıran işlemi (tx) açmış olmalıdır."""
    if used_today(conn, account_id, metric, now) >= cap:
        return False
    conn.execute(
        "INSERT INTO account_usage (account_id, day, metric, count) VALUES (?, ?, ?, 1) "
        "ON CONFLICT(account_id, day, metric) DO UPDATE SET count = count + 1",
        (account_id, now.date().isoformat(), metric),
    )
    return True
