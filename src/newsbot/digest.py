"""Günün Özeti: son 24 saatte bölümlerde paylaşılan hikâyelerin en iyileri, her biri kendi
gönderisine linkli tek satır. Haberi yeniden anlatmaz; gazetenin ön sayfası gibi yönlendirir.

Zamanlayıcıya değil veritabanı durumuna bakar: "bugün için özet kaydı yok ve saat geçti" ise
özetin vadesi gelmiştir (süreç kapalı kalsa da kaçmaz). Yazar ya da triage çalıştırmaz.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import brand
from .clock import Clock, to_iso
from .config import AppConfig
from .db import tx
from .feedback import likes_for
from .observability import get_logger
from .publish import assistant_link
from .stories import post_ref, primary_item
from .telegram.format import (
    DigestEntry,
    DigestView,
    SharedEntry,
    caption_fits,
    channel_message_url,
    digest_blocks,
    digest_title,
    render_digest,
    turkish_date,
)
from .telegram.forum import plain_name
from .telegram.keyboard import Buttons, dump, url_button
from .telegram.topics import FRONT, thread_for

log = get_logger(__name__)

WINDOW_HOURS = 24


@dataclass
class DigestPart:
    """Tek bir konuya giden özet: Manşet düzeninde tek parça (topic None), Manşet'siz düzende
    her haber konusu için bir parça."""

    topic: str | None
    view: DigestView
    story_ids: list[int]
    topic_name: str = ""


@dataclass
class DigestPlan:
    day: str  # yerel tarih
    status: str  # ready | waiting | empty
    view: DigestView | None = None  # ilk parçanın görünümü
    story_ids: list[int] | None = None  # tüm parçalardaki hikâyeler
    share_ids: list[int] | None = None  # özete giren üye paylaşımları
    parts: list[DigestPart] = field(default_factory=list)


def digest_due(conn: sqlite3.Connection, app: AppConfig, now: datetime) -> str | None:
    """Özet vadesi geldiyse yerel tarihi döner."""
    local = now.astimezone(app.scoring.tz)
    if local.hour < app.scoring.digest_hour:
        return None
    day = local.date().isoformat()
    if conn.execute("SELECT 1 FROM digests WHERE digest_date = ?", (day,)).fetchone():
        return None
    return day


def select_stories(
    conn: sqlite3.Connection, app: AppConfig, now: datetime, sections: set[str] | None = None
) -> list[sqlite3.Row]:
    """Son 24 saatte paylaşılmış, henüz bir özete girmemiş en yüksek puanlı hikâyeler (`sections`
    verilmişse yalnızca o bölümlerden). Tek bölüm özeti doldurmasın diye bölüm başına sınır vardır."""
    cfg = app.scoring
    rows = conn.execute(
        "SELECT * FROM stories WHERE status = 'posted' AND digest_date IS NULL AND posted_at >= ? "
        "ORDER BY final_score DESC, posted_at DESC, id",
        (to_iso(now - timedelta(hours=WINDOW_HOURS)),),
    ).fetchall()
    selected: list[sqlite3.Row] = []
    per_section: dict[str, int] = {}
    for row in rows:
        section = row["section"] or ""
        if sections is not None and section not in sections:
            continue
        if per_section.get(section, 0) >= cfg.digest_max_per_section:
            continue
        per_section[section] = per_section.get(section, 0) + 1
        selected.append(row)
        if len(selected) >= cfg.digest_size:
            break
    return selected


def _entry(
    conn: sqlite3.Connection, story: sqlite3.Row, app: AppConfig, now: datetime
) -> tuple[DigestEntry | None, bool]:
    """Özet satırı ve "gönderi yeni kuyruğa girdi, birazdan gönderilecek" bilgisi."""
    item = primary_item(conn, story["id"], app)
    if item is None:
        return None, False
    post = post_ref(conn, story["id"])
    # Yalnızca yeni kuyruğa girmiş gönderi beklenir; uzun süredir gönderilemeyen (ör. gönderim
    # duraklatılmış) gönderi özeti bekletmez, satırı kaynağa link verir.
    wait_since = to_iso(now - timedelta(minutes=app.scoring.digest_wait_minutes))
    in_flight = post is not None and post["state"] in ("pending", "sending") and post["created_at"] >= wait_since
    url = None
    if post is not None and post["state"] in ("sent", "dry") and post["tg_message_id"]:
        url = channel_message_url(post["chat_id"], post["tg_message_id"], post["thread_id"])
    section = app.section(story["section"])
    entry = DigestEntry(
        title=story["tr_title"] or story["title_en"],
        url=url or item["url"],  # gönderi linki yoksa (belirsiz / başarısız gönderim) kaynağa gider
        section=story["section"] or "",
        longread_url=story["longread_url"],
        likes=likes_for(conn, post["chat_id"], post["tg_message_id"]) if post is not None else 0,
        **({"section_heading": section.name} if section else {}),
    )
    return entry, in_flight


def select_shares(conn: sqlite3.Connection, app: AppConfig, now: datetime) -> tuple[list[SharedEntry], list[int]]:
    """Son 24 saatte üyelerin paylaştığı ve botun yorumladığı linkler; satır üyenin mesajına gider."""
    rows = conn.execute(
        "SELECT * FROM shared_links WHERE status = 'commented' AND origin IN ('group', 'published') "
        "AND digest_date IS NULL AND created_at >= ? ORDER BY id DESC LIMIT ?",
        (to_iso(now - timedelta(hours=WINDOW_HOURS)), app.scoring.digest_shares),
    ).fetchall()
    entries = [SharedEntry(title=row["title"], url=_share_url(conn, row), shared_by=row["user_name"] or "") for row in rows]
    return entries, [row["id"] for row in rows]


def _share_url(conn: sqlite3.Connection, share: sqlite3.Row) -> str:
    """Paylaşımın gruptaki mesajı: üyenin kendi mesajı ya da (özelden gelip paylaşıldıysa) botun mesajı."""
    if share["origin"] == "published":
        sent = conn.execute(
            "SELECT chat_id, tg_message_id, thread_id FROM outbox WHERE dedup_key = ? AND state = 'sent'",
            (f"pub:{share['id']}",),
        ).fetchone()
        url = channel_message_url(sent["chat_id"], sent["tg_message_id"], sent["thread_id"]) if sent else None
        return url or share["url"]
    return channel_message_url(share["chat_id"], share["message_id"], share["thread_id"]) or share["url"]


def prepare_digest(conn: sqlite3.Connection, app: AppConfig, clock: Clock, day: str) -> DigestPlan:
    """Özete girecek hikâyeleri seçer; hikâye durumlarını değiştirmez. Seçilen gönderiler henüz
    gönderilmediyse (mesaj kimlikleri yok) kısa bir süre 'waiting' döner."""
    now = clock.now()
    per_topic = app.front_topic_name is None
    # Manşet'siz düzende her haber konusu kendi özetini alır; üye linkleri zaten kendi konularında
    # durduğu için özette ayrıca listelenmez.
    groups: list[tuple[str | None, str, set[str] | None]] = (
        [(key, name, set(app.topic_sections(key))) for key, name, _ in app.news_topic_list]
        if per_topic else [(None, "", None)]
    )
    shared, share_ids = ([], []) if per_topic else select_shares(conn, app, now)

    since = to_iso(now - timedelta(hours=WINDOW_HOURS))
    scanned = conn.execute(
        "SELECT COUNT(*) FROM items WHERE fetched_at >= ? AND status != 'bootstrap'", (since,)
    ).fetchone()[0]
    posted_sections = [
        row[0] or "" for row in conn.execute("SELECT section FROM stories WHERE status = 'posted' AND posted_at >= ?", (since,))
    ]

    parts: list[DigestPart] = []
    any_in_flight = False
    for topic, topic_name, sections in groups:
        entries: list[DigestEntry] = []
        ids: list[int] = []
        for story in select_stories(conn, app, now, sections):
            entry, in_flight = _entry(conn, story, app, now)
            if entry is None:
                continue
            entries.append(entry)
            ids.append(story["id"])
            any_in_flight = any_in_flight or in_flight
        part_shared = shared if topic is None else []
        if not entries and not part_shared:
            continue
        view = DigestView(
            day=now.astimezone(app.scoring.tz).date(),
            scanned=scanned,
            posted=sum(1 for section in posted_sections if sections is None or section in sections),
            entries=entries,
            section_order=list(app.section_ids),
            shared=part_shared,
            shared_heading=app.shared_topic_name,
            scoped=topic is not None,
        )
        parts.append(DigestPart(topic, view, ids, topic_name))
    if not parts:
        return DigestPlan(day=day, status="empty")
    if any_in_flight:
        return DigestPlan(day=day, status="waiting")
    return DigestPlan(
        day=day, status="ready", view=parts[0].view, story_ids=[i for part in parts for i in part.story_ids],
        share_ids=share_ids, parts=parts,
    )


def draw_cover(media_dir: Path | None, name: str, **content) -> str | None:
    """Özet kapağını çizer ve dosya yolunu döner. Kapak bir süstür: çizilemezse özet görselsiz gider."""
    if media_dir is None or not brand.available():
        return None
    try:
        return str(brand.cover(media_dir / f"{name}.jpg", **content))
    except Exception:
        log.warning("digest cover failed", _event="digest.cover_failed", name=name, exc_info=True)
        return None


def enqueue_parts(
    conn: sqlite3.Connection, prefix: str, chat_id: str, thread_id: int | None, now_iso: str, *,
    messages: list[str], cover: str | None = None, headless: list[str] | None = None, caption: str = "",
    last_buttons: Buttons | None = None,
) -> list[int]:
    """Özet mesajlarını kuyruğa alır; kuyruk satırlarının kimliklerini döner. Kapak varsa: özet tek
    mesajsa ve başlığa sığıyorsa görselin altına yazılır; sığmıyorsa görsel kısa bir başlıkla önden
    gider, liste (`headless`: başlıksız hali) ardından sessizce gelir. İlk mesaj bildirimlidir.
    `last_buttons` son mesajın altına konur."""
    rows: list[tuple[int, str, str | None]] = []  # (parça no, metin, görsel)
    if cover and len(messages) == 1 and caption_fits(messages[0]):
        rows.append((1, messages[0], cover))
    elif cover:
        rows.append((0, caption, cover))
        rows += [(part, text, None) for part, text in enumerate(headless or messages, start=1)]
    else:
        rows += [(part, text, None) for part, text in enumerate(messages, start=1)]
    ids = []
    for index, (part, text, photo) in enumerate(rows):
        cursor = conn.execute(
            "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, photo_path, buttons_json, "
            "silent, state, created_at) VALUES (?, 'digest', ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                f"{prefix}:{part}", chat_id, thread_id, text, photo,
                dump(last_buttons) if index == len(rows) - 1 else None, int(index > 0), now_iso,
            ),
        )
        if cursor.rowcount:
            ids.append(cursor.lastrowid)
    return ids


def commit_digest(
    conn: sqlite3.Connection, plan: DigestPlan, clock: Clock, chat_id: str, *, media_dir: Path | None = None
) -> int:
    """Özeti kuyruğa alır ve günü tek işlemde kapatır; mesaj sayısını döner. Manşet düzeninde özet
    Manşet'e, Manşet'siz düzende her parça kendi haber konusuna gider. `media_dir` verilmişse her
    parça, manşetlerini taşıyan bir kapak görseliyle gider."""
    now_iso = to_iso(clock.now())
    covers: dict[str | None, str | None] = {}
    for part in plan.parts if media_dir is not None else []:
        view = part.view
        scope = f" · {plain_name(part.topic_name)}" if part.topic_name else ""
        covers[part.topic] = draw_cover(
            media_dir, f"digest-{plan.day}" + (f"-{part.topic}" if part.topic else ""),
            label="Günün Özeti" + scope, date_text=turkish_date(view.day),
            headlines=[entry.title for entry in view.entries[:3]] or [entry.title for entry in view.shared[:3]],
            stats=f"{view.scanned} haber tarandı · {view.posted} haber paylaşıldı",
        )
    with tx(conn):
        if plan.status == "empty":
            conn.execute(
                "INSERT OR IGNORE INTO digests (digest_date, status, prepared_at) VALUES (?, 'skipped_empty', ?)",
                (plan.day, now_iso),
            )
            return 0

        total = 0
        link = assistant_link(conn)
        assistant = [[url_button("🤖 Kişisel asistan: ara, takip et, link özetle", link)]] if link else None
        for part in plan.parts:
            messages = render_digest(part.view)
            outbox_ids = enqueue_parts(
                conn, f"digest:{plan.day}" + (f":{part.topic}" if part.topic else ""), chat_id,
                thread_for(conn, chat_id, part.topic or FRONT), now_iso,
                messages=messages, cover=covers.get(part.topic), headless=render_digest(part.view, with_header=False),
                caption=f"<b>{digest_title(part.view)}</b>\n{digest_blocks(part.view)[0]}", last_buttons=assistant,
            )
            for outbox_id in outbox_ids:
                conn.executemany(
                    "INSERT OR IGNORE INTO outbox_stories (outbox_id, story_id) VALUES (?, ?)",
                    [(outbox_id, story_id) for story_id in part.story_ids],
                )
            total += len(messages)
        for table, ids in (("stories", plan.story_ids), ("shared_links", plan.share_ids or [])):
            if ids:
                placeholders = ",".join("?" * len(ids))
                conn.execute(f"UPDATE {table} SET digest_date = ? WHERE id IN ({placeholders})", (plan.day, *ids))
        conn.execute(
            "INSERT OR IGNORE INTO digests (digest_date, status, story_ids, prepared_at) VALUES (?, 'sent', ?, ?)",
            (plan.day, json.dumps(plan.story_ids), now_iso),
        )
        return total
