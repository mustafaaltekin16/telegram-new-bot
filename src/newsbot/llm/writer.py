"""Yazar: paylaşılacak hikâyeler için makale gövdesinden Türkçe başlık, özet ve gerekçe üretir."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

import httpx

from ..clock import Clock, to_iso
from ..config import AppConfig
from ..db import tx
from ..extract import fetch_article_text
from ..normalize import truncate
from ..observability import get_logger
from ..stories import primary_item
from .client import LLMClient, LLMError, LLMInvalidOutput, LLMUnavailable
from .prompts import WRITER_SYSTEM
from .schemas import WrittenBatch, WrittenItem

log = get_logger(__name__)

ARTICLE_CHARS = 4000
MIN_BODY_CHARS = 400  # bundan kısa metin "tam metin" sayılmaz, sayfa çekilmeye çalışılır
TITLE_CHARS = 110
SUMMARY_CHARS = 360
WHY_CHARS = 200
DETAIL_CHARS = 220
MAX_DETAILS = 6

_URL_RE = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
_MENTION_RE = re.compile(r"(?<!\w)@\w+")
_TAG_RE = re.compile(r"<[^>]*>")
_SPACE_RE = re.compile(r"\s+")


@dataclass
class WriterStats:
    requested: int = 0
    written: int = 0
    extracted: int = 0  # gövdesi sayfadan çekilen
    fallback: int = 0  # gövde alınamadı, başlık + snippet kullanıldı
    error: str | None = None  # yazar çalışamadıysa nedeni
    attempted: bool = False  # LLM'e istek atıldı mı


async def try_write(
    conn: sqlite3.Connection,
    llm: LLMClient | None,
    http: httpx.AsyncClient,
    app: AppConfig,
    clock: Clock,
    story_ids: list[int],
    *,
    system: str = WRITER_SYSTEM,
) -> WriterStats:
    """`write_stories`'i çalıştırır; LLM kullanılamıyorsa nedenini `stats.error` içinde döner.
    Çağıran taraf eksik kalan metinlere göre bekler ya da kaynak dilindeki başlıkla devam eder."""
    stats = WriterStats(requested=len(story_ids))
    stats.error = "llm_not_configured" if llm is None else llm.unavailable_reason("writer")
    if stats.error is not None:
        return stats  # istek atılmadı (kota, bütçe ya da ara verme); döngü özetinde görünür

    stats.attempted = True
    try:
        stats = await write_stories(conn, llm, http, app, clock, story_ids, system=system)
        stats.attempted = True
    except LLMError as exc:
        stats.error = type(exc).__name__  # ayrıntı istemcinin llm.request satırında
    # Gövdesi alınamayan haber başlık + snippet'ten yazılır; sessiz kalite düşüşü görünür olmalı.
    emit = log.warning if stats.error or stats.fallback else log.info
    emit(
        "stories written",
        _event="writer.completed",
        requested=stats.requested,
        written=stats.written,
        body_extracted=stats.extracted,
        body_fallback=stats.fallback,
        error=stats.error,
    )
    return stats


async def write_stories(
    conn: sqlite3.Connection,
    llm: LLMClient,
    http: httpx.AsyncClient,
    app: AppConfig,
    clock: Clock,
    story_ids: list[int],
    *,
    system: str = WRITER_SYSTEM,
) -> WriterStats:
    """Verilen hikâyelerden Türkçe metni olmayanları yazar. Geçersiz çıktıda ve kalıcı hatada deneme
    sayacı artar; kota ya da geçici kesintide (LLMUnavailable) artmaz. LLMError çağırana yükselir."""
    stats = WriterStats()
    if not story_ids:
        return stats
    todo = [
        row
        for row in conn.execute(
            f"SELECT id, title_en FROM stories WHERE tr_title IS NULL AND id IN ({','.join('?' * len(story_ids))})",
            story_ids,
        )
    ]
    size = app.scoring.writer_batch_size
    for start in range(0, len(todo), size):
        batch = todo[start : start + size]
        stats.requested += len(batch)
        entries = [await _entry(conn, http, app, row, stats) for row in batch]
        entries = [entry for entry in entries if entry is not None]
        if not entries:
            continue
        batch_ids = [row["id"] for row in batch]
        try:
            result = await llm.generate(
                "writer", system, json.dumps({"ITEMS": entries}, ensure_ascii=False), WrittenBatch
            )
        except LLMInvalidOutput:
            _count_attempt(conn, batch_ids)
            continue
        except LLMUnavailable:
            raise  # kota ya da kesinti içerik hatası değildir: deneme sayılmaz, hikâye bekler
        except Exception:
            _count_attempt(conn, batch_ids)
            raise

        written = {item.id: item for item in result.items}
        now_iso = to_iso(clock.now())
        with tx(conn):
            for story_id in batch_ids:
                item = written.get(f"W{story_id}")
                cleaned = _clean(item) if item else None
                if cleaned is None:
                    conn.execute("UPDATE stories SET write_attempts = write_attempts + 1 WHERE id = ?", (story_id,))
                    continue
                conn.execute(
                    "UPDATE stories SET tr_title = ?, tr_summary = ?, tr_why = ?, tr_details = ?, grounded = ?, "
                    "written_at = ? WHERE id = ?",
                    (*cleaned, json.dumps(clean_details(item.tr_details), ensure_ascii=False), int(item.grounded),
                     now_iso, story_id),
                )
                stats.written += 1
    return stats


async def _entry(
    conn: sqlite3.Connection, http: httpx.AsyncClient, app: AppConfig, story: sqlite3.Row, stats: WriterStats
) -> dict | None:
    item = primary_item(conn, story["id"], app)
    if item is None:
        return None
    body = item["body_text"] or ""
    if len(body) < MIN_BODY_CHARS:
        fetched = await fetch_article_text(http, item["url"])
        if fetched and len(fetched) >= MIN_BODY_CHARS:
            body = fetched
            conn.execute("UPDATE items SET body_text = ? WHERE id = ?", (fetched, item["id"]))
            stats.extracted += 1
    if len(body) < MIN_BODY_CHARS:
        body = body or item["snippet"] or ""
        stats.fallback += 1
    source = app.source(item["source_id"])
    return {
        "id": f"W{story['id']}",
        "title": story["title_en"],
        "source": source.name if source else item["source_id"],
        "article": body[:ARTICLE_CHARS],
    }


def _count_attempt(conn: sqlite3.Connection, story_ids: list[int]) -> None:
    conn.executemany("UPDATE stories SET write_attempts = write_attempts + 1 WHERE id = ?", [(i,) for i in story_ids])


def clean_text(value: str, limit: int) -> str:
    """Model çıktısından link, @mention ve etiketleri atar. Linkler yalnızca kaynak kaydından gelir."""
    text = _TAG_RE.sub(" ", value)
    text = _URL_RE.sub(" ", text)
    text = _MENTION_RE.sub(" ", text)
    return truncate(_SPACE_RE.sub(" ", text).strip(), limit)


def clean_details(details: list[str]) -> list[str]:
    """Detay maddeleri: baştaki madde işaretleri atılır, boşlar elenir, sayı ve uzunluk sınırlanır."""
    cleaned = [clean_text(detail.lstrip("-•*· 	"), DETAIL_CHARS) for detail in details]
    return [detail for detail in cleaned if detail][:MAX_DETAILS]


def _clean(item: WrittenItem) -> tuple[str, str, str] | None:
    title = clean_text(item.tr_title, TITLE_CHARS).rstrip(".")
    summary = clean_text(item.tr_summary, SUMMARY_CHARS)
    why = clean_text(item.tr_why, WHY_CHARS)
    if not title or not summary:
        return None
    return title, summary, why
