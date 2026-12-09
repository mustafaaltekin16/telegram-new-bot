"""Uzun okuma: önemli haberler için 300-450 kelimelik Türkçe açıklama yazısı.

İki hedefi vardır. Varsayılan (`native`): içerik veritabanına yazılır ve Telegram'ın içinde
gösterilir (bota özelden ya da grupta yalnızca düğmeye basana); grubun dışına hiçbir şey çıkmaz.
Diğeri: Telegraph'ta herkese açık, silinemeyen bir sayfa.

Gönderiden hemen önce, hikâye başına **bir kez** denenir ve gönderiyi asla bekletmez: LLM ya da
Telegraph kullanılamıyorsa gönderi uzun okuma olmadan gider, sonradan düzenlenmez. Koşullar sıkıdır
(yüksek puan, kaynağa dayalı metin, yeterince uzun makale gövdesi, günlük üst sınır) ve kuru
çalıştırmada buraya hiç girilmez.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime

import httpx

from ..clock import Clock, local_day_start, to_iso
from ..config import AppConfig
from ..extract import fetch_article_text
from ..observability import get_logger
from ..stories import primary_item
from ..telegraph import Node, create_page, element
from .client import LLMClient
from .prompts import LONGREAD_SYSTEM
from .schemas import LongRead
from .writer import clean_text

log = get_logger(__name__)

ARTICLE_CHARS = 12_000
MIN_WORDS = 120  # bundan kısa çıktı sayfa açmaya değmez (sayfa silinemez)
PARAGRAPH_CHARS = 900
BULLET_CHARS = 260
MAX_PARAGRAPHS = 4
MAX_BULLETS = 7
DISCLAIMER = (
    "Bu yazı, kaynak metinden yapay zeka ile özetlenerek hazırlanmıştır. "
    "Ayrıntılar ve doğrulama için kaynağa bakın."
)


@dataclass(frozen=True)
class LongreadOptions:
    token: str | None = None  # Telegraph erişim anahtarı; loglanmaz. Yoksa sayfa açılmaz
    author_name: str = ""
    native: bool = False  # içerik veritabanına yazılır ve Telegram içinde gösterilir


def skip_reason(conn: sqlite3.Connection, story: sqlite3.Row, app: AppConfig, now: datetime) -> str | None:
    """Hikâye uzun okumaya uygun değilse nedenini döner (LLM ya da ağ çağrısı yapmadan)."""
    cfg = app.scoring
    if story["longread_url"] or story["longread_json"] or story["longread_attempts"]:
        return "already_attempted"
    if (story["final_score"] or 0) < cfg.longread_min_score:
        return "score_below_threshold"
    if not story["tr_title"] or not story["grounded"]:
        return "not_grounded"
    day_start = to_iso(local_day_start(now, cfg.tz))
    published_today = conn.execute(
        "SELECT COUNT(*) FROM stories WHERE (longread_url IS NOT NULL OR longread_json IS NOT NULL) "
        "AND posted_at >= ?", (day_start,)
    ).fetchone()[0]
    if published_today >= cfg.longread_daily_cap:
        return "daily_cap"
    return None


async def try_longread(
    conn: sqlite3.Connection,
    llm: LLMClient | None,
    http: httpx.AsyncClient,
    app: AppConfig,
    clock: Clock,
    story: sqlite3.Row,
    options: LongreadOptions,
) -> str | None:
    """Uygunsa uzun okumayı yazar: içeriği hikâyeye kaydeder ya da Telegraph sayfası açıp adresini
    kaydeder. Yazıldıysa hedefi ("native" ya da sayfanın adresi) döner. Asla hata fırlatmaz."""
    if skip_reason(conn, story, app, clock.now()) is not None or llm is None:
        return None
    if llm.unavailable_reason("longread"):
        return None  # kota ya da yazara ayrılan rezerv; gönderi linksiz gider

    started = time.monotonic()
    outcome, url, words = "error", None, 0
    try:
        item = primary_item(conn, story["id"], app)
        body = await _article_body(conn, http, item, app) if item is not None else ""
        if len(body) < app.scoring.longread_min_body_chars:
            outcome = "body_too_short"
            return None

        # Deneme, dış çağrılardan önce sayılır: süreç yarıda kesilse de ikinci bir sayfa açılmaz.
        conn.execute("UPDATE stories SET longread_attempts = longread_attempts + 1 WHERE id = ?", (story["id"],))
        source = app.source(item["source_id"])
        payload = {
            "title": story["title_en"],
            "source": source.name if source else item["source_id"],
            "article": body[:ARTICLE_CHARS],
        }
        result = await llm.generate("longread", LONGREAD_SYSTEM, json.dumps(payload, ensure_ascii=False), LongRead)
        if not result.grounded:
            outcome = "not_grounded"
            return None
        source_name = source.name if source else "kaynak"
        nodes, words = build_nodes(result, item["url"], source_name)
        if words < MIN_WORDS:
            outcome = "output_too_short"
            return None

        if options.native or not options.token:
            content = build_content(result, item["url"], source_name)
            conn.execute(
                "UPDATE stories SET longread_json = ? WHERE id = ?", (json.dumps(content, ensure_ascii=False), story["id"])
            )
            outcome = "published"
            url = "native"
            return url
        url = await create_page(http, options.token, story["tr_title"], nodes, options.author_name)
        conn.execute("UPDATE stories SET longread_url = ? WHERE id = ?", (url, story["id"]))
        outcome = "published"
        return url
    except Exception as exc:
        # Uzun okuma isteğe bağlı bir ektir; hangi hata olursa olsun gönderi linksiz devam eder.
        outcome = f"failed:{type(exc).__name__}"
        return None
    finally:
        # Koşul sağlanmadığı için atlamak olağandır; hata ile düşmek (yedek yola geçiş) uyarıdır.
        emit = log.warning if outcome.startswith("failed") else log.info
        emit(
            "longread attempted",
            _event="longread.published" if outcome == "published" else "longread.skipped",
            story_id=story["id"],
            outcome=outcome,
            target="telegram" if url == "native" else "telegraph" if url else None,
            words=words,
            duration_ms=int((time.monotonic() - started) * 1000),
        )


async def _article_body(conn: sqlite3.Connection, http: httpx.AsyncClient, item: sqlite3.Row, app: AppConfig) -> str:
    """Makale gövdesi; saklanan metin kısaysa sayfanın kendisi bir kez çekilir."""
    body = item["body_text"] or ""
    if len(body) >= app.scoring.longread_min_body_chars:
        return body
    fetched = await fetch_article_text(http, item["url"])
    if fetched and len(fetched) > len(body):
        conn.execute("UPDATE items SET body_text = ? WHERE id = ?", (fetched, item["id"]))
        return fetched
    return body


def build_nodes(result: LongRead, source_url: str, source_name: str) -> tuple[list[Node], int]:
    """Modelin alanlarından sayfa düğümlerini kurar; (düğümler, kelime sayısı) döner.
    Model metni düz metin olarak yerleşir: link, etiket ve @mention ayıklanır. Sayfadaki tek link
    kaynak kaydından gelen adrestir."""
    lead, sections = _sections(result)

    nodes: list[Node] = []
    texts: list[str] = []
    if lead:
        nodes.append(element("p", element("b", lead)))
        texts.append(lead)
    for heading, lines, as_list in sections:
        if not lines:
            continue
        nodes.append(element("h3", heading))
        if as_list:
            nodes.append(element("ul", *(element("li", line) for line in lines)))
        else:
            nodes.extend(element("p", line) for line in lines)
        texts.extend(lines)

    nodes.append(element("hr"))
    nodes.append(element("p", "Kaynak: ", element("a", source_name, href=source_url)))
    nodes.append(element("p", element("i", DISCLAIMER)))
    return nodes, sum(len(text.split()) for text in texts)


def _sections(result: LongRead) -> tuple[str, list[tuple[str, list[str], bool]]]:
    """Temizlenmiş giriş ve bölümler: (başlık, satırlar, madde listesi mi)."""
    return clean_text(result.lead, PARAGRAPH_CHARS), [
        ("Ne oldu", _paragraphs(result.what_happened), False),
        ("Ayrıntılar", _bullets(result.details), True),
        ("Kimi etkiler", _paragraphs(result.who_is_affected), False),
        ("Ne yapmalı", _bullets(result.what_to_do), True),
    ]


def build_content(result: LongRead, source_url: str, source_name: str) -> dict:
    """Telegram içinde gösterilecek uzun okumanın saklanan hali. Model metni düz metindir; tek link
    kaynak kaydından gelen adrestir."""
    lead, sections = _sections(result)
    return {
        "lead": lead,
        "sections": [{"heading": heading, "lines": lines, "list": as_list} for heading, lines, as_list in sections if lines],
        "source_url": source_url,
        "source_name": source_name,
    }


def _paragraphs(values: list[str]) -> list[str]:
    cleaned = [clean_text(value, PARAGRAPH_CHARS) for value in values]
    return [value for value in cleaned if value][:MAX_PARAGRAPHS]


def _bullets(values: list[str]) -> list[str]:
    cleaned = [clean_text(value.lstrip("-•*· \t"), BULLET_CHARS) for value in values]
    return [value for value in cleaned if value][:MAX_BULLETS]
