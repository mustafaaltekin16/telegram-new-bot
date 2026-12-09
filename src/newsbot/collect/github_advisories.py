"""GitHub Advisory Database adaptörü: incelenmiş, kritik paket açıkları (npm, pip, maven, go, nuget...).

Kimlik doğrulamasız API kullanılır (saatte 60 istek sınırı; kaynak saatte bir çekilir). Kayıtlar
günlük toplu habere girer (kaynak `mode: rollup` olmalıdır).
"""

from __future__ import annotations

import json
from datetime import datetime

import httpx

from ..clock import UTC
from ..config import SourceConfig
from ..normalize import strip_html
from .base import FetchError, FetchResult, RawItem, SourceState, fetch_bytes

MAX_PACKAGES_IN_TITLE = 3


async def fetch(source: SourceConfig, state: SourceState, http: httpx.AsyncClient, now: datetime) -> FetchResult:
    status, body, headers = await fetch_bytes(http, source.url, etag=state.etag, last_modified=state.last_modified)
    if status == 304:
        return FetchResult(items=[], etag=state.etag, last_modified=state.last_modified, not_modified=True)
    try:
        entries = json.loads(body)
    except ValueError as exc:
        raise FetchError("GitHub yanıtı JSON değil") from exc
    if not isinstance(entries, list):
        raise FetchError("GitHub yanıtı beklenen liste biçiminde değil")

    wanted = {ecosystem.lower() for ecosystem in source.ecosystems}
    items = [item for entry in entries if (item := _to_item(entry, wanted)) is not None]
    return FetchResult(items=items, etag=headers.get("etag"), last_modified=headers.get("last-modified"))


def _to_item(entry: object, wanted: set[str]) -> RawItem | None:
    if not isinstance(entry, dict) or entry.get("withdrawn_at"):
        return None
    ghsa = str(entry.get("ghsa_id") or "").strip()
    url = str(entry.get("html_url") or "").strip()
    summary = strip_html(entry.get("summary"))
    if not ghsa or not url or not summary:
        return None

    packages: list[str] = []
    ecosystems: set[str] = set()
    for vulnerability in entry.get("vulnerabilities") or []:
        package = vulnerability.get("package") if isinstance(vulnerability, dict) else None
        if not isinstance(package, dict) or not package.get("name"):
            continue
        ecosystem = str(package.get("ecosystem") or "").lower()
        ecosystems.add(ecosystem)
        label = f"{ecosystem}: {package['name']}"
        if label not in packages:
            packages.append(label)
    # Ekosistem listesi verilmişse yalnızca o paket yöneticilerinin açıkları alınır.
    if wanted and not (ecosystems & wanted):
        return None

    shown = ", ".join(packages[:MAX_PACKAGES_IN_TITLE])
    cve = str(entry.get("cve_id") or "").strip()
    description = strip_html(entry.get("description"))
    lead = " ".join(part for part in (cve, f"Affected packages: {', '.join(packages)}." if packages else "") if part)
    return RawItem(
        external_id=ghsa,
        url=url,
        title=(f"{summary} ({shown})" if shown else summary)[:300],
        snippet=f"{lead} {description}".strip()[:1000],
        body_text=f"{lead} {description}".strip()[:2000] or None,
        published_at=_parse_date(entry.get("published_at")),
    )


def _parse_date(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
