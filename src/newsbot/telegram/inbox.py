"""Gelen Telegram güncellemeleri (getUpdates) ve botun etkileşimli işlemleri.

Bot şunları dinler: mesajlar (kişisel asistana özelden yazılanlar; grupta servis bildirimleri ve yazılan
komutlar), düğme tıklamaları, gönderilere verilen tepkiler, sohbet içi aramalar ("@bot kelime") ve gruba
katılan / ayrılan üyeler. Web sunucusu gerekmez; süreç Telegram'a kendisi sorar. Aynı bot için aynı anda tek süreç dinleyebilir (Telegram ikincisine 409 döner).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .keyboard import Buttons, to_markup

UPDATE_OFFSET_KEY = "tg_update_offset"
MAX_TEXT_CHARS = 4000
# Tepkiler ve üyelik değişiklikleri varsayılan listede yoktur; açıkça istenir.
ALLOWED_UPDATES = ["message", "callback_query", "message_reaction", "inline_query", "chat_member"]
MEMBER_STATUSES = ("creator", "administrator", "member", "restricted")
# Grubu kalabalıklaştıran servis mesajları (alan adı -> tür). "Konu oluşturuldu" mesajı konunun
# kendisidir; silinirse konu da silinir, bu yüzden listede yoktur.
SERVICE_FIELDS = {
    "new_chat_members": "joined",
    "left_chat_member": "left",
    "pinned_message": "pinned",
    "forum_topic_edited": "topic_edited",
    "forum_topic_closed": "topic_closed",
    "forum_topic_reopened": "topic_reopened",
    "general_forum_topic_hidden": "general_hidden",
    "general_forum_topic_unhidden": "general_unhidden",
}


class ReceiveError(Exception):
    """Güncellemeler alınamadı (ağ hatası ya da başka bir süreç aynı botu dinliyor)."""


class ActionError(Exception):
    """Etkileşimli bir Telegram işlemi (düzenleme, sabitleme, üyelik sorgusu...) başarısız oldu."""


@dataclass(frozen=True)
class IncomingMessage:
    update_id: int
    chat_id: str
    chat_type: str  # private | group | supergroup | channel
    message_id: int
    thread_id: int | None  # konulu grupta mesajın konusu
    user_id: int | None
    user_name: str
    is_bot: bool
    text: str
    urls: tuple[str, ...] = ()
    service: str | None = None  # servis mesajının türü (katılım, sabitleme...); normal mesajda None


@dataclass(frozen=True)
class IncomingCallback:
    """Bir mesajın altındaki düğmeye basıldı."""

    update_id: int
    callback_id: str
    chat_id: str
    chat_type: str
    message_id: int
    user_id: int
    user_name: str
    data: str


@dataclass(frozen=True)
class IncomingReaction:
    """Bir mesaja verilen tepki değişti. `emojis` boşsa tepki geri alınmıştır."""

    update_id: int
    chat_id: str
    message_id: int
    user_id: int | None  # anonim tepkide None
    emojis: tuple[str, ...] = ()


@dataclass(frozen=True)
class IncomingInline:
    """Bir üye herhangi bir sohbette "@bot kelime" yazarak arşivde arıyor."""

    update_id: int
    query_id: str
    user_id: int
    query: str


@dataclass(frozen=True)
class IncomingMembership:
    """Bir kullanıcının gruptaki üyeliği değişti (katıldı ya da ayrıldı)."""

    update_id: int
    chat_id: str
    user_id: int
    user_name: str
    is_bot: bool
    joined: bool  # False: ayrıldı ya da çıkarıldı


Event = IncomingMessage | IncomingCallback | IncomingReaction | IncomingInline | IncomingMembership


class Receiver(Protocol):
    async def get_updates(self, offset: int | None, timeout: int) -> tuple[list[Event], int | None]:
        """(olaylar, sonraki offset) döner; yeni güncelleme yoksa offset None'dır."""
        ...

    async def register_commands(self, chat_ids: list[int], commands: list[tuple[str, str]]) -> None: ...
    async def register_default_commands(self, commands: list[tuple[str, str]]) -> None: ...
    async def answer_callback(self, callback_id: str, text: str = "", alert: bool = False, url: str | None = None) -> None: ...
    async def answer_inline(self, query_id: str, results: list[dict]) -> None: ...
    async def send_ephemeral(self, callback_id: str, rich_html: str, buttons: Buttons | None = None) -> None: ...
    async def stop_poll(self, chat_id: str, message_id: int) -> list[int]: ...
    async def enable_inline(self, placeholder: str) -> None: ...
    async def set_bot_photo(self, path: Path) -> None: ...
    async def set_chat_photo(self, chat_id: str, path: Path) -> None: ...
    async def topic_icons(self) -> dict[str, str]: ...
    async def edit_topic(self, chat_id: str, thread_id: int, name: str, icon_emoji_id: str | None = None) -> None: ...
    async def delete_messages(self, chat_id: str, message_ids: list[int]) -> None: ...
    async def edit_message(self, chat_id: str, message_id: int, text: str, buttons: Buttons | None = None) -> None: ...
    async def chat_admins(self, chat_id: str) -> dict[int, str]: ...
    async def member_status(self, chat_id: str, user_id: int) -> str: ...
    async def send_now(
        self, chat_id: str, text: str, *, thread_id: int | None = None, buttons: Buttons | None = None, silent: bool = False
    ) -> int: ...
    async def pin(self, chat_id: str, message_id: int) -> None: ...
    async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None: ...
    async def set_profile(self, description: str, short_description: str) -> None: ...
    async def set_name(self, name: str) -> None: ...
    async def username(self) -> str: ...
    async def bot_id(self) -> int: ...


def _chat(chat_id: str) -> int | str:
    return int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id


class AiogramReceiver:
    def __init__(self, bot) -> None:
        self._bot = bot

    async def get_updates(self, offset: int | None, timeout: int) -> tuple[list[Event], int | None]:
        from aiogram.exceptions import TelegramAPIError

        try:
            updates = await self._bot.get_updates(
                offset=offset, timeout=timeout, allowed_updates=ALLOWED_UPDATES, request_timeout=timeout + 15
            )
        except TelegramAPIError as exc:
            raise ReceiveError(type(exc).__name__) from exc
        except (TimeoutError, OSError) as exc:
            raise ReceiveError(type(exc).__name__) from exc
        if not updates:
            return [], None
        events = [parsed for update in updates if (parsed := _parse(update)) is not None]
        return events, updates[-1].update_id + 1

    async def _call(self, method, *args, **kwargs):
        from aiogram.exceptions import TelegramAPIError

        try:
            return await method(*args, **kwargs)
        except TelegramAPIError as exc:
            raise ActionError(f"{type(exc).__name__}: {str(exc)[:200]}") from exc
        except (TimeoutError, OSError) as exc:
            raise ActionError(type(exc).__name__) from exc

    async def register_commands(self, chat_ids: list[int], commands: list[tuple[str, str]]) -> None:
        """Komut menüsünü yalnızca verilen kişilerin özel sohbetinde gösterir."""
        from aiogram.types import BotCommand, BotCommandScopeChat

        menu = [BotCommand(command=name, description=description) for name, description in commands]
        for chat_id in chat_ids:
            try:
                await self._call(self._bot.set_my_commands, menu, scope=BotCommandScopeChat(chat_id=chat_id))
            except ActionError:
                continue  # kişi bota henüz yazmamış olabilir; menü olmadan da komutlar çalışır

    async def register_default_commands(self, commands: list[tuple[str, str]]) -> None:
        """Herkesin özel sohbette gördüğü komut menüsü (üye komutları). Grupta menü boştur: grupta "/"
        yazana komut önerilmez; bu işler kişisel asistanda yapılır."""
        from aiogram.types import BotCommand, BotCommandScopeAllGroupChats, BotCommandScopeAllPrivateChats, BotCommandScopeDefault

        menu = [BotCommand(command=name, description=description) for name, description in commands]
        await self._call(self._bot.set_my_commands, menu, scope=BotCommandScopeAllPrivateChats())
        for scope in (BotCommandScopeAllGroupChats(), BotCommandScopeDefault()):
            await self._call(self._bot.delete_my_commands, scope=scope)

    async def answer_callback(self, callback_id: str, text: str = "", alert: bool = False, url: str | None = None) -> None:
        await self._call(self._bot.answer_callback_query, callback_id, text=text[:190] or None, show_alert=alert, url=url)

    async def answer_inline(self, query_id: str, results: list[dict]) -> None:
        """Sohbet içi arama sonuçları: her biri {id, title, description, text, url}. Sonuçlar kişiye
        özeldir (yalnızca üyeler sonuç alır) ve kısa süre önbellekte kalır."""
        from aiogram.types import InlineQueryResultArticle, InputTextMessageContent, LinkPreviewOptions

        articles = [
            InlineQueryResultArticle(
                id=item["id"], title=item["title"], description=item.get("description") or None,
                input_message_content=InputTextMessageContent(
                    message_text=item["text"], parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True)
                ),
                reply_markup=to_markup(item.get("buttons")),
            )
            for item in results
        ]
        await self._call(self._bot.answer_inline_query, query_id, articles, cache_time=30, is_personal=True)

    async def send_ephemeral(self, callback_id: str, rich_html: str, buttons: Buttons | None = None) -> None:
        """Düğmeye basan kişiye, yalnızca onun gördüğü bir zengin mesaj gönderir (aynı sohbette)."""
        from aiogram.types import EphemeralMessageParameters, InputRichMessage

        await self._call(
            self._bot.send_rich_message, chat_id=None, rich_message=InputRichMessage(html=rich_html),
            ephemeral_message_parameters=EphemeralMessageParameters(callback_query_id=callback_id),
            reply_markup=to_markup(buttons),
        )

    async def stop_poll(self, chat_id: str, message_id: int) -> list[int]:
        """Anketi kapatır; seçeneklerin aldığı oyları sırayla döner."""
        poll = await self._call(self._bot.stop_poll, _chat(chat_id), message_id)
        return [option.voter_count for option in poll.options]

    async def enable_inline(self, placeholder: str) -> None:
        await self._call(self._bot.set_my_settings, supports_inline_queries=True, inline_query_placeholder=placeholder)

    async def set_bot_photo(self, path: Path) -> None:
        from aiogram.types import FSInputFile, InputProfilePhotoStatic

        await self._call(self._bot.set_my_profile_photo, InputProfilePhotoStatic(photo=FSInputFile(path)))

    async def set_chat_photo(self, chat_id: str, path: Path) -> None:
        from aiogram.types import FSInputFile

        await self._call(self._bot.set_chat_photo, _chat(chat_id), FSInputFile(path))

    async def topic_icons(self) -> dict[str, str]:
        """Konu simgesi olarak kullanılabilen emojiler: {emoji: kimlik}."""
        stickers = await self._call(self._bot.get_forum_topic_icon_stickers)
        return {sticker.emoji: sticker.custom_emoji_id for sticker in stickers if sticker.emoji and sticker.custom_emoji_id}

    async def edit_topic(self, chat_id: str, thread_id: int, name: str, icon_emoji_id: str | None = None) -> None:
        try:
            await self._call(
                self._bot.edit_forum_topic, _chat(chat_id), thread_id, name=name, icon_custom_emoji_id=icon_emoji_id
            )
        except ActionError as exc:
            if "not_modified" not in str(exc).lower().replace(" ", "_"):  # zaten istenen durumda
                raise

    async def delete_messages(self, chat_id: str, message_ids: list[int]) -> None:
        for start in range(0, len(message_ids), 100):  # Telegram tek istekte en fazla 100 mesaj siler
            await self._call(self._bot.delete_messages, _chat(chat_id), message_ids[start:start + 100])

    async def edit_message(self, chat_id: str, message_id: int, text: str, buttons: Buttons | None = None) -> None:
        from aiogram.types import LinkPreviewOptions

        try:
            await self._call(
                self._bot.edit_message_text, text=text, chat_id=_chat(chat_id), message_id=message_id,
                parse_mode="HTML", link_preview_options=LinkPreviewOptions(is_disabled=True), reply_markup=to_markup(buttons),
            )
        except ActionError as exc:
            if "not modified" not in str(exc):  # aynı içerikle düzenleme hata değildir
                raise

    async def chat_admins(self, chat_id: str) -> dict[int, str]:
        members = await self._call(self._bot.get_chat_administrators, _chat(chat_id))
        return {member.user.id: member.status for member in members if not member.user.is_bot}

    async def member_status(self, chat_id: str, user_id: int) -> str:
        member = await self._call(self._bot.get_chat_member, _chat(chat_id), user_id)
        if member.status == "restricted" and not getattr(member, "is_member", True):
            return "left"
        return member.status

    async def send_now(
        self, chat_id: str, text: str, *, thread_id: int | None = None, buttons: Buttons | None = None, silent: bool = False
    ) -> int:
        from aiogram.types import LinkPreviewOptions

        message = await self._call(
            self._bot.send_message, chat_id=_chat(chat_id), text=text, parse_mode="HTML", message_thread_id=thread_id,
            link_preview_options=LinkPreviewOptions(is_disabled=True), reply_markup=to_markup(buttons),
            disable_notification=silent,
        )
        return message.message_id

    async def pin(self, chat_id: str, message_id: int) -> None:
        await self._call(self._bot.pin_chat_message, _chat(chat_id), message_id, disable_notification=True)

    async def send_document(self, chat_id: str, path: Path, caption: str = "") -> None:
        from aiogram.types import FSInputFile

        await self._call(self._bot.send_document, _chat(chat_id), FSInputFile(path), caption=caption or None)

    async def set_profile(self, description: str, short_description: str) -> None:
        await self._call(self._bot.set_my_description, description=description)
        await self._call(self._bot.set_my_short_description, short_description=short_description)

    async def set_name(self, name: str) -> None:
        # Telegram ad değişikliğini sık yapılınca uzun süre reddeder; aynıysa istek atılmaz.
        current = await self._call(self._bot.get_my_name)
        if current.name != name:
            await self._call(self._bot.set_my_name, name=name)

    async def username(self) -> str:
        me = await self._call(self._bot.me)
        return me.username or ""

    async def bot_id(self) -> int:
        me = await self._call(self._bot.me)
        return me.id


def _name(user) -> str:
    return (user.first_name or "") if user else ""


def _is_member(member) -> bool:
    if member.status == "restricted":
        return bool(getattr(member, "is_member", False))
    return member.status in ("creator", "administrator", "member")


def _parse(update) -> Event | None:
    if update.inline_query is not None:
        query = update.inline_query
        return IncomingInline(
            update_id=update.update_id, query_id=query.id, user_id=query.from_user.id, query=(query.query or "")[:100]
        )
    if update.chat_member is not None:
        change = update.chat_member
        user = change.new_chat_member.user
        was = _is_member(change.old_chat_member)
        now = _is_member(change.new_chat_member)
        if was == now:
            return None  # yetki değişikliği gibi üyeliği etkilemeyen bir güncelleme
        return IncomingMembership(
            update_id=update.update_id, chat_id=str(change.chat.id), user_id=user.id, user_name=_name(user),
            is_bot=bool(user.is_bot), joined=now,
        )
    if update.callback_query is not None:
        query = update.callback_query
        if query.message is None or not query.data:
            return None
        return IncomingCallback(
            update_id=update.update_id, callback_id=query.id, chat_id=str(query.message.chat.id),
            chat_type=query.message.chat.type, message_id=query.message.message_id, user_id=query.from_user.id,
            user_name=_name(query.from_user), data=query.data,
        )
    if update.message_reaction is not None:
        reaction = update.message_reaction
        emojis = tuple(item.emoji for item in reaction.new_reaction if getattr(item, "emoji", None))
        return IncomingReaction(
            update_id=update.update_id, chat_id=str(reaction.chat.id), message_id=reaction.message_id,
            user_id=reaction.user.id if reaction.user and not reaction.user.is_bot else None, emojis=emojis,
        )
    message = update.message
    if message is None or message.chat is None:
        return None
    text = message.text or message.caption or ""
    entities = message.entities or message.caption_entities or []
    urls: list[str] = []
    for entity in entities:
        if entity.type == "text_link" and entity.url:
            urls.append(entity.url)
        elif entity.type == "url":
            urls.append(entity.extract_from(text))
    user = message.from_user
    return IncomingMessage(
        update_id=update.update_id,
        chat_id=str(message.chat.id),
        chat_type=message.chat.type,
        message_id=message.message_id,
        thread_id=message.message_thread_id if message.is_topic_message else None,
        user_id=user.id if user else None,
        user_name=_name(user),
        is_bot=bool(user and user.is_bot),
        text=text[:MAX_TEXT_CHARS],
        urls=tuple(dict.fromkeys(url.strip() for url in urls if url and url.strip())),
        service=next((kind for name, kind in SERVICE_FIELDS.items() if getattr(message, name, None)), None),
    )
