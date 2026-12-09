"""Konulu gruptaki konuların (topic) kimlikleri.

Telegram var olan konuları listeleyen bir yöntem sunmaz; bot oluşturduğu konuların kimliğini
burada saklar. Kayıtlar sohbete göre tutulur: test grubundan asıl gruba geçildiğinde eski
kimlikler yeni sohbette kullanılmaz. Hiç kayıt yoksa bot düz akışa (konusuz) gönderir; bu,
konusu olmayan bir kanalla çalışmayı da sağlar.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from ..clock import to_iso

FRONT = "front"  # Manşet: günün özeti ve önemli duyurular
SHARED = "shared"  # üyelerin link paylaştığı, botun yorumladığı konu
CHAT = "chat"  # üyelerin serbestçe yazabildiği konu


def topics_for(conn: sqlite3.Connection, chat_id: str) -> dict[str, sqlite3.Row]:
    return {row["key"]: row for row in conn.execute("SELECT * FROM topics WHERE chat_id = ?", (chat_id,))}


def thread_for(conn: sqlite3.Connection, chat_id: str, key: str) -> int | None:
    """Anahtarın konu kimliği. Konu tanımlı değilse Manşet'e, Manşet yoksa Sohbet'e, hiç konu yoksa
    düz akışa (None) düşer; böylece mesaj asla gizlenmiş "Genel" konusuna gitmez."""
    topics = topics_for(conn, chat_id)
    row = topics.get(key) or topics.get(FRONT) or topics.get(CHAT)
    return row["thread_id"] if row else None


def topic_missing(conn: sqlite3.Connection, chat_id: str, key: str) -> bool:
    """Sohbette konular kurulmuş ama bu anahtarın konusu yok (ör. yeni eklenen bölüm)."""
    topics = topics_for(conn, chat_id)
    return bool(topics) and key not in topics


def save_topic(
    conn: sqlite3.Connection, chat_id: str, key: str, thread_id: int, name: str, now: datetime, *, closed: bool = False
) -> None:
    conn.execute(
        "INSERT INTO topics (chat_id, key, thread_id, name, closed, created_at) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(chat_id, key) DO UPDATE SET thread_id = excluded.thread_id, name = excluded.name, "
        "closed = excluded.closed",
        (chat_id, key, thread_id, name, int(closed), to_iso(now)),
    )


def set_closed(conn: sqlite3.Connection, chat_id: str, key: str, closed: bool) -> None:
    conn.execute("UPDATE topics SET closed = ? WHERE chat_id = ? AND key = ?", (int(closed), chat_id, key))
