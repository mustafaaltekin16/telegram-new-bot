"""CISA "aktif olarak sömürülen açıklar" (KEV) kataloğu adaptörü.

Katalog tek bir JSON dosyasıdır ve tüm geçmişi içerir; yalnızca son günlerde eklenen kayıtlar
habere çevrilir. Kayıtlar günlük toplu habere girer (kaynak `mode: rollup` olmalıdır).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx

from ..clock import UTC
from ..config import SourceConfig
from ..normalize import strip_html
from .base import FetchError, FetchResult, RawItem, SourceState, fetch_bytes

DETAIL_URL = "https://nvd.nist.gov/vuln/detail/{cve}"


async def fetch(source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime) -> FetchResult:
    status, body, headers = await fetch_bytes(http, source.url, etag=state.etag, last_modified=state.last_modified)
    if status == 304:
        return FetchResult(items=[], etag=state.etag, last_modified=state.last_modified, not_modified=True)
    try:
        entries = json.loads(body)["vulnerabilities"]
    except (ValueError, KeyError, TypeError) as exc:
        raise FetchError("KEV yanıtı beklenen biçimde değil") from exc
    if not isinstance(entries, list):
        raise FetchError("KEV yanıtı beklenen biçimde değil")

    since = now - timedelta(days=source.lookback_days)
    items = [item for entry in entries if (item := _to_item(entry)) is not None and item.published_at >= since]
    return FetchResult(items=items, etag=headers.get("etag"), last_modified=headers.get("last-modified"))


def _to_item(entry: object) -> RawItem | None:
    if not isinstance(entry, dict):
        return None
    cve = str(entry.get("cveID") or "").strip()
    added = _parse_day(entry.get("dateAdded"))
    if not cve.startswith("CVE-") or added is None:
        return None
    product = " ".join(strip_html(entry.get(key)) for key in ("vendorProject", "product")).strip()
    name = strip_html(entry.get("vulnerabilityName"))
    description = strip_html(entry.get("shortDescription"))
    action = strip_html(entry.get("requiredAction"))
    ransomware = str(entry.get("knownRansomwareCampaignUse") or "").lower() == "known"
    notes = [description, f"Required action: {action}" if action else "", "Used in ransomware campaigns." if ransomware else ""]
    text = " ".join(note for note in notes if note)
    return RawItem(
        external_id=cve,
        url=DETAIL_URL.format(cve=cve),
        title=f"{cve}: {name or product or 'actively exploited vulnerability'}"[:300],
        snippet=text[:1000],
        body_text=text[:2000] or None,
        published_at=added,
        metrics={"ransomware": 1} if ransomware else {},
    )


def _parse_day(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        return None
