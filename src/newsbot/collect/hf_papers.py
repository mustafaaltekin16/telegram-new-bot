"""Hugging Face günlük makaleler adaptörü (ham arXiv feed'i yerine seçilmiş liste)."""

from __future__ import annotations

import json
from datetime import datetime

import httpx

from ..clock import UTC
from ..config import SourceConfig
from ..normalize import strip_html
from .base import FetchError, FetchResult, RawItem, SourceState, fetch_bytes


async def fetch(source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime) -> FetchResult:
    _status, body, _headers = await fetch_bytes(http, source.url)
    try:
        entries = json.loads(body)
    except ValueError as exc:
        raise FetchError("HF yanıtı JSON değil") from exc
    if not isinstance(entries, list):
        raise FetchError("HF yanıtı beklenen liste biçiminde değil")

    items = []
    for entry in entries:
        item = _to_item(entry)
        # Eşiğin altındaki makaleler saklanmaz; oy alıp eşiği geçtiklerinde sonraki çekimde girerler.
        if item is not None and item.metrics["upvotes"] >= source.min_upvotes:
            items.append(item)
    return FetchResult(items=items)


def _to_item(entry: dict) -> RawItem | None:
    paper = entry.get("paper") if isinstance(entry, dict) else None
    if not isinstance(paper, dict):
        return None
    paper_id = str(paper.get("id") or "")
    title = strip_html(paper.get("title") or entry.get("title"))
    if not paper_id or not title:
        return None

    abstract = strip_html(paper.get("summary") or entry.get("summary"))
    ai_summary = strip_html(paper.get("ai_summary"))
    return RawItem(
        external_id=paper_id,
        url=f"https://huggingface.co/papers/{paper_id}",
        title=title,
        snippet=(ai_summary or abstract)[:1000],
        body_text=abstract[:6000] or None,
        published_at=_parse_date(paper.get("submittedOnDailyAt") or entry.get("publishedAt") or paper.get("publishedAt")),
        metrics={"upvotes": int(paper.get("upvotes") or 0), "comments": int(entry.get("numComments") or 0)},
    )


def _parse_date(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
