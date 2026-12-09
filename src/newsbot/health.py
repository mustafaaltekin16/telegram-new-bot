"""Konteyner sağlık denetimi: son döngü yakın zamanda çalıştıysa 0, değilse 1 ile çıkar.

Uygulamanın geri kalanını (Telegram ve Gemini istemcileri, ayar doğrulaması) yüklemez; zayıf bir
makinede, bot çalışırken de denetim süresinin çok altında biter. Kullanım: `python -m newsbot.health`.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .clock import from_iso

LAST_TICK_KEY = "last_tick_at"
HEALTHY_TICK_AGE = timedelta(minutes=5)


def is_healthy(db_path: Path, now: datetime | None = None) -> bool:
    if not db_path.exists():
        return False
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (LAST_TICK_KEY,)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return False
    if row is None:
        return False
    return (now or datetime.now(UTC)) - from_iso(row[0]) <= HEALTHY_TICK_AGE


def main() -> int:
    return 0 if is_healthy(Path(os.environ.get("DATA_DIR", "data")) / "newsbot.db") else 1


if __name__ == "__main__":
    sys.exit(main())
