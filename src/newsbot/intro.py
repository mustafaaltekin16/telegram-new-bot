"""Tanıtım: grubun sabitlenmiş "nasıl okunur" mesajı, botun profili ve özelden karşılama metni."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

from .db import kv_get, kv_set
from .observability import get_logger
from .telegram.inbox import ActionError, Receiver
from .telegram.keyboard import Buttons, url_button
from .telegram.forum import plain_name
from .telegram.topics import CHAT, FRONT, SHARED, topics_for

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

INTRO_KEY = "intro_message"  # "<sohbet>:<mesaj kimliği>"
BOT_NAME = "Teknoloji Gazetesi"
BOT_DESCRIPTION = (
    "Teknoloji Gazetesi'nin botuyum. Kaynakları gün boyu izler, önemli haberleri Türkçe özetleyip grubun "
    "ilgili bölümüne düşürürüm.\n\nGrubun üyesiyseniz:\n🔗 Link gönderin, özetini ve yorumumu yazayım\n"
    "🔎 /ara ile arşivde arayın\n🔔 /takip ile bir konuyu takip edin\n📅 /bugun ile günün haberlerini görün"
)
BOT_SHORT_DESCRIPTION = "Teknoloji Gazetesi: haberleri izler, Türkçe özetler. Link özeti, arşiv araması, konu takibi."
WEEKDAY_NAMES = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]


def _mention(ctx: Context) -> str:
    username = kv_get(ctx.conn, "bot_username")
    return f"@{username}" if username else "@bot"


def group_intro(ctx: Context) -> str:
    app = ctx.app
    cfg = app.scoring
    daily = f"her sabah {cfg.digest_hour:02d}:00'da Günün Özeti"
    weekly = f"{WEEKDAY_NAMES[cfg.weekly_weekday]} {cfg.weekly_hour:02d}:00'da Haftanın Özeti" if cfg.weekly_digest else ""
    news = []
    for key, name, _ in app.news_topic_list:
        labels = [app.section(section_id).label for section_id in app.topic_sections(key)]
        about = f" — {', '.join(labels)}" if app.news_topics and labels else ""
        news.append(f"• {html.escape(name)}{html.escape(about)}")
    if app.front_topic_name:
        front = daily + (f", {weekly}" if weekly else "")
        topic_lines = [f"• {html.escape(app.front_topic_name)} — {front} ve çok önemli haber duyuruları", *news]
        chat_line = f"• {html.escape(app.chat_topic_name)} — serbest tartışma"
        schedule = []
        mute = "• İlgilenmediğiniz konuyu sessize alın: konuya girin, üstteki ada dokunun, <b>Sessize al</b>. " \
            "Manşet'i açık tutmanız yeterli."
    else:
        topic_lines = news
        chat_extra = f", {weekly} ve haftanın haberi anketi" if weekly else ""
        chat_line = f"• {html.escape(app.chat_topic_name)} — serbest tartışma{chat_extra}"
        schedule = ["", f"<i>Her haber konusuna {daily} gelir; çok önemli haberler bildirimle duyurulur.</i>"]
        mute = "• İlgilenmediğiniz konuyu sessize alın: konuya girin, üstteki ada dokunun, <b>Sessize al</b>."
    return "\n".join([
        "<b>📰 Teknoloji Gazetesi</b>",
        "<i>Yazılım ekipleri için otomatik teknoloji gazetesi</i>",
        "",
        f"Bot {len(app.enabled_sources)} kaynağı gün boyu izler; önemli haberleri Türkçe özetleyip çıktığı anda "
        "ilgili konuya düşürür.",
        "",
        "<b>Konular</b>",
        *topic_lines,
        f"• {html.escape(app.shared_topic_name)} — sizin paylaştığınız linkler ve botun yorumu",
        chat_line,
        *schedule,
        "",
        "<b>Nasıl okunur</b>",
        "• Her haber kısa bir özetle gelir. <b>Detay</b> kutusuna dokununca ayrıntılar açılır; alttaki düğmeler "
        "kaynağı ve (önemli haberlerde) ⚡ uzun okumayı açar.",
        mute,
        "• Habere 👍 ya da 👎 bırakın: hangi haberlerin işe yaradığını buradan öğreniyoruz.",
        "• #etiketlere dokunarak o teknolojinin tüm haberlerini görürsünüz.",
        "",
        "<b>Bot ile yapabilecekleriniz</b>",
        f"🔗 <b>Link özeti</b> — {html.escape(app.shared_topic_name)} konusuna bir link atın, bot altına özetini ve "
        "yorumunu yazar. Bota özelden gönderirseniz özeti yalnızca siz görürsünüz.",
        f"🔎 <b>Arama</b> — herhangi bir sohbette <code>{_mention(ctx)} kelime</code> yazın ya da bota "
        "<code>/ara kelime</code> gönderin.",
        "🔔 <b>Konu takibi</b> — bota <code>/takip kubernetes</code> yazın; o konuda haber çıkınca özelden haber verir.",
        "📅 <b>Bugün</b> — bota <code>/bugun</code> yazın, günün haberlerini tek listede görün.",
        "",
        "<i>Özetler yapay zeka ile kaynak metinden üretilir; önemli kararlar için kaynağı açın.</i>",
    ])


def private_welcome(ctx: Context, name: str) -> str:
    app = ctx.app
    return "\n".join([
        f"Merhaba {html.escape(name)} 👋" if name else "Merhaba 👋",
        "Ben <b>Teknoloji Gazetesi</b>'nin botuyum. Haberler grupta, konularına ayrılmış olarak yayınlanır; "
        "buradan da şunları yapabilirsiniz:",
        "",
        "🔗 <b>Link özeti</b> — bir link gönderin (haber, X gönderisi, blog yazısı); okuyup özetini ve yorumumu "
        "yalnızca size yazarım. Beğenirseniz tek dokunuşla grupta paylaşırsınız.",
        f"🔎 <b>Arama</b> — <code>/ara kubernetes</code> ya da herhangi bir sohbette <code>{_mention(ctx)} kubernetes</code>",
        "🔔 <b>Konu takibi</b> — <code>/takip claude</code> yazın; o konuda haber çıkınca buradan haber veririm.",
        "📅 <b>Bugün</b> — /bugun ile günün haberleri tek listede.",
        "⚡ <b>Uzun okuma</b> — önemli haberlerin altındaki düğme, ayrıntılı açıklamayı burada açar.",
        "",
        f"<i>Grupta {html.escape(app.shared_topic_name)} konusuna attığınız linkleri herkes için orada yorumlarım; "
        "haberlere bıraktığınız 👍 / 👎 seçimi iyileştirir.</i>",
    ])


async def bot_link(receiver: Receiver) -> str | None:
    try:
        username = await receiver.username()
    except ActionError:
        return None
    return f"https://t.me/{username}?start=merhaba" if username else None


async def publish_intro(ctx: Context, receiver: Receiver) -> str:
    """Tanıtım mesajını Manşet'e (Manşet yoksa Sohbet'e) gönderip sabitler; daha önce gönderildiyse
    yerinde günceller. Botun adını ve profil metinlerini de ayarlar. Sonucu anlatan kısa bir metin döner."""
    chat_id = ctx.chat_id
    topics = topics_for(ctx.conn, chat_id)
    home = topics.get(FRONT) or topics.get(CHAT)
    thread_id = home["thread_id"] if home else None
    link = await bot_link(receiver)
    buttons: Buttons | None = [[url_button("🤖 Bota yaz: link özetle, haber ara, konu takip et", link)]] if link else None
    text = group_intro(ctx)
    notes: list[str] = []

    stored = kv_get(ctx.conn, INTRO_KEY) or ""
    known_chat, _, known_id = stored.partition(":")
    outcome = "updated"
    try:
        if known_chat == chat_id and known_id:
            await receiver.edit_message(chat_id, int(known_id), text, buttons)
            notes.append("Tanıtım mesajı güncellendi.")
        else:
            raise ActionError("no stored message")
    except ActionError:
        outcome = "published"
        try:
            message_id = await receiver.send_now(chat_id, text, thread_id=thread_id, buttons=buttons)
        except ActionError as exc:
            log.warning("intro publish failed", _event="intro.failed", error=str(exc)[:150])
            return f"⚠️ Tanıtım mesajı gönderilemedi: {html.escape(str(exc)[:150])}"
        kv_set(ctx.conn, INTRO_KEY, f"{chat_id}:{message_id}")
        notes.append(f"Tanıtım mesajı {html.escape(plain_name(ctx.app.home_topic_name))} konusuna gönderildi.")
        try:
            await receiver.pin(chat_id, message_id)
            notes.append("Mesaj sabitlendi.")
        except ActionError:
            notes.append("Mesaj sabitlenemedi (botun 'mesaj sabitleme' yetkisi yok); elle sabitleyebilirsiniz.")
    try:
        await receiver.set_name(BOT_NAME)
        notes.append(f"Botun adı: {BOT_NAME}.")
    except ActionError:
        notes.append("Botun adı ayarlanamadı (Telegram bu isteği sık yapılınca bir süre reddeder).")
    try:
        await receiver.set_profile(BOT_DESCRIPTION, BOT_SHORT_DESCRIPTION)
        notes.append("Botun profil açıklaması ayarlandı.")
    except ActionError:
        notes.append("Botun profil açıklaması ayarlanamadı.")
    if SHARED not in topics:
        notes.append(
            f"Not: '{html.escape(plain_name(ctx.app.shared_topic_name))}' konusu henüz yok; 'newsbot setup-forum' oluşturur."
        )
    log.info("intro published", _event="intro.published", outcome=outcome)
    return "\n".join(notes)
