"""Konulu grubun kurulumu: eksik konuları oluşturur, haber konularını üyelere kapatır ve botun
kapalı konuya yazabildiğini dener.

Yeniden çalıştırılabilir: var olan konulara dokunmaz, yalnızca eksikleri tamamlar. Akış sırasında
konu açıp kapatılmaz; salt okunur düzen yalnızca burada kurulur.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime

from ..config import TOPIC_ICON_COLORS, AppConfig
from ..observability import get_logger
from .topics import CHAT, FRONT, SHARED, save_topic, set_closed, topics_for

log = get_logger(__name__)

PROBE_TEXT = "newsbot kurulum denemesi (birazdan silinecek)"


@dataclass
class WantedTopic:
    key: str
    name: str
    icon_color: int
    read_only: bool  # haber konusu: üyelere kapatılır


@dataclass
class SetupReport:
    ok: bool = False
    problem: str | None = None  # kurulum yapılamadıysa kullanıcıya gösterilecek açıklama
    created: list[str] = field(default_factory=list)
    renamed: list[str] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    reopened: list[str] = field(default_factory=list)
    # None: denenmedi; True: bot kapalı konuya yazabiliyor; False: yazamıyor (konular açık bırakıldı)
    can_post_when_closed: bool | None = None
    general_hidden: bool = False
    deleted: list[str] = field(default_factory=list)  # artık istenmeyen ve silinen konular


def wanted_topics(app: AppConfig) -> list[WantedTopic]:
    """Sırayla: Manşet (varsa), haber konuları, Linkler, Sohbet."""
    front = [WantedTopic(FRONT, app.front_topic_name, TOPIC_ICON_COLORS[1], read_only=True)] if app.front_topic_name else []
    return [
        *front,
        *(WantedTopic(key, name, color, read_only=True) for key, name, color in app.news_topic_list),
        # Linkler'e kartları bot koyar (üyeler linki asistana gönderir); konu üyelere kapalıdır.
        WantedTopic(SHARED, app.shared_topic_name, TOPIC_ICON_COLORS[4], read_only=True),
        WantedTopic(CHAT, app.chat_topic_name, TOPIC_ICON_COLORS[3], read_only=False),
    ]


def plain_name(name: str) -> str:
    """Konu adının başındaki emoji olmadan hali ("📰 Manşet" -> "Manşet"). Konunun simgesi
    ayarlıysa ad böyle yazılır; emoji iki kez görünmez."""
    head, _, rest = name.partition(" ")
    return rest.strip() if rest and not any(char.isalnum() for char in head) else name


def tg_chat(chat_id: str) -> int | str:
    return int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id


async def setup_forum(
    bot, conn: sqlite3.Connection, app: AppConfig, chat_id: str, now: datetime, *, close: bool = True,
    prune: bool = False,
) -> SetupReport:
    """`bot` bir aiogram Bot'udur. Telegram hataları yakalanıp rapora yazılır; çağıran tek satır loglar.
    `prune`: kayıtlı olup artık istenmeyen konuları (ör. kaldırılan bölümler) içindeki mesajlarla
    birlikte siler. Geri alınamaz; yalnızca açıkça istendiğinde çalışır."""
    from aiogram.exceptions import TelegramAPIError, TelegramBadRequest

    report = SetupReport()
    chat = tg_chat(chat_id)
    try:
        me = await bot.get_me()
        info = await bot.get_chat(chat)
        if not getattr(info, "is_forum", False):
            report.problem = (
                "Bu sohbette konular açık değil. Telegram'da grup ayarlarından 'Konular' (Topics) seçeneğini "
                "açın; sohbet bir kanalsa konular kullanılamaz, bir grup oluşturmanız gerekir."
            )
            return report
        member = await bot.get_chat_member(chat, me.id)
        if member.status != "creator" and not getattr(member, "can_manage_topics", False):
            report.problem = "Bot bu grupta yönetici değil ya da 'Konuları yönet' yetkisi yok."
            return report

        existing = topics_for(conn, chat_id)
        for topic in wanted_topics(app):
            row = existing.get(topic.key)
            if row is None:
                created = await bot.create_forum_topic(chat, topic.name, icon_color=topic.icon_color)
                save_topic(conn, chat_id, topic.key, created.message_thread_id, topic.name, now)
                report.created.append(topic.key)
            elif row["name"] != (name := plain_name(topic.name) if row["icon_emoji_id"] else topic.name):
                await _ignore_not_modified(bot.edit_forum_topic(chat, row["thread_id"], name=name))
                conn.execute("UPDATE topics SET name = ? WHERE chat_id = ? AND key = ?", (name, chat_id, topic.key))
                report.renamed.append(topic.key)

        if prune:
            await _prune(bot, conn, app, chat_id, report)
        report.general_hidden = await _hide_general(bot, chat)
        if close:
            await _close_and_probe(bot, conn, app, chat_id, report)
        report.ok = True
    except TelegramBadRequest as exc:
        report.problem = f"Telegram isteği reddetti: {exc.message}"
    except TelegramAPIError as exc:
        report.problem = f"Telegram hatası: {exc}"
    finally:
        log.info(
            "forum setup finished",
            _event="forum.setup",
            ok=report.ok,
            created=len(report.created),
            renamed=len(report.renamed),
            deleted=len(report.deleted),
            closed=len(report.closed),
            reopened=len(report.reopened),
            can_post_when_closed=report.can_post_when_closed,
        )
    return report


async def _prune(bot, conn: sqlite3.Connection, app: AppConfig, chat_id: str, report: SetupReport) -> None:
    """Artık istenmeyen konuları siler. Telegram'da zaten silinmiş konunun yalnızca kaydı silinir."""
    from aiogram.exceptions import TelegramBadRequest

    chat = tg_chat(chat_id)
    wanted = {topic.key for topic in wanted_topics(app)}
    for key, row in topics_for(conn, chat_id).items():
        if key in wanted:
            continue
        try:
            await bot.delete_forum_topic(chat, row["thread_id"])
        except TelegramBadRequest as exc:
            if "TOPIC_ID_INVALID" not in exc.message.upper() and "NOT FOUND" not in exc.message.upper():
                raise
        conn.execute("DELETE FROM topics WHERE chat_id = ? AND key = ?", (chat_id, key))
        report.deleted.append(key)


async def _close_and_probe(bot, conn: sqlite3.Connection, app: AppConfig, chat_id: str, report: SetupReport) -> None:
    """Haber konularını kapatır, sonra kapalı bir konuya yazmayı dener. Bot yazamıyorsa konuları
    yeniden açar: salt okunur ama boş bir gazete, açık ve çalışan bir gazeteden kötüdür."""
    from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

    chat = tg_chat(chat_id)
    topics = topics_for(conn, chat_id)
    read_only = [topic.key for topic in wanted_topics(app) if topic.read_only and topic.key in topics]
    for key in read_only:
        if not topics[key]["closed"]:
            await _ignore_not_modified(bot.close_forum_topic(chat, topics[key]["thread_id"]))
            set_closed(conn, chat_id, key, True)
            report.closed.append(key)
    if not read_only:
        return

    # Deneme, bildirim üretmemesi için sessizce ve Manşet dışındaki bir konuda yapılır.
    probe_key = next((key for key in read_only if key != FRONT), read_only[0])
    try:
        message = await bot.send_message(
            chat, PROBE_TEXT, message_thread_id=topics[probe_key]["thread_id"], disable_notification=True
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        report.can_post_when_closed = False
        for key in read_only:
            await _ignore_not_modified(bot.reopen_forum_topic(chat, topics[key]["thread_id"]))
            set_closed(conn, chat_id, key, False)
            report.reopened.append(key)
        return
    report.can_post_when_closed = True
    await bot.delete_message(chat, message.message_id)


async def _hide_general(bot, chat: int | str) -> bool:
    """Varsayılan 'Genel' konusu gizlenir; gazetede kullanılmaz."""
    from aiogram.exceptions import TelegramBadRequest

    try:
        await bot.hide_general_forum_topic(chat)
    except TelegramBadRequest as exc:
        return "not_modified" in exc.message.lower().replace(" ", "_")  # zaten gizliyse sorun değil
    return True


async def _ignore_not_modified(call) -> None:
    """Konu zaten istenen durumdaysa Telegram 'not modified' döner; bu bir hata değildir."""
    from aiogram.exceptions import TelegramBadRequest

    try:
        await call
    except TelegramBadRequest as exc:
        if "not_modified" not in exc.message.lower().replace(" ", "_"):
            raise
