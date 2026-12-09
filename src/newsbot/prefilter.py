"""Yeni gelen haber için LLM'siz ön eleme kararı. Saf fonksiyonlar."""

from __future__ import annotations

import re
from datetime import datetime

from .config import ScoringConfig, SourceConfig
from .normalize import host_allowed, is_http_url


def initial_status(
    *,
    source: SourceConfig,
    url: str,
    title: str,
    published_at: datetime,
    now: datetime,
    cfg: ScoringConfig,
) -> str:
    """'filtered' | 'expired' | 'held_rollup' | 'pending_triage' döner.
    Tekrar (URL / başlık) kontrolü veritabanı gerektirdiği için burada yapılmaz."""
    if not is_http_url(url) or not host_allowed(url, source.allowed_link_hosts):
        return "filtered"
    age_hours = (now - published_at).total_seconds() / 3600
    if age_hours > cfg.max_item_age_hours:
        return "expired"
    if not keywords_pass(title, source):
        return "filtered"
    if source.mode == "rollup":
        return "held_rollup"
    return "pending_triage"


def keywords_pass(title: str, source: SourceConfig) -> bool:
    if any(re.search(pattern, title, re.IGNORECASE) for pattern in source.keywords_deny):
        return False
    if source.keywords_allow:
        return any(re.search(pattern, title, re.IGNORECASE) for pattern in source.keywords_allow)
    return True


def clamp_published(published_at: datetime | None, now: datetime) -> datetime:
    """Tarihi olmayan ya da gelecekte görünen haberler çekildiği an yayınlanmış sayılır."""
    if published_at is None or published_at > now:
        return now
    return published_at
