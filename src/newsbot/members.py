"""Üyelerin kişisel asistanla yapabildikleri: arşivde arama (özelden ve sohbet içinde), bugünün
haberleri, konu takibi, uzun okuma ve Linkler'e konan kartı geri alma. Özel sohbet akışı
`assistant` modülündedir; buradakiler yanıt üreticileridir."""

from __future__ import annotations

import html
import json
import re
from datetime import timedelta
from typing import TYPE_CHECKING

from . import follows
from .admin_commands import CallbackResult, Reply
from .clock import from_iso, local_day_start, to_iso
from .normalize import fold_tr, url_host
from .observability import get_logger
from .shares import queue_card, record_share
from .stories import primary_item, story_url
from .telegram.format import (
    SAFE_LIMIT,
    first_sentence,
    render_longread_rich,
    render_longread_text,
    render_share_reply,
    utf16_len,
)
from .telegram.inbox import ActionError, IncomingCallback, IncomingMessage
from .telegram.keyboard import MAX_DATA_BYTES, action_button, inline_button, url_button

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

# Özel sohbetteki komut menüsü. /birak menüde yoktur (takipler listesinden dokunarak bırakılır) ama çalışır.
MEMBER_COMMANDS: list[tuple[str, str]] = [
    ("bugun", "Bugünün haberleri"),
    ("ara", "Arşivde ara: /ara kelime"),
    ("takip", "Konu takip et: /takip kelime"),
    ("takipler", "Takip ettiklerim"),
    ("yardim", "Neler yapabilirim"),
]
SEARCH_DAYS = 180
SEARCH_POOL = 800
SEARCH_RESULTS = 8
INLINE_RESULTS = 10
TODAY_LINES = 40
fold = fold_tr  # geriye dönük ad


def follow_button(term: str) -> dict | None:
    """Arama sonucunun altındaki "takip et" düğmesi; kelime düğme verisine sığmazsa None."""
    term = " ".join(term.split())[:follows.MAX_CHARS]
    data = f"fa:{term}"
    if len(fold_tr(term)) < 2 or len(data.encode("utf-8")) > MAX_DATA_BYTES:
        return None
    return action_button(f"🔔 Takip et: {term}", data)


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
            "🔎 <b>Ne arayalım?</b> Bir kelime yazıp gönderin, ör. <i>kubernetes</i> ya da <i>claude</i>.\n"
            "Yazdıkça sonuç görmek isterseniz aşağıdaki düğmeye dokunun.",
            [[inline_button("🔎 Yazdıkça ara")]],
        )
    lines = [
        f'• <a href="{html.escape(url, quote=True)}">{html.escape((story["tr_title"] or story["title_en"])[:110])}</a> '
        f'<i>{story["posted_at"][:10]}</i>'
        for story, url in find_stories(ctx, query, SEARCH_RESULTS)
    ]
    shown = html.escape(query[:60])
    button = follow_button(query)
    buttons = [[button]] if button else None
    if not lines:
        offer = "Bu konuda haber çıkınca size yazmamı ister misiniz?" if button else ""
        return Reply(f"<b>{shown}</b> için son {SEARCH_DAYS} günde paylaşılmış haber bulamadım. {offer}".strip(), buttons)
    footer = ["", "<i>Yeni haber çıkınca haber almak için takip edin.</i>"] if button else []
    return Reply("\n".join([f"<b>{shown}</b> için bulunanlar:", *lines, *footer]), buttons)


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
    return follow_term(ctx, message.user_id, text)


def follow_term(ctx: Context, user_id: int, text: str) -> Reply:
    outcome, term = follows.add(ctx.conn, user_id, text, ctx.clock.now(), ctx.app.scoring.follow_max_terms)
    shown = html.escape(term)
    if outcome == "invalid":
        return Reply("Takip için en az iki harfli bir kelime yazın: <code>/takip kubernetes</code>")
    if outcome == "limit":
        return Reply(
            f"En fazla {ctx.app.scoring.follow_max_terms} konu takip edebilirsiniz. Birini bırakmak için "
            "🔔 Takiplerim'e dokunun."
        )
    if outcome == "exists":
        return Reply(f"🔔 <b>{shown}</b> zaten takip ettikleriniz arasında. Liste: 🔔 Takiplerim.")
    return Reply(
        f"🔔 <b>{shown}</b> takibe alındı. Bu konuda bir haber paylaşılınca size buradan yazarım.\n"
        "Takip ettikleriniz yalnızca size görünür; bırakmak için 🔔 Takiplerim'e dokunun."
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
            "<b>🔔 Konu takibi</b>\nHenüz bir konu takip etmiyorsunuz. Takip ettiğiniz konuda haber paylaşılınca size "
            "buradan yazarım.\n\nNasıl eklenir:\n• Gruptaki haberlerin altındaki <b>🔔 #etiket takip et</b> düğmesi\n"
            "• Bir kelime arayıp sonuçtaki <b>Takip et</b> düğmesi\n"
            "• <code>/takip kubernetes</code> gibi bir komut"
        )
    lines = ["<b>Takip ettikleriniz</b>", *(f"• {html.escape(row['term'])}" for row in rows)]
    lines += ["", "Bırakmak için kelimeye dokunun. Yeni konu: <code>/takip kelime</code> ya da haberin altındaki takip düğmesi."]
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
    """Üyenin özelden aldığı özeti, kendi isteğiyle Linkler konusunda paylaşır (otomatik paylaşım kapalıyken)."""
    share_id = callback.data.partition(":")[2]
    share = ctx.conn.execute(
        "SELECT * FROM shared_links WHERE id = ? AND user_id = ?", (share_id if share_id.isdigit() else -1, callback.user_id)
    ).fetchone()
    if share is None or share["status"] != "commented":
        return CallbackResult(notice="Bu özet artık paylaşılamıyor.")
    if share["origin"] == "published":
        return CallbackResult(notice="Bu özet zaten grupta paylaşıldı.")
    if not queue_card(ctx.conn, share, ctx.chat_id, ctx.clock.now()):
        return CallbackResult(notice="Grupta Linkler konusu bulunamadı.")
    log.info("shared link published", _event="share.published", share_id=share["id"], mode="manual")
    return CallbackResult(notice="Grupta paylaşıldı.")


async def undo_share(ctx: Context, callback: IncomingCallback) -> CallbackResult:
    """Linkler'e konan kartı geri alır: gönderildiyse siler, henüz kuyruktaysa iptal eder."""
    share_id = callback.data.partition(":")[2]
    share = ctx.conn.execute(
        "SELECT * FROM shared_links WHERE id = ? AND user_id = ?", (share_id if share_id.isdigit() else -1, callback.user_id)
    ).fetchone()
    if share is None or share["origin"] != "published":
        return CallbackResult(notice="Bu kart zaten kaldırılmış.")
    hours = ctx.app.scoring.share_undo_hours
    if ctx.clock.now() - from_iso(share["processed_at"] or share["created_at"]) > timedelta(hours=hours):
        return CallbackResult(notice=f"Geri alma süresi ({hours} saat) doldu.")
    card = ctx.conn.execute("SELECT * FROM outbox WHERE dedup_key = ?", (f"pub:{share['id']}",)).fetchone()
    if card is not None and card["state"] == "pending":
        ctx.conn.execute("UPDATE outbox SET state = 'cancelled', error = 'undone' WHERE id = ?", (card["id"],))
    elif card is not None and card["state"] == "sent" and card["tg_message_id"]:
        try:
            await ctx.receiver.delete_messages(card["chat_id"], [card["tg_message_id"]])
        except ActionError as exc:
            log.warning("shared card not deleted", _event="share.undo_failed", share_id=share["id"], error=str(exc)[:100])
            return CallbackResult(notice="Kart şu an kaldırılamadı; biraz sonra yeniden deneyin.")
    elif card is not None and card["state"] in ("sending", "unknown"):
        return CallbackResult(notice="Kart şu an gönderiliyor; birkaç saniye sonra yeniden deneyin.")
    ctx.conn.execute("UPDATE shared_links SET origin = 'undone' WHERE id = ?", (share["id"],))
    log.info("shared link undone", _event="share.undone", share_id=share["id"], card_state=card["state"] if card else None)
    body = render_share_reply(
        share["title"], share["tr_summary"], share["tr_comment"] or "", share["caveat"] or "", url_host(share["url"]) or "kaynak"
    )
    edit = Reply(f"{body}\n\n↩️ <i>Linkler'den kaldırıldı; özet yalnızca sizde.</i>", [[url_button("🔗 Linki aç", share["url"])]])
    return CallbackResult(notice="Linkler'den kaldırıldı.", edit=edit)


# --- düğmeler ------------------------------------------------------------------

MEMBER_CALLBACKS = ("pub", "ud", "fu", "fa", "fn", "mb")


async def member_callback(ctx: Context, callback: IncomingCallback) -> CallbackResult:
    """Üyelere açık düğmeler (özel sohbette): özeti paylaş ya da geri al, takip ekle / bırak, bugün, takiplerim."""
    kind, _, rest = callback.data.partition(":")
    if kind == "pub":
        return publish_share(ctx, callback)
    if kind == "ud":
        return await undo_share(ctx, callback)
    if kind == "fa":
        reply = follow_term(ctx, callback.user_id, rest)
        return CallbackResult(notice=html.unescape(_plain(reply.text))[:190])
    if kind == "fn":  # takip bildiriminin altındaki "takibi bırak": bildirim olduğu gibi kalır
        term = follows.remove_by_id(ctx.conn, callback.user_id, int(rest)) if rest.isdigit() else None
        return CallbackResult(notice=f"{term} takipten çıkarıldı." if term else "Bu takip zaten kaldırılmış.")
    if kind == "fu":
        term = follows.remove_by_id(ctx.conn, callback.user_id, int(rest)) if rest.isdigit() else None
        notice = f"{term} takipten çıkarıldı." if term else "Bu takip zaten kaldırılmış."
        return CallbackResult(notice=notice, edit=follows_reply(ctx, callback.user_id))
    if kind == "mb" and rest == "today":
        return CallbackResult(replies=[today(ctx)])
    if kind == "mb" and rest == "follows":
        return CallbackResult(replies=[follows_reply(ctx, callback.user_id)])
    return CallbackResult(notice="Bu düğme artık geçerli değil.")


def _plain(text_html: str) -> str:
    """Kısa bildirim (toast) için: etiketler atılır, ilk satır kalır."""
    return re.sub(r"<[^>]+>", "", text_html).split("\n", 1)[0]
