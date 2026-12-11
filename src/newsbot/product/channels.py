"""Kanallar: admin şablonları (sahipsiz, herkese açık) ve hesapların ajanları.

Bir kanal, kaynak kümesi + düz cümleyle yazılmış bir kalıptır. Kanala hangi hikâyenin gireceğine
eşleştirme aşaması karar verir (`matching`).
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ..clock import to_iso
from ..config import AppConfig
from ..normalize import fold_tr

CRITERIA_CHARS = 500  # modele giden kalıbın uzunluk sınırı
KEYWORD_CHARS = 40
MAX_KEYWORDS = 25
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


class TemplateSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,48}$")
    title: str
    description: str = ""
    category: str | None = None
    criteria: str
    keywords: list[str] = []
    sources: list[str] = []
    source_hints: list[str] = []


def load_templates(config_dir: Path) -> list[TemplateSpec]:
    path = config_dir / "web" / "channels.yaml"
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    templates = [TemplateSpec(**entry) for entry in raw.get("templates", [])]
    slugs = [template.slug for template in templates]
    if len(set(slugs)) != len(slugs):
        raise ValueError("channels.yaml: tekrarlanan slug")
    return templates


def template_sources(template: TemplateSpec, app: AppConfig) -> list[str]:
    known = {source.id for source in app.sources}
    unknown = [source_id for source_id in template.sources if source_id not in known]
    if unknown:
        raise ValueError(f"{template.slug}: bilinmeyen kaynaklar {unknown}")
    hinted = [source.id for source in app.sources if source.section_hint in template.source_hints]
    return list(dict.fromkeys(template.sources + hinted))


def seed_templates(conn: sqlite3.Connection, app: AppConfig, templates: list[TemplateSpec], now: datetime) -> dict:
    """Şablonları veritabanına uygular: yoksa ekler, varsa tanımını ve kaynaklarını günceller.
    Dosyadan kaldırılan şablon silinmez (abonelikleri kaybolmasın); yönetim panelinden kapatılır."""
    created = updated = 0
    now_iso = to_iso(now)
    for order, template in enumerate(templates):
        sources = template_sources(template, app)
        values = (
            template.title, " ".join(template.description.split()), template.category,
            " ".join(template.criteria.split()), clean_criteria(template.criteria),
            json.dumps(clean_keywords(template.keywords), ensure_ascii=False),
            "keywords" if template.keywords else "none", order, now_iso,
        )
        row = conn.execute("SELECT id, account_id FROM channels WHERE slug = ?", (template.slug,)).fetchone()
        if row is not None and row["account_id"] is not None:
            raise ValueError(f"{template.slug}: bu adres bir kullanıcı ajanına ait")
        if row is None:
            channel_id = conn.execute(
                "INSERT INTO channels (title, description, category, criteria_text, criteria_norm, keywords_json, "
                "gate_mode, sort_order, updated_at, slug, account_id, visibility, eval_minutes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'public', 30, ?)",
                (*values, template.slug, now_iso),
            ).lastrowid
            created += 1
        else:
            channel_id = row["id"]
            conn.execute(
                "UPDATE channels SET title = ?, description = ?, category = ?, criteria_text = ?, criteria_norm = ?, "
                "keywords_json = ?, gate_mode = ?, sort_order = ?, updated_at = ? WHERE id = ?",
                (*values, channel_id),
            )
            updated += 1
        set_channel_sources(conn, channel_id, sources)
    return {"templates_created": created, "templates_updated": updated}


def set_channel_sources(conn: sqlite3.Connection, channel_id: int, source_ids: list[str]) -> None:
    conn.execute("DELETE FROM channel_sources WHERE channel_id = ?", (channel_id,))
    conn.executemany(
        "INSERT INTO channel_sources (channel_id, source_id) VALUES (?, ?)", [(channel_id, s) for s in source_ids]
    )


def clean_criteria(text: str) -> str:
    """Modele giden kalıp: kontrol karakterleri ve fazla boşluk atılır, uzunluk sınırlanır."""
    return " ".join(_CONTROL_RE.sub(" ", text).split())[:CRITERIA_CHARS]


def clean_keywords(words: list[str]) -> list[str]:
    """Ön kapı kelimeleri sadeleştirilmiş (fold_tr) ve tekrarsız saklanır."""
    cleaned: list[str] = []
    for word in words:
        folded = " ".join(fold_tr(_CONTROL_RE.sub(" ", word)).replace("#", " ").split())[:KEYWORD_CHARS]
        if len(folded) >= 2 and any(char.isalnum() for char in folded) and folded not in cleaned:
            cleaned.append(folded)
    return cleaned[:MAX_KEYWORDS]


def slugify(text: str) -> str:
    folded = fold_tr(text)
    folded = "".join(char for char in unicodedata.normalize("NFKD", folded) if not unicodedata.combining(char))
    return _SLUG_RE.sub("-", folded).strip("-")[:40] or "kanal"


def unique_slug(conn: sqlite3.Connection, base: str) -> str:
    base = slugify(base)
    for n in range(1, 1000):
        candidate = base if n == 1 else f"{base}-{n}"
        if not conn.execute("SELECT 1 FROM channels WHERE slug = ?", (candidate,)).fetchone():
            return candidate
    raise ValueError("uygun adres bulunamadı")


def channel_by_slug(conn: sqlite3.Connection, slug: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM channels WHERE slug = ?", (slug,)).fetchone()


def channel_sources(conn: sqlite3.Connection, channel_id: int) -> list[str]:
    return [row[0] for row in conn.execute("SELECT source_id FROM channel_sources WHERE channel_id = ?", (channel_id,))]


def is_visible(channel: sqlite3.Row, account_ids: set[int]) -> bool:
    """Herkese açık kanalı herkes, özel kanalı yalnızca sahibi hesabın üyeleri görür."""
    return channel["visibility"] == "public" or channel["account_id"] in account_ids
