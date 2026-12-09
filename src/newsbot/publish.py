"""Yayın: seçilen hikâyelerin bölüm gönderisi olarak kuyruğa alınması ve önemli haberlerin
Manşet duyurusu.

İki aşama da veritabanı durumundan karar verir ve yeniden girilebilir:
- Gönderi: `post_pending` hikâye, Türkçe metni yazılınca (ya da beklemekten vazgeçilince) kendi
  bölümünün konusuna sessiz bir mesaj olarak kuyruğa girer (`post:<id>`).
- Duyuru: Manşet için işaretlenmiş (`headline_at`) hikâyenin gönderisi gönderilip mesaj kimliği
  oluşunca, o gönderiye link veren kısa bir duyuru kuyruğa girer (`headline:<id>`). Kuyruk
  satırları birbirine bağlanmaz; sıra durumdan çıkar.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import httpx

from .clock import Clock, from_iso, to_iso
from .config import AppConfig
from .db import kv_get, kv_set, tx
from .llm.client import LLMClient
from .llm.longread import LongreadOptions, try_longread
from .extract import fetch_cover_image
from .llm.writer import try_write
from .observability import alert_admin, get_logger
from .routing import in_quiet_hours
from .stories import discussion_link, post_ref, primary_item
from .telegram.format import StoryView, channel_message_url, post_buttons, render_headline, render_post
from .telegram.keyboard import dump, url_button
from .telegram.topics import FRONT, thread_for, topic_missing, topics_for

log = get_logger(__name__)

LAST_HEADLINE_KEY = "last_instant_at"  # anahtar adı eski düzenle aynı kalır
BOT_USERNAME_KEY = "bot_username"  # süreç başlarken yazılır; bota özelden açılan linkler için
LONGREAD_START = "lr_"  # "/start lr_<hikâye>" uzun okumayı özelden açar
FOLLOW_START = "t_"  # "/start t_<etiket>" etiketi takibe alır
HELLO_START = "merhaba"  # "/start merhaba" asistanın karşılamasını açar
LINK_START = "link"  # "/start link" asistanı link bekler halde açar


def bot_start_link(conn: sqlite3.Connection, parameter: str) -> str | None:
    """Botu özelden, verilen başlangıç parametresiyle açan link; botun adı bilinmiyorsa None."""
    username = kv_get(conn, BOT_USERNAME_KEY)
    return f"https://t.me/{username}?start={parameter}" if username else None


def assistant_link(conn: sqlite3.Connection, parameter: str = HELLO_START) -> str | None:
    """Kişisel asistanı (bota özel sohbet) açan link."""
    return bot_start_link(conn, parameter)


def longread_link(conn: sqlite3.Connection, story: sqlite3.Row) -> str | None:
    """Uzun okumanın adresi: Telegram içindeyse bota özelden açan link, yoksa Telegraph sayfası."""
    if story["longread_json"]:
        return bot_start_link(conn, f"{LONGREAD_START}{story['id']}")
    return story["longread_url"]


def story_view(conn: sqlite3.Connection, story: sqlite3.Row, app: AppConfig) -> StoryView | None:
    item = primary_item(conn, story["id"], app)
    if item is None:
        return None
    discussion = discussion_link(conn, story["id"])
    written = bool(story["tr_title"])
    section = app.section(story["section"])
    tags = json.loads(story["tags"] or "[]")
    # Uzun okuma gönderinin içinde açılır kutu olabilir; değilse düğme ya da link olarak verilir.
    content = json.loads(story["longread_json"]) if story["longread_json"] else None
    in_post = content is not None and app.scoring.longread_in_post
    follow_tag = tags[0] if tags and app.scoring.follow_buttons else ""
    return StoryView(
        title=story["tr_title"] if written else story["title_en"],
        url=item["url"],
        section=story["section"] or "",
        score=story["final_score"] or 0,
        section_label=section.label if section else "Haber",
        summary=story["tr_summary"] or "",
        details=json.loads(story["tr_details"] or "[]"),
        why=story["tr_why"] or "",
        tags=tags,
        event_type=story["event_type"] or "other",
        degraded=not written,
        discussion_url=discussion[0] if discussion else None,
        discussion_points=discussion[1] if discussion else 0,
        longread=content if in_post else None,
        longread_url=None if in_post else longread_link(conn, story),
        # Grupta yalnızca basana açılan uzun okuma: düğme bota haber verir, mesajı bot gönderir.
        longread_callback=(
            f"lr:{story['id']}" if content is not None and not in_post and app.scoring.longread_inline else None
        ),
        follow_tag=follow_tag,
        follow_url=bot_start_link(conn, f"{FOLLOW_START}{follow_tag}") if follow_tag else None,
    )


def _writer_should_fire(waiting: list[sqlite3.Row], app: AppConfig, now: datetime, headroom: bool = False) -> bool:
    """Anlık akış payı varsa hemen yazılır; yoksa yazar isteklerini biriktirir: grup dolunca, en
    eskisi yeterince bekleyince ya da önemli haber varsa."""
    cfg = app.scoring
    if headroom:
        return True
    if len(waiting) >= cfg.writer_batch_size or any(row["headline_at"] for row in waiting):
        return True
    oldest = min((from_iso(row["selected_at"]) for row in waiting if row["selected_at"]), default=now)
    return now - oldest >= timedelta(minutes=cfg.writer_max_wait_minutes)


async def process_posts(
    conn: sqlite3.Connection,
    llm: LLMClient | None,
    http: httpx.AsyncClient,
    app: AppConfig,
    clock: Clock,
    chat_id: str,
    *,
    admin_ids: list[int] | None = None,
    longread: LongreadOptions | None = None,
) -> dict:
    """Paylaşılmayı bekleyen hikâyeleri yazdırır ve gönderi olarak kuyruğa alır. Döngü özeti döner.
    `longread` verilmişse önemli haberler için gönderiden önce bir kez uzun okuma sayfası denenir."""
    cfg = app.scoring
    pending = _pending(conn)
    if not pending:
        return {}

    result: dict = {}
    waiting = [row for row in pending if not row["tr_title"] and row["write_attempts"] < cfg.writer_max_attempts]
    headroom = llm is not None and llm.has_headroom(cfg.flow_burst)
    if waiting and _writer_should_fire(waiting, app, clock.now(), headroom):
        stats = await try_write(conn, llm, http, app, clock, [row["id"] for row in waiting])
        result["stories_written"] = stats.written
        if stats.error:
            result["writer_error"] = stats.error
        if stats.error:
            # Önemli haber kota için saatlerce bekletilmez: yazarın çalışamadığı her döngü onun için
            # deneme sayılır, sınır aşılınca haber kaynak dilindeki başlıkla gider. Diğerleri
            # `post_max_wait_minutes` dolana kadar bekler.
            conn.executemany(
                "UPDATE stories SET write_attempts = write_attempts + 1 WHERE id = ?",
                [(row["id"],) for row in waiting if row["headline_at"]],
            )
        pending = _pending(conn)

    # Manşet yoksa (konusuz kanal ya da Manşet'siz düzen) ayrı duyuru mesajı olmaz: önemli haberin
    # gönderisi bildirimli gider ve başında ÖNEMLİ yazar.
    announce_in_post = FRONT not in topics_for(conn, chat_id)
    posted = longreads = 0
    for story in pending:
        if not _ready(story, app, clock.now()):
            continue
        # Uzun okuma gönderiyi bekletmez: olmazsa gönderi linksiz gider ve sonradan düzenlenmez.
        if longread is not None and await try_longread(conn, llm, http, app, clock, story, longread):
            longreads += 1
            story = conn.execute("SELECT * FROM stories WHERE id = ?", (story["id"],)).fetchone()
        now = clock.now()
        view = story_view(conn, story, app)
        if view is None:  # hikâyenin haberi kalmamış (veri temizliği); paylaşılacak link yok
            conn.execute("UPDATE stories SET status = 'archived' WHERE id = ?", (story["id"],))
            continue
        view.important = announce_in_post and bool(story["headline_at"])
        image_url = await _cover_image(conn, http, story, view.url) if cfg.post_images else None
        topic_key = app.topic_key(story["section"])

        if topic_missing(conn, chat_id, topic_key):
            alert_admin(
                conn, admin_ids or [], f"topic_missing:{topic_key}",
                f"'{topic_key}' konusu yok; bu bölümün haberleri başka bir konuya düşüyor. "
                "'newsbot setup-forum' komutu eksik konuyu oluşturur.",
                now, cfg.tz,
            )
        silent = not view.important or in_quiet_hours(now, cfg)
        with tx(conn):
            cursor = conn.execute(
                "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, preview_url, "
                "preview_large, buttons_json, silent, state, created_at) "
                "VALUES (?, 'post', ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    f"post:{story['id']}",
                    chat_id,
                    thread_for(conn, chat_id, topic_key),
                    render_post(view, links=not cfg.post_buttons),
                    image_url,
                    int(bool(image_url)),
                    dump(post_buttons(view)) if cfg.post_buttons else None,
                    int(silent),
                    to_iso(now),
                ),
            )
            if cursor.rowcount:
                conn.execute(
                    "INSERT OR IGNORE INTO outbox_stories (outbox_id, story_id) VALUES (?, ?)",
                    (cursor.lastrowid, story["id"]),
                )
                posted += 1
            conn.execute("UPDATE stories SET status = 'posted', posted_at = ? WHERE id = ?", (to_iso(now), story["id"]))
        log.info(
            "story post queued",
            _event="story.posted",
            story_id=story["id"],
            section=story["section"],
            final_score=story["final_score"],
            degraded=view.degraded,
            headline=story["headline_at"] is not None,
            longread=bool(view.longread or view.longread_url or view.longread_callback),
        )
    result["posts_queued"] = posted
    result["longreads_published"] = longreads
    return result


async def _cover_image(conn: sqlite3.Connection, http: httpx.AsyncClient, story: sqlite3.Row, url: str) -> str | None:
    """Haberin kapak görseli; sayfaya hikâye başına bir kez bakılır ve gönderiyi asla bekletmez."""
    if story["image_checked"]:
        return story["image_url"]
    try:
        image_url = await fetch_cover_image(http, url)
    except Exception:  # görsel bir süstür: hangi hata olursa olsun gönderi görselsiz gider
        log.warning("cover image lookup failed", _event="story.image_failed", story_id=story["id"], exc_info=True)
        image_url = None
    conn.execute("UPDATE stories SET image_url = ?, image_checked = 1 WHERE id = ?", (image_url, story["id"]))
    return image_url


def _pending(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM stories WHERE status = 'post_pending' "
        "ORDER BY (headline_at IS NOT NULL) DESC, final_score DESC, id"
    ).fetchall()


def _ready(story: sqlite3.Row, app: AppConfig, now: datetime) -> bool:
    """Gönderi kuyruğa alınabilir mi: metni yazıldı, yazmaktan vazgeçildi ya da yeterince beklendi."""
    cfg = app.scoring
    if story["tr_title"] or story["write_attempts"] >= cfg.writer_max_attempts:
        return True
    waited_since = from_iso(story["selected_at"]) if story["selected_at"] else now
    return now - waited_since >= timedelta(minutes=cfg.post_max_wait_minutes)


def process_headlines(conn: sqlite3.Connection, app: AppConfig, clock: Clock, chat_id: str) -> int:
    """Manşet için işaretlenmiş ve gönderisi sonuçlanmış hikâyelerin duyurusunu kuyruğa alır.
    Bekleme süresi ve sessiz saatler uygulanır. Kuyruğa alınan duyuru sayısını döner."""
    cfg = app.scoring
    topics = topics_for(conn, chat_id)
    if not topics:
        return 0  # konusuz akışta gönderinin kendisi duyurudur
    in_front = FRONT in topics
    fresh_since = to_iso(clock.now() - timedelta(hours=cfg.instant_max_age_hours))
    rows = conn.execute(
        "SELECT * FROM stories s WHERE s.status = 'posted' AND s.headline_at >= ? "
        "AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.dedup_key = 'headline:' || s.id) ORDER BY s.headline_at, s.id",
        (fresh_since,),
    ).fetchall()

    queued = 0
    for story in rows:
        post = post_ref(conn, story["id"])
        if post is not None and post["state"] in ("pending", "sending"):
            continue  # gönderinin mesaj kimliği oluşunca duyurulacak
        view = story_view(conn, story, app)
        if view is None:
            continue
        # Gönderinin akıbeti belirsiz ya da başarısızsa duyuru yine çıkar; link kaynağa gider.
        post_url = None
        if post is not None and post["state"] in ("sent", "dry") and post["tg_message_id"]:
            post_url = channel_message_url(post["chat_id"], post["tg_message_id"], post["thread_id"])
        thread_id, reply_to = thread_for(conn, chat_id, FRONT), None
        if not in_front:
            # Manşet'siz düzen: haber önemli hale gelmeden (sessizce) paylaşıldıysa duyuru, haberin kendi
            # konusunda gönderiye yanıt olarak gider. Gönderi zaten bildirimli gittiyse ikinci mesaj olmaz.
            if not post_url or not post["silent"]:
                continue
            thread_id, reply_to = post["thread_id"], post["tg_message_id"]

        now = clock.now()
        send_at = now
        last = kv_get(conn, LAST_HEADLINE_KEY)
        if last:
            send_at = max(now, from_iso(last) + timedelta(minutes=cfg.instant_cooldown_minutes))
        silent = in_quiet_hours(send_at, cfg)
        with tx(conn):
            buttons = [[url_button("📰 Habere git", post_url)]] if post_url and cfg.post_buttons and not reply_to else None
            cursor = conn.execute(
                "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, reply_to, text_html, preview_url, "
                "preview_large, buttons_json, silent, state, not_before, created_at) "
                "VALUES (?, 'headline', ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    f"headline:{story['id']}",
                    chat_id,
                    thread_id,
                    reply_to,
                    render_headline(view, post_url),
                    story["image_url"] or view.url,
                    int(bool(story["image_url"])),
                    dump(buttons),
                    int(silent),
                    to_iso(send_at),
                    to_iso(now),
                ),
            )
            if cursor.rowcount:
                conn.execute(
                    "INSERT OR IGNORE INTO outbox_stories (outbox_id, story_id) VALUES (?, ?)",
                    (cursor.lastrowid, story["id"]),
                )
                kv_set(conn, LAST_HEADLINE_KEY, to_iso(send_at))
                queued += 1
        log.info(
            "headline queued",
            _event="story.headline_queued",
            story_id=story["id"],
            final_score=story["final_score"],
            linked_to_post=post_url is not None,
            silent=silent,
        )
    return queued
