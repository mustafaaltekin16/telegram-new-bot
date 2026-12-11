"""Ajan kurma: site keşfi, kalıbın derlenmesi ve önizleme, ajanın kaydı.

Akış: kullanıcı site adresini verir (keşif işi) -> ne istediğini yazar (önizleme işi; tek yapay zeka
çağrısı kalıbı sadeleştirir, ön kapı kelimelerini çıkarır ve son haberleri değerlendirir) -> kaydeder
(yapay zekasız). Aynı siteyi kaç kullanıcı eklerse eklesin kaynak tektir ve bir kez çekilir.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from urllib.parse import urlsplit

from ..clock import to_iso
from ..collect import SourceState, fetch_source
from ..config import SourceConfig
from ..extract import is_public_http_url
from ..llm.client import LLMError, LLMUnavailable
from ..llm.matcher import COMPILE_SYSTEM, AgentCompile
from ..managed_sources import SourceError, discover_feed
from ..normalize import canonical_url, fold_tr, strip_html, term_matches, truncate, url_host
from .channels import clean_criteria, clean_keywords, unique_slug
from .jobs import JobError

PREVIEW_ENTRIES = 15
SNIPPET_CHARS = 280
MIN_CRITERIA_CHARS = 8
MAX_CRITERIA_CHARS = 500
AGENT_EVAL_MINUTES = 120  # kişisel ajanlar 2 saatte bir değerlendirilir (şablonlar 30 dakikada)
USER_SOURCE_DEFAULTS = {"tier": 2, "max_score": 10, "daily_cap": 60, "poll_minutes": 30, "trusted": False}
_TURKISH_CHARS = re.compile(r"[çğışöüÇĞİŞÖÜ]")


def normalize_input_url(raw: str) -> str:
    url = raw.strip()
    if not url:
        raise JobError("Bir site adresi yazın.")
    if not urlsplit(url).scheme:
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or "." not in parts.hostname:
        raise JobError("Bu bir site adresine benzemiyor. Örnek: webrazzi.com")
    return url


def guess_lang(titles: list[str]) -> str:
    if not titles:
        return "en"
    turkish = sum(bool(_TURKISH_CHARS.search(title)) for title in titles)
    return "tr" if turkish / len(titles) >= 0.3 else "en"


async def run_discover(ctx, payload: dict) -> dict:
    """Sitenin nasıl izleneceğini bulur ve son haberlerini döner."""
    url = normalize_input_url(payload.get("url", ""))
    if not await is_public_http_url(url):
        raise JobError("Bu adrese ulaşılamadı. Adresi kontrol edip yeniden deneyin.")
    try:
        feed = await discover_feed(ctx.http, url)
    except SourceError as exc:
        message = str(exc)
        if message.startswith(("Adres çekilemedi", "Adres geçersiz", "Kanal okunamadı")):
            raise JobError("Bu adrese ulaşılamadı. Adresi kontrol edip yeniden deneyin.") from exc
        raise JobError(message) from exc

    probe = SourceConfig(id="preview", name=feed.title, kind=feed.kind, url=feed.url, group="preview", trusted=False)
    try:
        result = await fetch_source(probe, SourceState(), ctx.http, ctx.clock.now())
    except Exception as exc:  # adaptör hatası kullanıcıya teknik ayrıntıyla gösterilmez
        raise JobError("Sitenin haberleri okunamadı. Biraz sonra yeniden deneyin.") from exc
    entries = [
        {
            "id": f"E{index}",
            "title": truncate(raw.title, 200),
            "url": raw.url,
            "snippet": truncate(strip_html(raw.snippet or ""), SNIPPET_CHARS),
        }
        for index, raw in enumerate(result.items[:PREVIEW_ENTRIES], start=1)
        if raw.title and raw.url
    ]
    if not entries:
        raise JobError("Bu sitede okunabilen haber bulamadım. Sitenin haber listesi sayfasını deneyin.")
    return {
        "feed": {"url": feed.url, "title": feed.title[:80] or url_host(feed.url), "kind": feed.kind},
        "site": url_host(url),
        "lang": guess_lang([entry["title"] for entry in entries]),
        "entries": entries,
    }


async def run_preview(ctx, payload: dict) -> dict:
    """Kalıbı derler (sade hali + ön kapı kelimeleri) ve son haberlerde hangilerinin geleceğini gösterir."""
    criteria = " ".join(str(payload.get("criteria", "")).split())
    discovery = payload["discovery"]
    if len(criteria) < MIN_CRITERIA_CHARS:
        raise JobError("Ne tür haberler istediğinizi biraz daha açık yazın.")
    if ctx.llm is None:
        raise JobError("Önizleme şu anda yapılamıyor. Biraz sonra yeniden deneyin.")
    request = {
        "SITE": discovery["feed"]["title"],
        "CRITERIA": criteria[:MAX_CRITERIA_CHARS],
        "ITEMS": [{"id": e["id"], "title": e["title"], "snippet": e["snippet"]} for e in discovery["entries"]],
    }
    try:
        compiled = await ctx.llm.generate("agent", COMPILE_SYSTEM, json.dumps(request, ensure_ascii=False), AgentCompile)
    except LLMUnavailable as exc:
        raise _Retry() from exc
    except LLMError as exc:
        raise JobError("Önizleme hazırlanamadı. Tarifi biraz değiştirip yeniden deneyin.") from exc
    if not compiled.valid:
        raise JobError(compiled.problem.strip()[:300] or "Hangi konudaki haberleri istediğinizi yazın.")

    keywords = clean_keywords(compiled.keywords)
    decisions = {decision.id: decision.match for decision in compiled.decisions}
    entries = []
    missed_by_gate = 0
    for entry in discovery["entries"]:
        matched = decisions.get(entry["id"], False)
        gate_ok = not keywords or any(
            term_matches(word, fold_tr(entry["title"] + " " + entry["snippet"])) for word in keywords
        )
        missed_by_gate += int(matched and not gate_ok)
        entries.append({**entry, "match": matched})
    # Kelimeler, modelin seçtiği bir haberi bile kaçırıyorsa ön kapı kapatılır: kaçırmaktansa
    # her haberi değerlendirmek daha iyi.
    gate_mode = "keywords" if keywords and not missed_by_gate else "none"
    return {
        "criteria_text": criteria[:MAX_CRITERIA_CHARS],
        "criteria_norm": clean_criteria(compiled.criteria_norm) or clean_criteria(criteria),
        "keywords": keywords,
        "gate_mode": gate_mode,
        "entries": entries,
        "matched": sum(entry["match"] for entry in entries),
        "discovery": {key: discovery[key] for key in ("feed", "site", "lang")},
    }


class _Retry(Exception):
    """Yapay zeka şu an kullanılamıyor; iş kuyrukta kalır ve sonra yeniden denenir."""


def get_or_create_source(
    conn: sqlite3.Connection, existing: list[SourceConfig], feed: dict, lang: str, user_id: int | None, now: datetime
) -> str:
    """Kaynağın kimliği. Aynı adres (kanonik biçimiyle) zaten varsa onu döner. Çağıran tx açmış olmalı."""
    key = canonical_url(feed["url"])
    for source in existing:
        if canonical_url(source.url) == key:
            return source.id
    row = conn.execute("SELECT source_id FROM source_settings WHERE url_key = ?", (key,)).fetchone()
    if row is not None:
        return row["source_id"]
    host = url_host(feed["url"]) or "kaynak"
    slug = re.sub(r"[^a-z0-9]+", "_", fold_tr(host))[:36].strip("_") or "kaynak"
    taken = {source.id for source in existing} | {
        r[0] for r in conn.execute("SELECT source_id FROM source_settings")
    }
    source_id = next(c for n in range(1, 10000) if (c := f"u_{slug}" + ("" if n == 1 else f"_{n}")) not in taken)
    source = SourceConfig(
        id=source_id, name=feed["title"][:60] or host, kind=feed["kind"], url=feed["url"], group=slug, lang=lang,
        **USER_SOURCE_DEFAULTS,
    )
    conn.execute(
        "INSERT INTO source_settings (source_id, enabled, config_json, updated_by, updated_at, url_key, origin, "
        "created_by_user) VALUES (?, 1, ?, NULL, ?, ?, 'user', ?)",
        (source.id, source.model_dump_json(), to_iso(now), key, user_id),
    )
    return source.id


def create_agent(
    conn: sqlite3.Connection,
    existing: list[SourceConfig],
    preview: dict,
    *,
    title: str,
    account_id: int,
    user_id: int,
    now: datetime,
) -> sqlite3.Row:
    """Önizlemesi yapılmış ajanı kaydeder ve kullanıcıyı abone eder. Çağıran tx açmış olmalı."""
    discovery = preview["discovery"]
    source_id = get_or_create_source(conn, existing, discovery["feed"], discovery["lang"], user_id, now)
    title = " ".join(title.split())[:80] or discovery["feed"]["title"]
    now_iso = to_iso(now)
    channel_id = conn.execute(
        "INSERT INTO channels (slug, account_id, title, description, category, criteria_text, criteria_norm, "
        "keywords_json, gate_mode, visibility, status, eval_minutes, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?, 'private', 'active', ?, ?, ?)",
        (
            unique_slug(conn, title), account_id, title, discovery["site"], preview["criteria_text"],
            preview["criteria_norm"], json.dumps(preview["keywords"], ensure_ascii=False), preview["gate_mode"],
            AGENT_EVAL_MINUTES, now_iso, now_iso,
        ),
    ).lastrowid
    conn.execute("INSERT INTO channel_sources (channel_id, source_id) VALUES (?, ?)", (channel_id, source_id))
    conn.execute(
        "INSERT OR IGNORE INTO subscriptions (user_id, channel_id, created_at) VALUES (?, ?, ?)",
        (user_id, channel_id, now_iso),
    )
    return conn.execute("SELECT * FROM channels WHERE id = ?", (channel_id,)).fetchone()


HANDLERS = {"discover": run_discover, "preview": run_preview}
RETRY = _Retry
