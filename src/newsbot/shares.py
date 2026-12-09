"""Üyelerin paylaştığı linkler: "Üyelerden" konusuna atılan her link okunur ve bot, mesajın altına
kısa bir Türkçe özet ve değerlendirme yazar. Yorumlanan paylaşımlar Günün Özeti'nde de listelenir.

Link gazetede zaten paylaşılmış bir habere aitse model çağrılmaz; bot o gönderiyi gösterir.
İçerik güvenilmez veridir: adres çekilmeden önce denetlenir, model çıktısı düz metin olarak
yerleştirilir ve yanıttaki tek link üyenin kendi linkidir.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime, timedelta

import httpx

from .clock import Clock, from_iso, local_day_start, to_iso
from .collect.base import FetchError, fetch_bytes
from .config import AppConfig
from .extract import fetch_article_text
from .llm.client import LLMClient, LLMError, LLMUnavailable
from .llm.prompts import SHARE_SYSTEM
from .llm.schemas import ShareComment
from .llm.writer import clean_text
from .normalize import is_http_url, strip_html, url_hash, url_host
from .observability import get_logger
from .stories import post_ref
from .telegram.format import channel_message_url, render_share_notice, render_share_reply
from .telegram.inbox import IncomingMessage
from .telegram.keyboard import action_button, dump
from .telegram.topics import SHARED, topics_for

log = get_logger(__name__)

POST_HOSTS = ("x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com")
OEMBED_URL = "https://publish.twitter.com/oembed"
MIN_CONTENT_CHARS = 60
CONTENT_CHARS = 6000
NOTE_CHARS = 500
MAX_ATTEMPTS = 2
TITLE_CHARS, SUMMARY_CHARS, COMMENT_CHARS, CAVEAT_CHARS = 110, 480, 420, 200
DONE = ("commented", "known")
TURKISH_LETTERS = set("çğıöşüÇĞİÖŞÜ")
ASCII_CHECK_CHARS = 150  # bu uzunlukta Türkçe metinde hiç Türkçe harf yoksa model harfleri düzleştirmiştir


def is_share(message: IncomingMessage, conn: sqlite3.Connection, chat_id: str) -> bool:
    """Mesaj, gazetenin "Üyelerden" konusuna bir üyenin attığı link mi?"""
    if message.chat_id != chat_id or message.is_bot or message.user_id is None or not message.urls:
        return False
    topic = topics_for(conn, chat_id).get(SHARED)
    return topic is not None and message.thread_id == topic["thread_id"]


def record_share(conn: sqlite3.Connection, message: IncomingMessage, now: datetime, origin: str = "group") -> bool:
    """Paylaşımı kuyruğa alır (mesaj başına ilk link). Aynı mesaj ikinci kez kaydedilmez.
    `origin`: "group" (Üyelerden konusu) ya da "private" (üye bota özelden gönderdi)."""
    url = next((url for url in message.urls if is_http_url(url)), None)
    if url is None:
        return False
    note = message.text
    for shared_url in message.urls:
        note = note.replace(shared_url, " ")
    cursor = conn.execute(
        "INSERT OR IGNORE INTO shared_links (chat_id, thread_id, message_id, user_id, user_name, url, note, created_at, "
        "origin) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            message.chat_id, message.thread_id, message.message_id, message.user_id, message.user_name[:60],
            url[:1000], " ".join(note.split())[:NOTE_CHARS], to_iso(now), origin,
        ),
    )
    return bool(cursor.rowcount)


async def process_shares(
    conn: sqlite3.Connection, llm: LLMClient | None, http: httpx.AsyncClient, app: AppConfig, clock: Clock
) -> dict:
    """Bekleyen paylaşımları yorumlar ve yanıtları kuyruğa alır. Döngü özeti döner."""
    cfg = app.scoring
    pending = conn.execute(
        "SELECT * FROM shared_links WHERE status = 'pending' ORDER BY id LIMIT ?", (cfg.share_max_per_run,)
    ).fetchall()
    result = {"shares_commented": 0, "shares_skipped": 0}
    for share in pending:
        started = time.monotonic()
        outcome = await _process_one(conn, llm, http, app, clock, share)
        if outcome == "waiting":
            break  # LLM kullanılamıyor; sıradakiler de bekler
        result["shares_commented" if outcome in DONE else "shares_skipped"] += 1
        # Paylaşım başına tek satır; üyenin adı, linki ve metni loglanmaz.
        emit = log.warning if outcome == "failed" else log.info
        emit(
            "shared link processed", _event="share.processed", share_id=share["id"], outcome=outcome,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    return result


async def _process_one(
    conn: sqlite3.Connection, llm: LLMClient | None, http: httpx.AsyncClient, app: AppConfig, clock: Clock,
    share: sqlite3.Row,
) -> str:
    cfg, now = app.scoring, clock.now()
    if now - from_iso(share["created_at"]) > timedelta(hours=cfg.share_max_wait_hours):
        return _finish(conn, share, "expired", now)  # çok geç kalmış yanıt kimseye yaramaz

    known = _known_post(conn, share)
    if known is not None:
        story_id, title, post_url = known
        conn.execute("UPDATE shared_links SET story_id = ?, title = ? WHERE id = ?", (story_id, title, share["id"]))
        text = render_share_notice("Bu haber gazetede paylaşıldı:", link_url=post_url, link_label=title)
        return _finish(conn, share, "known", now, text)

    limit = _limit_reason(conn, share, app, now)
    if limit:
        return _finish(conn, share, "limit", now, render_share_notice(limit))

    content, kind = await read_shared(http, share["url"])
    if len(content) < MIN_CONTENT_CHARS and len(share["note"] or "") >= MIN_CONTENT_CHARS * 3:
        content, kind = share["note"], "post"  # link okunamadı ama üye metni kendisi yazmış
    if len(content) < MIN_CONTENT_CHARS:
        return _finish(
            conn, share, "unreadable", now,
            render_share_notice("Bu linkin içeriğini okuyamadım (giriş gerektiriyor ya da sayfa metin içermiyor)."),
        )

    if llm is None or llm.unavailable_reason("share"):
        return "waiting"
    payload = {"url": share["url"], "kind": kind, "member_note": share["note"] or "", "content": content[:CONTENT_CHARS]}
    try:
        result = await llm.generate("share", SHARE_SYSTEM, json.dumps(payload, ensure_ascii=False), ShareComment)
    except LLMUnavailable:
        return "waiting"
    except LLMError:
        conn.execute("UPDATE shared_links SET attempts = attempts + 1 WHERE id = ?", (share["id"],))
        if share["attempts"] + 1 < MAX_ATTEMPTS:
            return "retry"
        return _finish(conn, share, "failed", now, render_share_notice("Bu linki şu an yorumlayamadım."))

    title = clean_text(result.tr_title, TITLE_CHARS).rstrip(".")
    summary = clean_text(result.tr_summary, SUMMARY_CHARS)
    if _flattened(result.tr_summary + result.tr_comment) and share["attempts"] + 1 < MAX_ATTEMPTS:
        # Küçük model bazen "geliştirme" yerine "gelistirme" yazar; bir kez yeniden denenir.
        conn.execute("UPDATE shared_links SET attempts = attempts + 1 WHERE id = ?", (share["id"],))
        return "retry"
    comment = clean_text(result.tr_comment, COMMENT_CHARS) if result.grounded else ""
    caveat = clean_text(result.caveat, CAVEAT_CHARS)
    if not title or not summary:
        return _finish(conn, share, "failed", now, render_share_notice("Bu linki şu an yorumlayamadım."))
    conn.execute(
        "UPDATE shared_links SET title = ?, tr_summary = ?, tr_comment = ?, caveat = ? WHERE id = ?",
        (title, summary, comment, caveat, share["id"]),
    )
    text = render_share_reply(title, summary, comment, caveat, url_host(share["url"]) or "kaynak")
    # Özelden gelen özet yalnızca üyeye gider; isterse tek dokunuşla grupta paylaşır.
    buttons = [[action_button("📣 Grupta paylaş", f"pub:{share['id']}")]] if share["origin"] == "private" else None
    return _finish(conn, share, "commented", now, text, buttons)


def _flattened(text: str) -> bool:
    return len(text) >= ASCII_CHECK_CHARS and not TURKISH_LETTERS.intersection(text)


def _finish(
    conn: sqlite3.Connection, share: sqlite3.Row, status: str, now: datetime, reply: str | None = None,
    buttons: list | None = None,
) -> str:
    """Paylaşımı sonuçlandırır ve varsa yanıtı üyenin mesajının altına, sessizce kuyruğa alır."""
    if reply:
        # Özel sohbete giden yanıt "admin" türündedir: üye botu engellemişse yalnızca o mesaj düşer,
        # grubun gönderimi duraklamaz.
        kind = "admin" if share["origin"] == "private" else "reply"
        conn.execute(
            "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, reply_to, text_html, buttons_json, "
            "silent, state, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 'pending', ?)",
            (
                f"share:{share['id']}", kind, share["chat_id"], share["thread_id"], share["message_id"], reply,
                dump(buttons), to_iso(now),
            ),
        )
    conn.execute("UPDATE shared_links SET status = ?, processed_at = ? WHERE id = ?", (status, to_iso(now), share["id"]))
    return status


def _known_post(conn: sqlite3.Connection, share: sqlite3.Row) -> tuple[int, str, str] | None:
    """Link gazetede paylaşılmış bir habere aitse (hikâye, başlık, gönderi linki)."""
    row = conn.execute(
        "SELECT s.id, s.tr_title, s.title_en FROM items i JOIN stories s ON s.id = i.story_id "
        "WHERE i.url_hash = ? AND s.status = 'posted' ORDER BY s.id DESC LIMIT 1",
        (url_hash(share["url"]),),
    ).fetchone()
    if row is None:
        return None
    post = post_ref(conn, row["id"])
    if post is None or post["state"] != "sent" or not post["tg_message_id"]:
        return None
    post_url = channel_message_url(post["chat_id"], post["tg_message_id"], post["thread_id"])
    return (row["id"], row["tr_title"] or row["title_en"], post_url) if post_url else None


def _limit_reason(conn: sqlite3.Connection, share: sqlite3.Row, app: AppConfig, now: datetime) -> str | None:
    cfg = app.scoring
    day_start = to_iso(local_day_start(now, cfg.tz))
    marks = ",".join("?" * len(DONE))
    by_user = conn.execute(
        f"SELECT COUNT(*) FROM shared_links WHERE user_id = ? AND status IN ({marks}) AND processed_at >= ?",
        (share["user_id"], *DONE, day_start),
    ).fetchone()[0]
    if by_user >= cfg.share_daily_cap_per_user:
        return f"Günde en fazla {cfg.share_daily_cap_per_user} linkinizi yorumlayabiliyorum; bu link yorumsuz kaldı."
    total = conn.execute(
        f"SELECT COUNT(*) FROM shared_links WHERE status IN ({marks}) AND processed_at >= ?", (*DONE, day_start)
    ).fetchone()[0]
    if total >= cfg.share_daily_cap:
        return "Bugünkü yorum sınırı doldu; bu link yorumsuz kaldı."
    return None


async def read_shared(http: httpx.AsyncClient, url: str) -> tuple[str, str]:
    """Linkin metnini ve türünü ('post' | 'article') döner; okunamazsa metin boştur."""
    host = (url_host(url) or "").lower()
    if host in POST_HOSTS:
        return await _read_post(http, url), "post"
    return (await fetch_article_text(http, url) or ""), "article"


async def _read_post(http: httpx.AsyncClient, url: str) -> str:
    """X / Twitter gönderisinin metni: sayfanın kendisi giriş ister, herkese açık gömme servisi metni verir."""
    try:
        _status, body, _headers = await fetch_bytes(
            http, OEMBED_URL, params={"url": url, "omit_script": "1", "dnt": "1"}, max_bytes=200_000
        )
        payload = json.loads(body)
    except (FetchError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    text = strip_html(payload.get("html"))
    author = strip_html(payload.get("author_name"))
    return f"{author}: {text}" if author and text else text
