"""Kaynak adaptörleri."""

from __future__ import annotations

from datetime import datetime

import httpx

from ..config import SourceConfig
from . import cisa_kev, feed, github_advisories, hf_papers, hn_algolia, page, telegram_channel
from .base import FetchError, FetchResult, RawItem, SourceState, make_http_client

__all__ = ["FetchError", "FetchResult", "RawItem", "SourceState", "fetch_source", "make_http_client"]

_ADAPTERS = {
    "feed": feed.fetch,
    "hn_algolia": hn_algolia.fetch,
    "hf_papers": hf_papers.fetch,
    "cisa_kev": cisa_kev.fetch,
    "github_advisories": github_advisories.fetch,
    "telegram_channel": telegram_channel.fetch,
    "page": page.fetch,
}


async def fetch_source(
    source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime
) -> FetchResult:
    return await _ADAPTERS[source.kind](source, state, http, now)
