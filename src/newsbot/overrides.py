"""Telegram'dan değiştirilen ayarlar.

Yapılandırma dosyalarındaki (scoring.yaml, sections.yaml) değerler temeldir; kurucunun Telegram'dan
yaptığı değişiklikler veritabanında durur ve bunların üstüne uygulanır. Yalnızca aşağıda listelenen
ayarlar, belirtilen aralıkta değiştirilebilir; "varsayılana dön" dosyadaki değere geri getirir.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import ValidationError

from .clock import to_iso
from .config import AppConfig, ScoringConfig
from .observability import get_logger

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

GROUPS = {
    "flow": "Akış ve görünüm",
    "headline": "Manşet duyuruları",
    "digest": "Özet ve uzun okuma",
    "shares": "Üyeler",
    "sections": "Bölümler",
}


@dataclass(frozen=True)
class Knob:
    key: str
    label: str
    group: str
    kind: str = "int"  # int | bool | time
    lo: int = 0
    hi: int = 100
    step: int = 1
    help: str = ""


_KNOBS = [
    Knob("flow_burst", "Anlık akış payı", "flow", hi=150, step=10,
         help="Haberlerin beklemeden işlenebilmesi için LLM bütçesinden öne çekilebilen istek sayısı. 0 = biriktir."),
    Knob("post_images", "Haber görselleri", "flow", kind="bool", help="Haberin kapak görseli gönderinin üstünde gösterilir."),
    Knob("post_buttons", "Gönderi altı düğmeler", "flow", kind="bool", help="Kaynak ve tartışma linkleri düğme olur."),
    Knob("follow_buttons", "Takip düğmesi", "flow", kind="bool",
         help="Gönderinin altında '#etiket takip et' düğmesi; dokunan üyenin asistanı açılır ve takip eklenir."),
    Knob("clean_service_messages", "Grup bildirimlerini sil", "flow", kind="bool",
         help="Katılım, ayrılma, sabitleme ve konu düzenleme bildirimleri anında silinir."),
    Knob("group_hint_cleanup_minutes", "Grup komut yanıtı ömrü (dk)", "flow", lo=1, hi=1440, step=15,
         help="Grupta yazılan komuta verilen 'asistanda yapalım' yanıtı ve komut bu süre sonra silinir."),
    Knob("post_cap_bypass_score", "Sınırı aşan puan", "flow", lo=7, hi=10,
         help="Bölümün günlük sınırı dolsa da bu puan ve üzeri paylaşılır."),
    Knob("instant_threshold", "Duyuru eşiği", "headline", lo=7, hi=10, help="Manşet duyurusu için en düşük puan."),
    Knob("instant_daily_cap", "Günlük duyuru sınırı", "headline", lo=0, hi=10),
    Knob("instant_cooldown_minutes", "Duyurular arası süre (dk)", "headline", lo=0, hi=240, step=10),
    Knob("quiet_start", "Sessiz saat başlangıcı", "headline", kind="time", help="Bu saatten sonra duyurular bildirimsiz gider."),
    Knob("quiet_end", "Sessiz saat bitişi", "headline", kind="time"),
    Knob("digest_hour", "Günün Özeti saati", "digest", lo=0, hi=23),
    Knob("digest_size", "Özetteki haber sayısı", "digest", lo=3, hi=20),
    Knob("digest_cover", "Özet kapağı", "digest", kind="bool", help="Özetler, günün ilk haberini taşıyan bir kapak görseliyle gider."),
    Knob("weekly_digest", "Haftanın Özeti", "digest", kind="bool", help="Haftada bir, haftanın öne çıkanları ve 'haftanın haberi' anketi."),
    Knob("weekly_weekday", "Haftalık özet günü (0 = Pzt … 6 = Paz)", "digest", lo=0, hi=6),
    Knob("weekly_hour", "Haftalık özet saati", "digest", lo=0, hi=23),
    Knob("weekly_poll", "Haftanın haberi anketi", "digest", kind="bool"),
    Knob("longread_daily_cap", "Günlük uzun okuma", "digest", lo=0, hi=15),
    Knob("longread_min_score", "Uzun okuma eşiği", "digest", lo=6, hi=10),
    Knob("longread_native", "Uzun okuma Telegram içinde", "digest", kind="bool",
         help="Açık: yazı bota özelden açılır, grubun dışına çıkmaz. Kapalı: (anahtar varsa) herkese açık Telegraph sayfası."),
    Knob("longread_inline", "Uzun okuma grupta açılsın", "digest", kind="bool",
         help="Deneysel: yazı grupta, yalnızca düğmeye basana görünen bir mesaj olarak açılır; olmazsa bota özelden açılır."),
    Knob("longread_in_post", "Uzun okuma gönderinin içinde", "digest", kind="bool",
         help="Yazı, gönderide detayın altında ikinci bir açılır kutu olur; düğme gerekmez."),
    Knob("share_daily_cap_per_user", "Üye başına günlük yorum", "shares", lo=0, hi=20),
    Knob("share_daily_cap", "Toplam günlük yorum", "shares", lo=0, hi=80, step=5),
    Knob("digest_shares", "Özetteki paylaşım sayısı", "shares", lo=0, hi=10),
    Knob("share_autopublish", "Linkler'e otomatik koy", "shares", kind="bool",
         help="Asistana gönderilen linkin kartı Linkler'e kendiliğinden konur. Kapalı: üye 'Grupta paylaş' ile paylaşır."),
    Knob("share_undo_hours", "Geri alma süresi (saat)", "shares", lo=1, hi=72),
    Knob("welcome_members", "Yeni üyeyi karşıla", "shares", kind="bool", help="Gruba katılana Sohbet konusunda kısa bir karşılama yazılır."),
    Knob("follow_max_terms", "Üye başına takip sayısı", "shares", lo=0, hi=30),
    Knob("follow_daily_cap", "Üye başına günlük takip bildirimi", "shares", lo=0, hi=60, step=5),
]
SECTION_FIELDS = {"min_score": ("eşik", 1, 10), "daily_cap": ("günlük sınır", 1, 20)}


def knobs(app: AppConfig) -> list[Knob]:
    result = list(_KNOBS)
    for section in app.sections:
        for field, (label, lo, hi) in SECTION_FIELDS.items():
            result.append(Knob(f"section.{section.id}.{field}", f"{section.label}: {label}", "sections", lo=lo, hi=hi))
    return result


def knob(app: AppConfig, key: str) -> Knob | None:
    return next((item for item in knobs(app) if item.key == key), None)


def value_of(app: AppConfig, key: str):
    if key.startswith("section."):
        _prefix, section_id, field = key.split(".", 2)
        return getattr(app.section(section_id), field)
    return getattr(app.scoring, key)


def show(item: Knob, value) -> str:
    if item.kind == "bool":
        return "açık" if value else "kapalı"
    return str(value)


def stepped(item: Knob, value, direction: int):
    """Düğmeyle bir adım değiştirilmiş değer (aralığın dışına çıkmaz)."""
    if item.kind == "bool":
        return not value
    if item.kind == "time":
        hours, minutes = (int(part) for part in str(value).split(":"))
        total = (hours * 60 + minutes + direction * 30) % (24 * 60)
        return f"{total // 60:02d}:{total % 60:02d}"
    return max(item.lo, min(item.hi, int(value) + direction * item.step))


def overridden(conn: sqlite3.Connection) -> set[str]:
    return {row["key"] for row in conn.execute("SELECT key FROM setting_overrides")}


def set_value(conn: sqlite3.Connection, key: str, value, actor: int | None, now: datetime) -> None:
    conn.execute(
        "INSERT INTO setting_overrides (key, value_json, updated_by, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_by = excluded.updated_by, "
        "updated_at = excluded.updated_at",
        (key, json.dumps(value), actor, to_iso(now)),
    )


def reset(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM setting_overrides WHERE key = ?", (key,))


def apply(ctx: Context) -> None:
    """Veritabanındaki değişiklikleri dosyadaki ayarların üstüne uygular."""
    if ctx.base_scoring is None:
        ctx.base_scoring, ctx.base_sections = ctx.app.scoring, list(ctx.app.sections)
    stored = {row["key"]: json.loads(row["value_json"]) for row in ctx.conn.execute("SELECT * FROM setting_overrides")}
    allowed = {item.key for item in _KNOBS}
    updates = {key: value for key, value in stored.items() if key in allowed}
    try:
        scoring = ScoringConfig.model_validate({**ctx.base_scoring.model_dump(), **updates})
    except ValidationError:
        log.warning("setting overrides ignored", _event="settings.invalid_overrides", keys=sorted(updates))
        scoring = ctx.base_scoring
    sections = []
    for section in ctx.base_sections:
        changes = {
            field: stored[key] for field in SECTION_FIELDS if (key := f"section.{section.id}.{field}") in stored
        }
        sections.append(section.model_copy(update=changes) if changes else section)
    ctx.app.scoring, ctx.app.sections = scoring, sections
