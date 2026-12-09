"""Üyelerin botla yapabildikleri: karşılama, link özeti, özeti grupta paylaşma, arşivde arama
(özelden ve sohbet içinde), bugünün haberleri, konu takibi ve uzun okuma."""

from __future__ import annotations

import html
import json
from datetime import timedelta
from typing import TYPE_CHECKING

from . import follows
from .admin_commands import CallbackResult, Reply
from .clock import local_day_start, to_iso
from .intro import private_welcome
from .normalize import fold_tr, url_host
from .shares import record_share
from .stories import primary_item, story_url
from .telegram.format import (
    SAFE_LIMIT,
    first_sentence,
    render_longread_rich,
    render_longread_text,
    render_share_reply,
    utf16_len,
)
from .telegram.inbox import IncomingCallback, IncomingMessage
from .telegram.keyboard import Buttons, action_button, dump, inline_button, url_button
from .telegram.topics import SHARED, topics_for

if TYPE_CHECKING:
    from .pipeline import Context

MEMBER_COMMANDS: list[tuple[str, str]] = [
    ("start", "Gazete ve bot hakkında"),
    ("bugun", "Bugün paylaşılan haberler"),
    ("ara", "Arşivde ara: /ara <kelime>"),
    ("takip", "Konu takip et: /takip <kelime>"),
    ("takipler", "Takip ettiklerim"),
    ("birak", "Takibi bırak: /birak <kelime>"),
    ("yardim", "Neler yapabilirim"),
]
SEARCH_DAYS = 180
SEARCH_POOL = 800
SEARCH_RESULTS = 8
INLINE_RESULTS = 10
TODAY_LINES = 40
fold = fold_tr  # geriye dönük ad


def home_buttons() -> Buttons:
    return [
        [inline_button("🔎 Haber ara")],
        [action_button("📅 Bugün", "mb:today"), action_button("🔔 Takiplerim", "mb:follows")],
    ]


def welcome(ctx: Context, message: IncomingMessage) -> Reply:
    return Reply(private_welcome(ctx, message.user_name), home_buttons())


# --- arama ---------------------------------------------------------------------


def find_stories(ctx: Context, query: str, limit: int) -> list[tuple]:
    """Son aylarda paylaşılmış, sorgudaki tüm kelimeleri içeren hikâyeler: (hikâye, link), yeniden
    eskiye. Sorgu boşsa en son paylaşılanlar. Türkçe harf ve büyük-küçük harf ayrımı yapılmaz."""
    words = [fold_tr(word) for word in query.split() if len(word) >= 2][:5]
    since = to_iso(ctx.clock.now() - timedelta(days=SEARCH_DAYS))
    rows = ctx.conn.execute(
        "SELECT * FROM stories WHERE status = 'posted' AND posted_at >= ? ORDER BY posted_at DESC, id DESC LIMIT ?",
        (since, SEARCH_POOL),
    ).fetchall()
    found = []
    for story in rows:
        if words and not all(word in follows.haystack_for(story) for word in words):
            continue
        url = story_url(ctx.conn, story["id"], ctx.app)
        if url is None:
            continue
        found.append((story, url))
        if len(found) >= limit:
            break
    return found


def search(ctx: Context, query: str) -> Reply:
    if not [word for word in query.split() if len(word) >= 2]:
        return Reply(
            "Kullanım: <code>/ara kelime</code> (ör. <code>/ara kubernetes</code>). En az iki harf yazın.\n"
            "Aşağıdaki düğme, yazdıkça sonuç gösteren aramayı açar.",
            [[inline_button("🔎 Haber ara")]],
        )
    lines = [
        f'• <a href="{html.escape(url, quote=True)}">{html.escape((story["tr_title"] or story["title_en"])[:110])}</a> '
        f'<i>{story["posted_at"][:10]}</i>'
        for story, url in find_stories(ctx, query, SEARCH_RESULTS)
    ]
    shown = html.escape(query[:60])
    if not lines:
        return Reply(
            f"<b>{shown}</b> için son {SEARCH_DAYS} günde paylaşılmış haber bulamadım.\n"
            f"Bu konuda haber çıkınca haber vermemi isterseniz: <code>/takip {shown}</code>"
        )
    return Reply("\n".join([f"<b>{shown}</b> için bulunanlar:", *lines]))


def inline_results(ctx: Context, query: str) -> list[dict]:
    """Sohbet içi arama ("@bot kelime") sonuçları; seçilen sonuç sohbete kısa bir haber kartı olarak düşer."""
    results = []
    for story, url in find_stories(ctx, query, INLINE_RESULTS):
        title = story["tr_title"] or story["title_en"]
        summary = first_sentence(story["tr_summary"] or "")
        item = primary_item(ctx.conn, story["id"], ctx.app)
        row = [url_button("📰 Gazetede oku", url)]
        if item is not None and item["url"] != url:
            row.append(url_button("📖 Kaynak", item["url"]))
        text = f"<b>{html.escape(title)}</b>" + (f"\n{html.escape(summary)}" if summary else "")
        results.append({
            "id": str(story["id"]), "title": title[:120],
            "description": f"{story['posted_at'][:10]} · {summary}"[:180], "text": text, "buttons": [row],
        })
    return results


def today(ctx: Context) -> Reply:
    """Bugün paylaşılan haberler, bölümlere göre; isteyen için anlık bir özet."""
    since = to_iso(local_day_start(ctx.clock.now(), ctx.tz))
    rows = ctx.conn.execute(
        "SELECT * FROM stories WHERE status = 'posted' AND posted_at >= ? ORDER BY final_score DESC, posted_at DESC, id",
        (since,),
    ).fetchall()
    by_section: dict[str, list[str]] = {}
    shown = 0
    for story in rows:
        url = story_url(ctx.conn, story["id"], ctx.app)
        if url is None or shown >= TODAY_LINES:
            continue
        title = html.escape((story["tr_title"] or story["title_en"])[:110])
        by_section.setdefault(story["section"] or "", []).append(f'• <a href="{html.escape(url, quote=True)}">{title}</a>')
        shown += 1
    if not by_section:
        return Reply("Bugün henüz haber paylaşılmadı. Haberler çıktığı anda grubun ilgili bölümüne düşer.")
    blocks = [f"<b>Bugün paylaşılan {len(rows)} haber</b>"]
    order = [key for key in ctx.app.section_ids if key in by_section] + [key for key in by_section if key not in ctx.app.section_ids]
    for key in order:
        section = ctx.app.section(key)
        block = "\n".join([f"<b>{html.escape(section.name if section else 'Diğer')}</b>", *by_section[key]])
        if utf16_len("\n\n".join([*blocks, block])) > SAFE_LIMIT:
            break
        blocks.append(block)
    return Reply("\n\n".join(blocks))


# --- konu takibi ---------------------------------------------------------------


def follow_command(ctx: Context, message: IncomingMessage) -> Reply:
    text = message.text.partition(" ")[2].strip()
    if not text:
        return follows_reply(ctx, message.user_id)
    outcome, term = follows.add(ctx.conn, message.user_id, text, ctx.clock.now(), ctx.app.scoring.follow_max_terms)
    shown = html.escape(term)
    if outcome == "invalid":
        return Reply("Takip için en az iki harfli bir kelime yazın: <code>/takip kubernetes</code>")
    if outcome == "limit":
        return Reply(
            f"En fazla {ctx.app.scoring.follow_max_terms} konu takip edebilirsiniz. Birini bırakmak için /takipler yazın."
        )
    if outcome == "exists":
        return Reply(f"<b>{shown}</b> zaten takip ettikleriniz arasında. Liste için /takipler.")
    return Reply(
        f"🔔 <b>{shown}</b> takibe alındı. Bu kelimenin geçtiği bir haber paylaşılınca buradan haber veririm.\n"
        "Takip ettikleriniz yalnızca size görünür. Liste: /takipler"
    )


def unfollow_command(ctx: Context, message: IncomingMessage) -> Reply:
    text = message.text.partition(" ")[2].strip()
    if not text:
        return follows_reply(ctx, message.user_id)
    if follows.remove(ctx.conn, message.user_id, text):
        return Reply(f"<b>{html.escape(text[:follows.MAX_CHARS])}</b> takipten çıkarıldı.")
    return Reply("Bu kelimeyi takip etmiyorsunuz. Liste için /takipler.")


def follows_reply(ctx: Context, user_id: int | None) -> Reply:
    rows = follows.list_for(ctx.conn, user_id) if user_id is not None else []
    if not rows:
        return Reply(
            "<b>Konu takibi</b>\nBir kelimeyi takip edin; o kelimenin geçtiği haber paylaşılınca size özelden haber "
            "vereyim.\n\nÖrnek: <code>/takip kubernetes</code> · <code>/takip claude</code> · <code>/takip postgres</code>"
        )
    lines = ["<b>Takip ettikleriniz</b>", *(f"• {html.escape(row['term'])}" for row in rows)]
    lines += ["", "Bırakmak için kelimeye dokunun. Yeni konu: <code>/takip kelime</code>"]
    buttons = [[action_button(f"✕ {row['term']}", f"fu:{row['id']}")] for row in rows]
    return Reply("\n".join(lines), buttons)


# --- uzun okuma ----------------------------------------------------------------


def longread_reply(ctx: Context, story_id: int) -> Reply | None:
    """Hikâyenin uzun okuması: zengin mesaj olarak, gönderilemezse klasik mesaj olarak gider."""
    story = ctx.conn.execute("SELECT * FROM stories WHERE id = ? AND status = 'posted'", (story_id,)).fetchone()
    if story is None or not story["longread_json"]:
        return None
    content = json.loads(story["longread_json"])
    title = story["tr_title"] or story["title_en"]
    row = [url_button("📖 Kaynağı aç", content["source_url"])] if content.get("source_url") else []
    post_url = story_url(ctx.conn, story_id, ctx.app)
    if post_url and post_url != content.get("source_url"):
        row.append(url_button("📰 Gruptaki gönderi", post_url))
    return Reply(render_longread_text(title, content), [row] if row else None, rich_html=render_longread_rich(title, content))


# --- link özeti ----------------------------------------------------------------


def record_private_share(ctx: Context, message: IncomingMessage) -> bool:
    return record_share(ctx.conn, message, ctx.clock.now(), origin="private")


def publish_share(ctx: Context, callback: IncomingCallback) -> CallbackResult:
    """Üyenin özelden aldığı özeti, kendi isteğiyle grubun "Üyelerden" konusunda paylaşır."""
    share_id = callback.data.partition(":")[2]
    share = ctx.conn.execute(
        "SELECT * FROM shared_links WHERE id = ? AND user_id = ?", (share_id if share_id.isdigit() else -1, callback.user_id)
    ).fetchone()
    if share is None or share["status"] != "commented":
        return CallbackResult(notice="Bu özet artık paylaşılamıyor.")
    if share["origin"] == "published":
        return CallbackResult(notice="Bu özet zaten grupta paylaşıldı.")
    topic = topics_for(ctx.conn, ctx.chat_id).get(SHARED)
    if topic is None:
        return CallbackResult(notice="Grupta 'Üyelerden' konusu bulunamadı.")
    body = render_share_reply(
        share["title"], share["tr_summary"], share["tr_comment"] or "", share["caveat"] or "", url_host(share["url"]) or "kaynak"
    )
    text = f"🔗 <b>{html.escape(share['user_name'] or 'Bir üye')}</b> paylaştı\n\n{body}"
    ctx.conn.execute(
        "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, buttons_json, silent, state, "
        "created_at) VALUES (?, 'reply', ?, ?, ?, ?, 1, 'pending', ?)",
        (
            f"pub:{share['id']}", ctx.chat_id, topic["thread_id"], text,
            dump([[url_button("🔗 Linki aç", share["url"])]]), to_iso(ctx.clock.now()),
        ),
    )
    ctx.conn.execute("UPDATE shared_links SET origin = 'published' WHERE id = ?", (share["id"],))
    return CallbackResult(notice="Grupta paylaşıldı.")


# --- düğmeler ------------------------------------------------------------------

MEMBER_CALLBACKS = ("pub", "fu", "mb")


def member_callback(ctx: Context, callback: IncomingCallback) -> CallbackResult:
    """Üyelere açık düğmeler (özel sohbette): özeti paylaş, takibi bırak, bugün, takiplerim."""
    kind, _, rest = callback.data.partition(":")
    if kind == "pub":
        return publish_share(ctx, callback)
    if kind == "fu":
        term = follows.remove_by_id(ctx.conn, callback.user_id, int(rest)) if rest.isdigit() else None
        notice = f"{term} takipten çıkarıldı." if term else "Bu takip zaten kaldırılmış."
        return CallbackResult(notice=notice, edit=follows_reply(ctx, callback.user_id))
    if kind == "mb" and rest == "today":
        return CallbackResult(replies=[today(ctx)])
    if kind == "mb" and rest == "follows":
        return CallbackResult(replies=[follows_reply(ctx, callback.user_id)])
    return CallbackResult(notice="Bu düğme artık geçerli değil.")
