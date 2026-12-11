"""Kümeleme: bekleyen her haber ya benzer başlıklı bir hikâyeye bağlanır ya da yeni hikâye açar.

Gazetede hikâyeyi triage (LLM) açar; üründe sınıflandırma kanal eşleştirmesinde yapıldığı için
hikâye burada, LLM'siz açılır. Aynı olayı farklı cümleyle veren haberler ayrı hikâye olabilir.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from ..config import AppConfig
from ..db import tx
from ..stories import attach_untriaged, create_story, find_story_by_title

MAX_ITEMS_PER_RUN = 500


def cluster_pending(conn: sqlite3.Connection, app: AppConfig, now: datetime) -> dict:
    rows = conn.execute(
        "SELECT * FROM items WHERE status = 'pending_triage' ORDER BY fetched_at, id LIMIT ?", (MAX_ITEMS_PER_RUN,)
    ).fetchall()
    if not rows:
        return {}
    created = attached = 0
    with tx(conn):
        for row in rows:
            story_id = find_story_by_title(conn, row["title_norm"], now, app.scoring)
            if story_id is not None:
                attach_untriaged(conn, row["id"], story_id, now)
                attached += 1
            else:
                create_story(conn, row, now)
                created += 1
    return {"stories_created": created, "items_attached": attached}
