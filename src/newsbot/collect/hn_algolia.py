"""Hacker News (Algolia arama API'si) adaptörü.

İki kip: `queries` verilmişse her sorgu için arama yapılır; verilmemişse konu ayrımı olmadan
yüksek puan almış hikâyeler ("ana sayfa") çekilir.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx

from ..clock import UTC
from ..config import SourceConfig
from ..normalize import strip_html
from .base import FetchError, FetchResult, RawItem, SourceState, fetch_bytes

LOOKBACK_HOURS = 72
HITS_PER_PAGE = 50


async def fetch(source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime) -> FetchResult:
    since = int((now - timedelta(hours=LOOKBACK_HOURS)).timestamp())
    by_id: dict[str, RawItem] = {}
    for query in source.queries or [None]:
        params = {
            "tags": "story",
            "numericFilters": f"points>{source.min_points},created_at_i>{since}",
            "hitsPerPage": HITS_PER_PAGE,
        }
        if query is not None:
            params["query"] = query
        _status, body, _headers = await fetch_bytes(http, source.url, params=params)
        try:
            hits = json.loads(body).get("hits", [])
        except (ValueError, AttributeError) as exc:
            raise FetchError("HN yanıtı JSON değil") from exc
        for hit in hits:
            item = _to_item(hit)
            if item is not None:
                by_id[item.external_id] = item
    return FetchResult(items=list(by_id.values()))


def _to_item(hit: dict) -> RawItem | None:
    object_id = str(hit.get("objectID") or "")
    title = strip_html(hit.get("title"))
    if not object_id or not title:
        return None
    discussion_url = f"https://news.ycombinator.com/item?id={object_id}"
    created = hit.get("created_at_i")
    return RawItem(
        external_id=object_id,
        url=(hit.get("url") or discussion_url).strip(),
        title=title,
        snippet=strip_html(hit.get("story_text"))[:1000],
        published_at=datetime.fromtimestamp(created, tz=UTC) if isinstance(created, int) else None,
        discussion_url=discussion_url,
        metrics={"points": hit.get("points") or 0, "comments": hit.get("num_comments") or 0},
    )
