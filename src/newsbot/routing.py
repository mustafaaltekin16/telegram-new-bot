"""Hikâye durum makinesi: aday -> paylaşılacak (post_pending) -> paylaşıldı (posted) | arşiv.

Her seçilen hikâye kendi bölümüne tek bir gönderi olur. Önem, hedefi değiştirmez; yalnızca
hikâyeyi Manşet duyurusu için işaretler (`headline_at`). Puan, hikâye paylaşıldıktan sonra da
güncellenir: sonradan gelen ikinci bir kaynak duyuruyu tetikleyebilir ve özet güncel puanla sıralar.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, time

from .clock import local_day_start, to_iso
from .config import AppConfig, ScoringConfig
from .observability import get_logger
from .scoring import final_score, instant_gate
from .stories import score_inputs

log = get_logger(__name__)

DECIDABLE_STATUSES = ("candidate", "archived")  # yalnızca bu durumlardan geçiş yapılır
SELECTED_STATUSES = ("post_pending", "posted")
ARCHIVE_REVIVE_MAX_AGE_HOURS = 48
DEFAULT_MIN_SCORE = 6  # bölümü yapılandırmadan kaldırılmış hikâyeler için
DEFAULT_DAILY_CAP = 6


def route_story(conn: sqlite3.Connection, story_id: int, app: AppConfig, now: datetime) -> str | None:
    """Hikâyeyi yeniden puanlar, gerekiyorsa durumunu değiştirir ve Manşet için işaretler.
    Hikâyenin (yeni) durumunu döner; hikâye yoksa None."""
    story = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    if story is None:
        return None

    cfg = app.scoring
    inputs = score_inputs(conn, story_id, app, now)
    result = final_score(inputs, cfg)
    eligible, gate_reason = instant_gate(result.final, inputs, cfg)

    old_status = story["status"]
    new_status, decision = old_status, None
    if old_status in DECIDABLE_STATUSES:
        new_status, decision = _decide(conn, story, result.final, inputs.age_hours, app, now)

    now_iso = to_iso(now)
    selected_at = story["selected_at"]
    if new_status == "post_pending" and old_status != "post_pending":
        selected_at = now_iso

    headline_at = story["headline_at"]
    if eligible and headline_at is None and new_status in SELECTED_STATUSES:
        if headlines_today(conn, now, cfg) < cfg.instant_daily_cap:
            headline_at = now_iso
        else:
            gate_reason = "instant_daily_cap"

    breakdown = {**result.breakdown, "instant_gate": gate_reason}
    if decision:
        breakdown["decision"] = decision
    conn.execute(
        "UPDATE stories SET final_score = ?, score_breakdown = ?, source_groups = ?, status = ?, selected_at = ?, "
        "headline_at = ? WHERE id = ?",
        (result.final, json.dumps(breakdown), inputs.source_groups, new_status, selected_at, headline_at, story_id),
    )
    if new_status != old_status or headline_at != story["headline_at"]:
        log.info(
            "story routed",
            _event="story.routed",
            story_id=story_id,
            section=story["section"],
            old_status=old_status,
            new_status=new_status,
            final_score=result.final,
            llm_score=inputs.llm_score,
            source_groups=inputs.source_groups,
            instant_gate=gate_reason,
            decision=decision,
            headline=headline_at is not None,
        )
    return new_status


def _decide(
    conn: sqlite3.Connection, story: sqlite3.Row, final: int, age_hours: float, app: AppConfig, now: datetime
) -> tuple[str, str]:
    """Aday ya da arşivdeki hikâye paylaşılacak mı? (durum, gerekçe) döner."""
    if story["status"] == "archived":
        # Arşivden dönüş yalnızca hikâye tazeyse ve puanı yükseldiyse (ör. ikinci kaynak doğruladıysa).
        if age_hours > ARCHIVE_REVIVE_MAX_AGE_HOURS or final <= (story["final_score"] or 0):
            return "archived", "stays_archived"

    section = app.section(story["section"])
    min_score = section.min_score if section else DEFAULT_MIN_SCORE
    daily_cap = section.daily_cap if section else DEFAULT_DAILY_CAP
    if final < min_score:
        return "archived", "below_section_threshold"
    if final < app.scoring.post_cap_bypass_score and posts_today(conn, story["section"], now, app.scoring) >= daily_cap:
        return "archived", "section_daily_cap"
    return "post_pending", "selected"


def posts_today(conn: sqlite3.Connection, section: str | None, now: datetime, cfg: ScoringConfig) -> int:
    """Bugün bu bölüm için seçilmiş (paylaşılmış ya da paylaşılmayı bekleyen) hikâye sayısı."""
    day_start = to_iso(local_day_start(now, cfg.tz))
    return conn.execute(
        "SELECT COUNT(*) FROM stories WHERE section IS ? AND selected_at >= ? AND status IN ('post_pending', 'posted')",
        (section, day_start),
    ).fetchone()[0]


def headlines_today(conn: sqlite3.Connection, now: datetime, cfg: ScoringConfig) -> int:
    day_start = to_iso(local_day_start(now, cfg.tz))
    return conn.execute("SELECT COUNT(*) FROM stories WHERE headline_at >= ?", (day_start,)).fetchone()[0]


def in_quiet_hours(moment: datetime, cfg: ScoringConfig) -> bool:
    local = moment.astimezone(cfg.tz).time()
    start, end = time.fromisoformat(cfg.quiet_start), time.fromisoformat(cfg.quiet_end)
    if start <= end:
        return start <= local < end
    return local >= start or local < end
