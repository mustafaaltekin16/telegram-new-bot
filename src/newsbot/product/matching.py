"""Eşleştirme: hangi hikâye hangi kanala girer?

İş birimi (hikâye, kanal) çiftidir. Aday çift: hikâyenin bir haberi kanalın kaynaklarından birinden
gelmiş ve bu çift için henüz karar verilmemiş. Karar her zaman kaydedilir (olumsuz da), böylece
aynı çift bir daha sorulmaz.

Maliyeti düşük tutan üç kural:
1. Ön kapı: kanalın anahtar kelimelerinden hiçbiri geçmeyen haber modele gitmez (`gate`).
2. Paketleme: bir istek, kaynak ayrımı gözetmeden en çok 20 hikâye ve 12 kanal taşır.
3. Biriktirme: kanalın `eval_minutes` süresi dolana ya da paket dolana kadar beklenir.

Model kullanılamazsa (kota, kesinti) iş bekler; uzun süre beklerse kapıdan geçen çift kuralla kabul
edilir (`matched_by = 'rule'`), kanal boş kalmaz.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from ..clock import from_iso, to_iso
from ..db import tx
from ..llm.client import LLMError, LLMInvalidOutput, LLMUnavailable
from ..llm.matcher import MATCH_SYSTEM, MatchBatch
from ..normalize import fold_tr, strip_html, term_matches, truncate
from ..observability import get_logger

log = get_logger(__name__)

MATCH_WINDOW_HOURS = 72  # bundan önce görülen haberler için karar verilmez
MAX_STORIES_PER_REQUEST = 20
MAX_CHANNELS_PER_REQUEST = 12
MAX_REQUESTS_PER_TICK = 4
MAX_REQUESTS_PER_BATCH = 6  # geçersiz çıktıda bölerek denemenin tavanı
RULE_FALLBACK_HOURS = 6
SNIPPET_CHARS = 300
PURPOSE = "match"


@dataclass
class Pending:
    """Karar bekleyen hikâye ve aday kanalları."""

    story_id: int
    seen_at: datetime
    channels: list[int] = field(default_factory=list)


def candidate_pairs(conn: sqlite3.Connection, now: datetime) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT cs.channel_id, i.story_id, MIN(i.fetched_at) AS seen_at "
        "FROM channel_sources cs "
        "JOIN channels c ON c.id = cs.channel_id AND c.status = 'active' "
        "JOIN items i ON i.source_id = cs.source_id AND i.story_id IS NOT NULL AND i.fetched_at >= ? "
        "LEFT JOIN channel_stories x ON x.channel_id = cs.channel_id AND x.story_id = i.story_id "
        "WHERE x.story_id IS NULL "
        "GROUP BY cs.channel_id, i.story_id",
        (to_iso(now - timedelta(hours=MATCH_WINDOW_HOURS)),),
    ).fetchall()


def story_haystack(conn: sqlite3.Connection, story_id: int) -> str:
    """Ön kapının aradığı metin: hikâyenin başlıkları ve kısa özetleri, sadeleştirilmiş."""
    parts = []
    for row in conn.execute("SELECT title, snippet FROM items WHERE story_id = ?", (story_id,)):
        parts += [row["title"] or "", strip_html(row["snippet"] or "")[:600]]
    story = conn.execute("SELECT tr_title, tr_summary FROM stories WHERE id = ?", (story_id,)).fetchone()
    if story is not None:
        parts += [story["tr_title"] or "", story["tr_summary"] or ""]
    return fold_tr(" ".join(parts))


def passes_gate(channel: sqlite3.Row, haystack: str) -> bool:
    keywords = json.loads(channel["keywords_json"] or "[]")
    if channel["gate_mode"] != "keywords" or not keywords:
        return True
    return any(term_matches(word, haystack) for word in keywords)


def decide(
    conn: sqlite3.Connection, channel_id: int, story_id: int, *, matched: bool, by: str, now: datetime,
    score: int | None = None,
) -> None:
    conn.execute(
        "INSERT INTO channel_stories (channel_id, story_id, matched, matched_by, score, decided_at) "
        "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(channel_id, story_id) DO NOTHING",
        (channel_id, story_id, int(matched), by, score, to_iso(now)),
    )
    if matched:
        conn.execute("UPDATE channels SET last_matched_at = ? WHERE id = ?", (to_iso(now), channel_id))
        if score is not None:
            conn.execute(
                "UPDATE stories SET llm_score = MAX(COALESCE(llm_score, 0), ?) WHERE id = ?", (score, story_id)
            )


async def match_stage(ctx, *, force: bool = False) -> dict:
    """`ctx`: pipeline.Context (llm bir LLMPool ya da LLMClient)."""
    conn, now = ctx.conn, ctx.clock.now()
    pairs = candidate_pairs(conn, now)
    if not pairs:
        return {}
    channels = {
        row["id"]: row
        for row in conn.execute(
            f"SELECT * FROM channels WHERE id IN ({','.join('?' * len({p['channel_id'] for p in pairs}))})",
            list({p["channel_id"] for p in pairs}),
        )
    }

    pending: dict[int, Pending] = {}
    gated = 0
    haystacks: dict[int, str] = {}
    with tx(conn):
        for pair in pairs:
            story_id, channel = pair["story_id"], channels[pair["channel_id"]]
            if story_id not in haystacks:
                haystacks[story_id] = story_haystack(conn, story_id)
            if not passes_gate(channel, haystacks[story_id]):
                decide(conn, channel["id"], story_id, matched=False, by="gate", now=now)
                gated += 1
                continue
            entry = pending.setdefault(story_id, Pending(story_id, from_iso(pair["seen_at"])))
            entry.seen_at = min(entry.seen_at, from_iso(pair["seen_at"]))
            entry.channels.append(channel["id"])

    summary: dict = {"match_gated": gated}
    if not pending:
        return summary

    llm = ctx.llm
    reason = "llm_not_configured" if llm is None else llm.unavailable_reason(PURPOSE)
    if reason:
        summary["match_skipped"] = reason
        summary["match_by_rule"] = _rule_fallback(conn, pending, now)
        return summary

    if not force and not _ready(pending, channels, now):
        summary["match_waiting"] = sum(len(entry.channels) for entry in pending.values())
        return summary

    decided = requests = 0
    queue = sorted(pending.values(), key=lambda entry: entry.seen_at)
    for _ in range(MAX_REQUESTS_PER_TICK):
        batch, queue = _next_batch(queue)
        if not batch:
            break
        try:
            results, failed = await _classify(ctx, batch, channels, [MAX_REQUESTS_PER_BATCH])
        except LLMUnavailable as exc:
            summary["match_skipped"] = str(exc)
            break
        except LLMError as exc:
            summary["match_skipped"] = type(exc).__name__
            break
        requests += 1
        decided += _apply(conn, batch, results, failed, ctx.clock.now())
    summary.update({"match_requests": requests, "match_decided": decided})
    return summary


def _ready(pending: dict[int, Pending], channels: dict[int, sqlite3.Row], now: datetime) -> bool:
    if len(pending) >= MAX_STORIES_PER_REQUEST:
        return True
    for entry in pending.values():
        wait = min(channels[channel_id]["eval_minutes"] for channel_id in entry.channels)
        if now - entry.seen_at >= timedelta(minutes=wait):
            return True
    return False


def _next_batch(queue: list[Pending]) -> tuple[list[Pending], list[Pending]]:
    """En eski hikâyeden başlayarak, kanal sayısı sınırını aşmadan paket doldurur."""
    batch: list[Pending] = []
    channel_set: set[int] = set()
    rest: list[Pending] = []
    for entry in queue:
        candidates = entry.channels[:MAX_CHANNELS_PER_REQUEST]
        if len(batch) < MAX_STORIES_PER_REQUEST and len(channel_set | set(candidates)) <= MAX_CHANNELS_PER_REQUEST:
            batch.append(Pending(entry.story_id, entry.seen_at, candidates))
            channel_set |= set(candidates)
            leftover = entry.channels[MAX_CHANNELS_PER_REQUEST:]
            if leftover:
                rest.append(Pending(entry.story_id, entry.seen_at, leftover))
        else:
            rest.append(entry)
    return batch, rest


async def _classify(
    ctx, batch: list[Pending], channels: dict[int, sqlite3.Row], requests_left: list[int]
) -> tuple[dict[str, dict[int, int]], set[int]]:
    """{hikâye etiketi: {kanal: puan}} ve kalıcı olarak değerlendirilemeyen hikâyeler.
    Geçersiz çıktıda paket ikiye bölünür; tek hikâye bile geçersizse o hikâye 'error' olur."""
    if requests_left[0] <= 0:
        return {}, set()
    requests_left[0] -= 1
    try:
        return await _request(ctx, batch, channels), set()
    except LLMInvalidOutput:
        if len(batch) == 1:
            return {}, {batch[0].story_id}
        middle = len(batch) // 2
        first, failed_a = await _classify(ctx, batch[:middle], channels, requests_left)
        second, failed_b = await _classify(ctx, batch[middle:], channels, requests_left)
        return {**first, **second}, failed_a | failed_b


async def _request(ctx, batch: list[Pending], channels: dict[int, sqlite3.Row]) -> dict[str, dict[int, int]]:
    used =sorted({channel_id for entry in batch for channel_id in entry.channels})
    payload = {
        "CHANNELS": [
            {"id": f"C{channel_id}", "criteria": channels[channel_id]["criteria_norm"] or channels[channel_id]["title"]}
            for channel_id in used
        ],
        "ITEMS": [_item_payload(ctx, entry) for entry in batch],
    }
    result = await ctx.llm.generate(PURPOSE, MATCH_SYSTEM, json.dumps(payload, ensure_ascii=False), MatchBatch)
    allowed = {f"S{entry.story_id}": {f"C{c}": c for c in entry.channels} for entry in batch}
    answers: dict[str, dict[int, int]] = {}
    for item in result.items:
        if item.id not in allowed or item.id in answers:
            continue  # uydurma ya da tekrar eden kimlik
        answers[item.id] = {
            allowed[item.id][match.channel]: max(1, min(10, match.score))
            for match in item.matches
            if match.channel in allowed[item.id]  # aday olmayan kanal yok sayılır
        }
    return answers


def _item_payload(ctx, entry: Pending) -> dict:
    from ..stories import primary_item

    item = primary_item(ctx.conn, entry.story_id, ctx.app)
    source = ctx.app.source(item["source_id"]) if item else None
    story = ctx.conn.execute("SELECT title_en FROM stories WHERE id = ?", (entry.story_id,)).fetchone()
    return {
        "id": f"S{entry.story_id}",
        "source": source.name if source else (item["source_id"] if item else ""),
        "title": story["title_en"],
        "snippet": truncate(strip_html(item["snippet"] or ""), SNIPPET_CHARS) if item else "",
        "candidates": [f"C{channel_id}" for channel_id in entry.channels],
    }


def _apply(
    conn: sqlite3.Connection, batch: list[Pending], results: dict[str, dict[int, int]], failed: set[int], now: datetime
) -> int:
    decided = 0
    with tx(conn):
        for entry in batch:
            if entry.story_id in failed:
                for channel_id in entry.channels:
                    decide(conn, channel_id, entry.story_id, matched=False, by="error", now=now)
                continue
            answer = results.get(f"S{entry.story_id}")
            if answer is None:
                continue  # model bu hikâyeyi atladı; sonraki döngüde yeniden sorulur
            for channel_id in entry.channels:
                score = answer.get(channel_id)
                decide(conn, channel_id, entry.story_id, matched=score is not None, by="llm", now=now, score=score)
                decided += 1
    return decided


def _rule_fallback(conn: sqlite3.Connection, pending: dict[int, Pending], now: datetime) -> int:
    """Model uzun süre kullanılamazsa kapıdan geçen çiftler kuralla kabul edilir."""
    accepted = 0
    with tx(conn):
        for entry in pending.values():
            if now - entry.seen_at < timedelta(hours=RULE_FALLBACK_HOURS):
                continue
            for channel_id in entry.channels:
                decide(conn, channel_id, entry.story_id, matched=True, by="rule", now=now)
                accepted += 1
    return accepted
