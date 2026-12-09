"""Konteyner sağlık denetimi: yalnızca veritabanındaki son döngü zamanına bakar."""

import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta

from newsbot.health import is_healthy

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def make_db(path, last_tick):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    if last_tick:
        conn.execute("INSERT INTO kv VALUES ('last_tick_at', ?)", (last_tick.strftime("%Y-%m-%dT%H:%M:%SZ"),))
    conn.commit()
    conn.close()


def test_recent_tick_is_healthy_and_stale_or_missing_is_not(tmp_path):
    assert not is_healthy(tmp_path / "yok.db", NOW)
    make_db(tmp_path / "a.db", NOW - timedelta(minutes=2))
    make_db(tmp_path / "b.db", NOW - timedelta(minutes=6))
    make_db(tmp_path / "c.db", None)
    assert is_healthy(tmp_path / "a.db", NOW)
    assert not is_healthy(tmp_path / "b.db", NOW) and not is_healthy(tmp_path / "c.db", NOW)


def test_health_module_does_not_load_the_application(tmp_path):
    code = "import sys, newsbot.health; print(any(m.startswith(('aiogram', 'google', 'httpx', 'pydantic')) for m in sys.modules))"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True).stdout.strip()
    assert out == "False"
