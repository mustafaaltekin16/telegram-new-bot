"""Tanıtım: grubun sabitlenmiş "nasıl okunur" mesajı, botun profili ve özelden karşılama metni."""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

from .db import kv_get, kv_set
from .observability import get_logger
from .telegram.inbox import ActionError, Receiver
from .telegram.keyboard import Buttons, inline_button, url_button
from .telegram.forum import plain_name
from .telegram.topics import CHAT, FRONT, SHARED, topics_for

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

INTRO_KEY = "intro_message"  # "<sohbet>:<mesaj kimliği>"
BOT_NAME = "Teknoloji Gazetesi"
BOT_DESCRIPTION = (
    "Teknoloji Gazetesi'nin kişisel asistanı. Grubun üyeleri için:\n\n"
    "🔗 Link gönderin: okur, özetler, yorumlar ve Linkler konusuna koyarım\n"
    "🔎 Bir kelime yazın: haber arşivinde ararım\n"
    "🔔 Bir konuyu takip edin: o konuda haber çıkınca size yazarım\n"
    "📅 Bugün: günün haberleri tek listede\n\n"
    "Burada yazdıklarınızı yalnızca siz görürsünüz. Başlamak için aşağıdaki düğmeye dokunun."
)
BOT_SHORT_DESCRIPTION = "Teknoloji Gazetesi'nin kişisel asistanı: link özeti, haber arama, konu takibi."
WEEKDAY_NAMES = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]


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
        chat_extra = ""
        schedule = []
    else:
        topic_lines = news
        chat_extra = f"; {weekly} ve haftanın haberi anketi de burada" if weekly else ""
        schedule = [f"<i>Her haber konusuna {daily} gelir; çok önemli haberler bildirimle duyurulur.</i>"]
    longread = "⚡ <b>Uzun okuma</b>" if cfg.longread_in_post else "⚡ uzun okuma düğmesine"
    return "\n".join([
        "<b>📰 Teknoloji Gazetesi</b>",
        "<i>Yazılım ekipleri için otomatik teknoloji gazetesi</i>",
        "",
        f"Bot {len(app.enabled_sources)} kaynağı gün boyu izler; önemli haberleri Türkçe özetleyip çıktığı anda "
        "ilgili konuya düşürür.",
        "",
        "<b>Konular</b>",
        *topic_lines,
        f"• {html.escape(app.shared_topic_name)} — üyelerin asistana gönderdiği linkler, özet ve yorumuyla",
        f"• {html.escape(app.chat_topic_name)} — konuşma yeri{chat_extra}",
        "",
        f"Haber konuları ve {html.escape(plain_name(app.shared_topic_name))} yalnızca okunur; yazışmak için "
        f"{html.escape(plain_name(app.chat_topic_name))}.",
        *schedule,
        "",
        "<b>Nasıl okunur</b>",
        f"• Her haber kısa bir özetle gelir. <b>Detay</b> ve (önemli haberlerde) {longread} kutularına dokununca "
        "ayrıntılar açılır.",
        "• İlgilenmediğiniz konuyu sessize alın: konuya girin, üstteki ada dokunun, <b>Sessize al</b>.",
        "• Habere 👍 ya da 👎 bırakın: hangi haberlerin işe yaradığını buradan öğreniyoruz.",
        "",
        "<b>🤖 Kişisel asistanınız</b>",
        "Bot, özel sohbette herkesin kendi asistanıdır; orada yazdıklarınızı yalnızca siz görürsünüz. "
        "<b>Asistanı aç</b> düğmesine dokunup <b>Başlat</b>'a basın:",
        f"🔗 Link gönderin → okur, özetler, {html.escape(plain_name(app.shared_topic_name))}'e koyar",
        "🔎 Bir kelime yazın → arşivde arar",
        "🔔 Haberin altındaki <b>takip et</b> düğmesi → o konuda haber çıkınca size yazar",
        "📅 Bugün → günün haberleri tek listede",
        "",
        "<i>Özetler yapay zeka ile kaynak metinden üretilir; önemli kararlar için kaynağı açın.</i>",
    ])


def private_welcome(ctx: Context, name: str) -> str:
    app = ctx.app
    shared = html.escape(plain_name(app.shared_topic_name))
    if app.scoring.share_autopublish:
        link_line = (
            f"🔗 <b>Link gönderin</b> — haber, blog yazısı ya da X gönderisi. Okuyup özetlerim, yorumumla birlikte "
            f"grubun {shared} konusuna koyarım. {app.scoring.share_undo_hours} saat içinde geri alabilirsiniz."
        )
    else:
        link_line = (
            "🔗 <b>Link gönderin</b> — okuyup özetini ve yorumumu yalnızca size yazarım; beğenirseniz tek dokunuşla "
            "grupta paylaşırsınız."
        )
    return "\n".join([
        f"Merhaba {html.escape(name)} 👋" if name else "Merhaba 👋",
        "Ben <b>Teknoloji Gazetesi</b>'nin kişisel asistanıyım. Burada yazdıklarınızı yalnızca siz görürsünüz.",
        "",
        link_line,
        "🔎 <b>Bir kelime yazın</b> — haber arşivinde ararım (ör. <i>kubernetes</i>).",
        "🔔 <b>Takip</b> — haberlerin altındaki <b>takip et</b> düğmesine ya da arama sonucundaki düğmeye dokunun; "
        "o konuda haber çıkınca size yazarım.",
        "📅 <b>Bugün</b> — günün haberleri tek listede.",
        "",
        "<i>Alttaki düğmeler hep burada; komut ezberlemenize gerek yok.</i>",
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
    buttons: Buttons = [[url_button("🤖 Asistanı aç", link)]] if link else []
    buttons.append([inline_button("🔎 Haber ara")])  # mesaj kutusuna "@bot " yazar; sonuçları yalnızca arayan görür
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
