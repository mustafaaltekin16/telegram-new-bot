"""Kullanıcılar, hesaplar ve oturumlar.

Her kullanıcının kişisel bir hesabı vardır; kanalların ve kotaların sahibi hesaptır. Ekip hesabı
ileride aynı tablolarla (birden çok üye) gelir. Oturum çerezinin kendisi saklanmaz, özeti saklanır.
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import datetime, timedelta

from ..clock import to_iso

SESSION_DAYS = 30


def upsert_user(
    conn: sqlite3.Connection,
    *,
    email: str,
    name: str,
    now: datetime,
    admin_emails: set[str],
    google_sub: str | None = None,
    avatar_url: str | None = None,
) -> sqlite3.Row:
    """Giriş yapan kullanıcıyı ekler ya da günceller; kişisel hesabını garanti eder.
    Yönetici rolü yalnızca ayardaki e-posta listesinden gelir. Çağıran işlemi (tx) açmış olmalıdır."""
    email = email.strip().lower()
    role = "admin" if email in admin_emails else "user"
    row = None
    if google_sub:
        row = conn.execute("SELECT * FROM users WHERE google_sub = ?", (google_sub,)).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if row is None:
        user_id = conn.execute(
            "INSERT INTO users (google_sub, email, name, avatar_url, role, created_at, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (google_sub, email, name[:80], avatar_url, role, to_iso(now), to_iso(now)),
        ).lastrowid
    else:
        user_id = row["id"]
        conn.execute(
            "UPDATE users SET google_sub = COALESCE(?, google_sub), email = ?, name = ?, "
            "avatar_url = COALESCE(?, avatar_url), role = ?, last_seen_at = ? WHERE id = ?",
            (google_sub, email, name[:80] or row["name"], avatar_url, role, to_iso(now), user_id),
        )
    ensure_personal_account(conn, user_id, name or email, now)
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def ensure_personal_account(conn: sqlite3.Connection, user_id: int, name: str, now: datetime) -> int:
    existing = personal_account(conn, user_id)
    if existing is not None:
        return existing
    account_id = conn.execute(
        "INSERT INTO accounts (kind, name, plan, created_at) VALUES ('personal', ?, 'free', ?)", (name[:80], to_iso(now))
    ).lastrowid
    conn.execute("INSERT INTO account_members (account_id, user_id, role) VALUES (?, ?, 'owner')", (account_id, user_id))
    return account_id


def personal_account(conn: sqlite3.Connection, user_id: int) -> int | None:
    row = conn.execute(
        "SELECT a.id FROM accounts a JOIN account_members m ON m.account_id = a.id "
        "WHERE m.user_id = ? AND a.kind = 'personal' ORDER BY a.id LIMIT 1",
        (user_id,),
    ).fetchone()
    return row["id"] if row else None


def account_ids(conn: sqlite3.Connection, user_id: int) -> set[int]:
    return {row[0] for row in conn.execute("SELECT account_id FROM account_members WHERE user_id = ?", (user_id,))}


def account_plan(conn: sqlite3.Connection, account_id: int) -> str:
    row = conn.execute("SELECT plan FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return row["plan"] if row else "free"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(conn: sqlite3.Connection, user_id: int, now: datetime) -> str:
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
        (_hash(token), user_id, to_iso(now), to_iso(now + timedelta(days=SESSION_DAYS))),
    )
    return token


def session_user(conn: sqlite3.Connection, token: str | None, now: datetime) -> sqlite3.Row | None:
    if not token:
        return None
    return conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ?",
        (_hash(token), to_iso(now)),
    ).fetchone()


def delete_session(conn: sqlite3.Connection, token: str) -> None:
    conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))


def purge_expired_sessions(conn: sqlite3.Connection, now: datetime) -> int:
    return conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (to_iso(now),)).rowcount
