"""Hikâyeler: aynı olayı anlatan haberlerin kümesi. Paylaşım birimi haber değil hikâyedir."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

from .clock import from_iso, to_iso
from .config import AppConfig, ScoringConfig
from .llm.schemas import TriageItem
from .normalize import distinctive_tokens, shares_distinctive_token, title_similarity
from .scoring import ScoreInputs


def find_story_by_title(
    conn: sqlite3.Connection, title_norm: str, now: datetime, cfg: ScoringConfig
) -> int | None:
    """Son günlerdeki hikâyelerde yeterince benzer başlık varsa id'sini döner (LLM'siz eşleme)."""
    since = to_iso(now - timedelta(days=cfg.story_window_days))
    best_id, best_score = None, 0.0
    for row in conn.execute("SELECT id, title_norm FROM stories WHERE last_seen_at >= ?", (since,)):
        score = title_similarity(title_norm, row["title_norm"])
        if score > best_score:
            best_id, best_score = row["id"], score
    return best_id if best_score >= cfg.title_match_threshold else None


def recent_stories(
    conn: sqlite3.Connection, now: datetime, cfg: ScoringConfig, batch_titles: list[str] | None = None
) -> list[sqlite3.Row]:
    """Modele "aynı hikâye mi?" diye sorulacak son hikâyeler.

    `batch_titles` (normalleştirilmiş başlıklar) verilirse yalnızca o haberlerden biriyle ayırt
    edici bir kelime paylaşan hikâyeler döner. Bu bir kayıp yaratmaz: `apply_triage` ortak kelimesi
    olmayan eşleştirmeyi zaten reddeder. Böylece sınırlı sayıdaki başlık, günde yüzlerce hikâye
    olsa da doğru adaylara harcanır. Paylaşılmış hikâyeler öne alınır."""
    since = to_iso(now - timedelta(days=cfg.story_window_days))
    rows = conn.execute(
        "SELECT id, title_en, title_norm, status FROM stories WHERE last_seen_at >= ? "
        "ORDER BY (status LIKE 'posted%') DESC, last_seen_at DESC, id DESC",
        (since,),
    ).fetchall()
    if batch_titles is not None:
        wanted: set[str] = set()
        for title in batch_titles:
            wanted |= distinctive_tokens(title)
        rows = [row for row in rows if distinctive_tokens(row["title_norm"]) & wanted]
    return rows[: cfg.recent_stories_in_prompt]


def score_inputs(conn: sqlite3.Connection, story_id: int, app: AppConfig, now: datetime) -> ScoreInputs:
    story = conn.execute("SELECT * FROM stories WHERE id = ?", (story_id,)).fetchone()
    members = conn.execute(
        "SELECT source_id, metrics, published_at FROM items WHERE story_id = ?", (story_id,)
    ).fetchall()

    groups: set[str] = set()
    hn_points = hf_upvotes = 0
    best_max_score = 0
    has_tier1 = False
    earliest = from_iso(story["first_seen_at"])
    for member in members:
        source = app.source(member["source_id"])
        groups.add(source.group if source else member["source_id"])
        best_max_score = max(best_max_score, source.max_score if source else 10)
        has_tier1 = has_tier1 or bool(source and source.tier == 1)
        metrics = json.loads(member["metrics"] or "{}")
        hn_points = max(hn_points, int(metrics.get("points") or 0))
        hf_upvotes = max(hf_upvotes, int(metrics.get("upvotes") or 0))
        if member["published_at"]:
            earliest = min(earliest, from_iso(member["published_at"]))

    return ScoreInputs(
        llm_score=story["llm_score"] or 1,
        event_type=story["event_type"] or "other",
        source_groups=max(len(groups), 1),
        hn_points=hn_points,
        hf_upvotes=hf_upvotes,
        best_max_score=best_max_score or 10,
        has_tier1=has_tier1,
        age_hours=(now - earliest).total_seconds() / 3600,
        no_instant=bool(story["no_instant"]),
    )


def apply_triage(
    conn: sqlite3.Connection,
    labeled_items: list[tuple[str, sqlite3.Row]],
    results: dict[str, TriageItem],
    recent: dict[str, sqlite3.Row],
    app: AppConfig,
    now: datetime,
) -> set[int]:
    """Triage sonuçlarını haberlere yazar, hikâyeleri oluşturur ya da günceller.
    Etkilenen hikâye id'lerini döner. Çağıran taraf işlemi (tx) açmış olmalıdır."""
    now_iso = to_iso(now)
    rows = dict(labeled_items)
    assignment: dict[str, tuple[str, int]] = {}  # etiket -> ("story", id) | ("group", sıra)
    groups: list[list[str]] = []

    for label, row in labeled_items:
        result = results[label]
        conn.execute(
            "UPDATE items SET triage = ?, triaged_at = ? WHERE id = ?",
            (result.model_dump_json(), now_iso, row["id"]),
        )
        if not result.relevant:
            conn.execute("UPDATE items SET status = 'irrelevant' WHERE id = ?", (row["id"],))
            continue

        target = result.same_story_as.strip()
        if target in recent and shares_distinctive_token(row["title_norm"], recent[target]["title_norm"]):
            assignment[label] = ("story", recent[target]["id"])
        elif target in assignment and shares_distinctive_token(row["title_norm"], rows[target]["title_norm"]):
            assignment[label] = assignment[target]
            if assignment[label][0] == "group":
                groups[assignment[label][1]].append(label)
        else:
            groups.append([label])
            assignment[label] = ("group", len(groups) - 1)

    touched: set[int] = set()

    for label, (kind, story_id) in assignment.items():
        if kind != "story":
            continue
        _attach(conn, rows[label]["id"], story_id, "triaged")
        conn.execute(
            "UPDATE stories SET llm_score = MAX(COALESCE(llm_score, 0), ?), last_seen_at = ? WHERE id = ?",
            (results[label].importance, now_iso, story_id),
        )
        touched.add(story_id)

    for group in groups:
        primary_label = max(group, key=lambda label: (results[label].importance, -_tier(app, rows[label])))
        primary, primary_result = rows[primary_label], results[primary_label]
        published = [rows[label]["published_at"] or now_iso for label in group]
        cursor = conn.execute(
            "INSERT INTO stories (primary_item_id, title_en, title_norm, section, tags, event_type, llm_score, "
            "no_instant, status, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'candidate', ?, ?)",
            (
                primary["id"],
                primary["title"],
                primary["title_norm"],
                primary_result.section,
                json.dumps(valid_tags(primary_result.tags, app)),
                primary_result.event_type.value,
                max(results[label].importance for label in group),
                int(any(rows[label]["no_instant"] for label in group)),
                min(published),
                now_iso,
            ),
        )
        story_id = cursor.lastrowid
        for label in group:
            _attach(conn, rows[label]["id"], story_id, "triaged")
        touched.add(story_id)

    return touched


MAX_TAGS = 2


def valid_tags(tags: list[str], app: AppConfig) -> list[str]:
    """Model çıktısından yalnızca yapılandırmadaki etiketleri, tekrarsız ve en fazla MAX_TAGS tane alır."""
    allowed = set(app.tags)
    kept: list[str] = []
    for tag in tags:
        cleaned = tag.strip().lstrip("#").lower()
        if cleaned in allowed and cleaned not in kept:
            kept.append(cleaned)
    return kept[:MAX_TAGS]


def primary_item(conn: sqlite3.Connection, story_id: int, app: AppConfig) -> sqlite3.Row | None:
    """Hikâyenin linkini ve metnini veren haber: önce resmi (1. kademe) kaynak, sonra LLM'in gördüğü haber."""
    members = conn.execute("SELECT * FROM items WHERE story_id = ? ORDER BY id", (story_id,)).fetchall()
    if not members:
        return None
    return min(members, key=lambda row: (not _trusted(app, row), _tier(app, row), row["status"] != "triaged", row["id"]))


def discussion_link(conn: sqlite3.Connection, story_id: int) -> tuple[str, int] | None:
    """Varsa en çok puan alan tartışma sayfası (HN) ve puanı."""
    best: tuple[str, int] | None = None
    for row in conn.execute(
        "SELECT discussion_url, metrics FROM items WHERE story_id = ? AND discussion_url IS NOT NULL", (story_id,)
    ):
        points = int(json.loads(row["metrics"] or "{}").get("points") or 0)
        if best is None or points > best[1]:
            best = (row["discussion_url"], points)
    return best


def post_ref(conn: sqlite3.Connection, story_id: int) -> sqlite3.Row | None:
    """Hikâyenin bölüm gönderisinin kuyruk satırı (durum, mesaj kimliği, sohbet, konu); yoksa None."""
    return conn.execute(
        "SELECT state, tg_message_id, chat_id, thread_id, silent, created_at FROM outbox WHERE dedup_key = ?",
        (f"post:{story_id}",),
    ).fetchone()


def story_url(conn: sqlite3.Connection, story_id: int, app: AppConfig) -> str | None:
    """Okura verilecek link: hikâyenin gruptaki gönderisi; gönderilmemişse kaynağın adresi."""
    from .telegram.format import channel_message_url

    post = post_ref(conn, story_id)
    if post is not None and post["state"] == "sent" and post["tg_message_id"]:
        url = channel_message_url(post["chat_id"], post["tg_message_id"], post["thread_id"])
        if url:
            return url
    item = primary_item(conn, story_id, app)
    return item["url"] if item else None


def attach_untriaged(conn: sqlite3.Connection, item_id: int, story_id: int, now: datetime) -> None:
    """Başlık eşleşmesiyle LLM'e gitmeden bağlanan haber."""
    _attach(conn, item_id, story_id, "attached")
    conn.execute("UPDATE stories SET last_seen_at = ? WHERE id = ?", (to_iso(now), story_id))


def _attach(conn: sqlite3.Connection, item_id: int, story_id: int, status: str) -> None:
    conn.execute("UPDATE items SET status = ?, story_id = ? WHERE id = ?", (status, story_id, item_id))
    # Aynı URL'yi taşıyıp hikâyesini bekleyen kopyalar da bu hikâyeyi doğrular.
    conn.execute("UPDATE items SET story_id = ? WHERE dup_of = ? AND story_id IS NULL", (story_id, item_id))


def _tier(app: AppConfig, row: sqlite3.Row) -> int:
    source = app.source(row["source_id"])
    return source.tier if source else 2


def _trusted(app: AppConfig, row: sqlite3.Row) -> bool:
    source = app.source(row["source_id"])
    return source.trusted if source else False


def create_story(conn: sqlite3.Connection, item: sqlite3.Row, now: datetime, status: str = "tracked") -> int:
    """Tek haberden yeni hikâye açar (LLM'siz; web ürününün kümelemesi). Haber hikâyeye bağlanır.
    Çağıran taraf işlemi (tx) açmış olmalıdır."""
    cursor = conn.execute(
        "INSERT INTO stories (primary_item_id, title_en, title_norm, no_instant, status, first_seen_at, last_seen_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            item["id"], item["title"], item["title_norm"], int(item["no_instant"]), status,
            item["published_at"] or to_iso(now), to_iso(now),
        ),
    )
    story_id = cursor.lastrowid
    _attach(conn, item["id"], story_id, "clustered")
    return story_id
