"""Markanın Telegram'a uygulanması: botun ve grubun fotoğrafı, konuların simgeleri, sohbet içi arama.

Hepsi yeniden çalıştırılabilir ve birbirinden bağımsızdır: biri başarısız olursa diğerleri sürer,
sonuç kurucuya adım adım raporlanır. Grubun fotoğrafı için botun "grup bilgilerini değiştir"
yetkisi gerekir; yoksa logo kurucuya dosya olarak gönderilir.
"""

from __future__ import annotations

import html
from typing import TYPE_CHECKING

from . import brand
from .observability import get_logger
from .publish import BOT_USERNAME_KEY
from .db import kv_set
from .telegram.forum import plain_name, wanted_topics
from .telegram.inbox import ActionError, Receiver
from .telegram.topics import CHAT, FRONT, SHARED, topics_for

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

INLINE_PLACEHOLDER = "Haber ara…"
# Konunun simgesi: önce konu adının başındaki emoji, sonra buradaki adaylar denenir. Telegram yalnızca
# kendi listesindeki emojilere izin verir; hiçbiri yoksa konu olduğu gibi kalır.
ICON_CANDIDATES = {
    FRONT: ["📰", "📣"],
    SHARED: ["🔗", "📣", "🗣", "👀"],
    CHAT: ["💬", "🗣"],
    "ai": ["🧠", "🤖", "🔬"],
    "tech": ["💻", "🛠", "⚙", "🖥", "📝"],
    "ai_models": ["🧠", "🔬", "🔭"],
    "ai_dev": ["🤖", "💡"],
    "software": ["💻", "📝"],
    "cloud_devops": ["☁", "⛅", "🛰", "🧮"],
    "security": ["🔐", "🔒", "🛡", "👮", "🪖"],
    "industry": ["🏢", "💼", "🏛", "📈"],
}
_VARIATION = "\ufe0f"


def _bare(emoji: str) -> str:
    return emoji.replace(_VARIATION, "")


def pick_icon(key: str, name: str, icons: dict[str, str]) -> str | None:
    """Konuya uygun simgenin kimliği; Telegram'ın listesinde uygun emoji yoksa None."""
    available = {_bare(emoji): emoji_id for emoji, emoji_id in icons.items()}
    leading = name.split(" ", 1)[0]
    for candidate in [leading, *ICON_CANDIDATES.get(key, [])]:
        if _bare(candidate) in available:
            return available[_bare(candidate)]
    return None


async def _marker(receiver: Receiver, chat_id: str, thread_id: int) -> int | None:
    """Sessiz bir işaret mesajı gönderip hemen siler; kimliği o andaki mesaj sırasını verir."""
    try:
        message_id = await receiver.send_now(chat_id, "·", thread_id=thread_id, silent=True)
        await receiver.delete_messages(chat_id, [message_id])
    except ActionError:
        return None
    return message_id


async def _clear_edit_notices(receiver: Receiver, chat_id: str, thread_id: int, before: int, edits: int) -> bool:
    """Konu düzenlemelerinin gruba bıraktığı "konu düzenlendi" servis mesajlarını siler.

    Telegram bu mesajların kimliğini vermez; iki işaret mesajının arasında kalan kimlikler kullanılır.
    Arada tam düzenleme sayısı kadar mesaj yoksa araya başka bir mesaj girmiştir: hangisinin bildirim
    olduğu bilinemeyeceği için hiçbirine dokunulmaz.
    """
    after = await _marker(receiver, chat_id, thread_id)
    notices = list(range(before + 1, after)) if after is not None else []
    if not notices or len(notices) != edits:
        return False
    try:
        await receiver.delete_messages(chat_id, notices)
    except ActionError:
        return False
    return True


async def apply_branding(ctx: Context, receiver: Receiver) -> str:
    """Logoyu ve konu simgelerini uygular, sohbet içi aramayı açar. Sonucu anlatan metni döner."""
    notes: list[str] = []
    outcome = {"bot_photo": False, "chat_photo": False, "icons": 0, "inline": False, "notices_cleared": False}
    chat_id = ctx.chat_id
    media = ctx.settings.data_dir / "media"

    if not brand.available():
        notes.append("⚠️ Görsel üretilemedi (Pillow kurulu değil); logo adımları atlandı.")
    else:
        try:
            await receiver.set_bot_photo(brand.save_logo(media / "logo-bot.jpg", "light"))
            outcome["bot_photo"] = True
            notes.append("✅ Botun profil fotoğrafı ayarlandı.")
        except (ActionError, OSError) as exc:
            notes.append(f"⚠️ Botun profil fotoğrafı ayarlanamadı: {html.escape(str(exc)[:120])}")
        group_logo = None
        try:
            group_logo = brand.save_logo(media / "logo-group.jpg", "dark")
            await receiver.set_chat_photo(chat_id, group_logo)
            outcome["chat_photo"] = True
            notes.append("✅ Grubun fotoğrafı ayarlandı.")
        except (ActionError, OSError):
            notes.append(
                "⚠️ Grubun fotoğrafı ayarlanamadı: botun <b>Grup bilgilerini değiştir</b> yetkisi yok. Yetkiyi verip "
                "komutu yeniden çalıştırın ya da gönderdiğim logoyu grubun fotoğrafı olarak elle seçin."
            )
            for admin_id in ctx.settings.admin_ids if group_logo else []:
                try:
                    await receiver.send_document(str(admin_id), group_logo, "Teknoloji Gazetesi grup logosu")
                except ActionError:
                    continue

    try:
        icons = await receiver.topic_icons()
    except ActionError:
        icons = {}
        notes.append("⚠️ Konu simgeleri alınamadı.")
    topics = topics_for(ctx.conn, chat_id)
    failed = 0
    front = topics.get(FRONT) or topics.get(CHAT)  # işaret mesajlarının gittiği konu
    before: int | None = None
    for topic in wanted_topics(ctx.app):
        row = topics.get(topic.key)
        icon_id = pick_icon(topic.key, topic.name, icons) if row is not None else None
        if icon_id is None or (row["icon_emoji_id"] == icon_id and row["name"] == plain_name(topic.name)):
            continue
        if before is None and front is not None and not outcome["icons"] and not failed:
            before = await _marker(receiver, chat_id, front["thread_id"])  # ilk düzenlemeden hemen önce
        try:
            # Simge emojiyi zaten gösterir; konu adı emojisiz yazılır.
            await receiver.edit_topic(chat_id, row["thread_id"], plain_name(topic.name), icon_id)
        except ActionError:
            failed += 1
            continue
        ctx.conn.execute(
            "UPDATE topics SET name = ?, icon_emoji_id = ? WHERE chat_id = ? AND key = ?",
            (plain_name(topic.name), icon_id, chat_id, topic.key),
        )
        outcome["icons"] += 1
    if outcome["icons"] and before is not None:
        outcome["notices_cleared"] = await _clear_edit_notices(
            receiver, chat_id, front["thread_id"], before, outcome["icons"]
        )
    if outcome["icons"]:
        notes.append(f"✅ {outcome['icons']} konunun simgesi ayarlandı.")
    if failed:
        notes.append(f"⚠️ {failed} konunun simgesi ayarlanamadı (botun 'konuları yönet' yetkisi gerekli).")
    if topics and not outcome["icons"] and not failed and icons:
        notes.append("Konu simgeleri zaten güncel.")

    try:
        username = await receiver.username()
        if username:
            kv_set(ctx.conn, BOT_USERNAME_KEY, username)
        await receiver.enable_inline(INLINE_PLACEHOLDER)
        outcome["inline"] = True
        notes.append(f"✅ Sohbet içi arama açık: herhangi bir sohbette <code>@{html.escape(username)} kelime</code> yazın.")
    except ActionError:
        notes.append("⚠️ Sohbet içi arama açılamadı; @BotFather'da /setinline ile açabilirsiniz.")

    log.info("branding applied", _event="brand.applied", **outcome, icons_failed=failed)
    return "\n".join(notes)
