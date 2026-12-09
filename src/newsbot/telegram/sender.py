"""Outbox'ın Telegram'a boşaltılması.

Her mesaj tekil `dedup_key` ile bir kez kuyruğa girer. Satır gönderimden önce `sending`
olarak işaretlenir; süreç o sırada çökerse satır `unknown` olur ve yeniden gönderilmez
(en fazla bir kez teslim). Açıkça başarısız olan gönderimler yeniden denenir.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

from ..clock import Clock, from_iso, to_iso
from ..db import kv_get, kv_set
from ..observability import alert_admin, get_logger
from .format import strip_tags
from .keyboard import Buttons, load, to_markup

log = get_logger(__name__)

PAUSED_UNTIL_KEY = "telegram_paused_until"
# Telegram bir grupta dakikada en fazla 20 bot mesajına izin verir: 3,2 sn arayla dakikada 18-19.
SEND_INTERVAL_SECONDS = 3.2
MAX_ATTEMPTS = 10
FETCH_LIMIT = 60  # bekleyen (vadesi gelmemiş) satırlar gönderilecekleri pencereden itmesin
MAX_SENDS_PER_DRAIN = 12  # döngü süresini sınırlar (~40 sn)
# Gönderim önceliği: yönetici uyarısı, önemli duyuru, günlük özet, bölüm gönderileri.
_KIND_PRIORITY = (
    "CASE kind WHEN 'admin' THEN 0 WHEN 'headline' THEN 1 WHEN 'instant' THEN 1 WHEN 'reply' THEN 1 "
    "WHEN 'digest' THEN 2 ELSE 3 END"
)

# Konu ya da yetki sorunu bildiren "bad request" yanıtları. Bunlar biçim hatası değildir: mesaj
# düz metne çevrilip yeniden denenmez, gönderim duraklatılır ve mesaj kuyrukta kalır.
_ACCESS_ERROR_MARKERS = (
    "thread not found",
    "topic_closed",
    "topic closed",
    "topic_deleted",
    "topic deleted",
    "not enough rights",
    "have no rights",
    "chat_write_forbidden",
    "chat_restricted",
    "need administrator rights",
)


def is_access_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _ACCESS_ERROR_MARKERS)


class SendRetryAfter(Exception):
    def __init__(self, retry_after: float) -> None:
        super().__init__("flood control")
        self.retry_after = retry_after


class SendBadRequest(Exception):
    """Telegram mesajı reddetti (çoğunlukla HTML ayrıştırma hatası)."""


class SendForbidden(Exception):
    """Bot sohbetten çıkarılmış, yetkisi alınmış ya da hedef konu kapalı / silinmiş."""


class SendTemporaryError(Exception):
    """Mesajın gönderilmediği kesin; yeniden denenebilir."""


class SendAmbiguousError(Exception):
    """Mesajın gidip gitmediği bilinmiyor (ör. yanıt beklenirken zaman aşımı)."""


class Sender(Protocol):
    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        html: bool,
        preview_url: str | None,
        silent: bool,
        thread_id: int | None = None,
        reply_to: int | None = None,
        buttons: Buttons | None = None,
        large_preview: bool = False,
        photo: str | None = None,  # görsel dosyasının yolu; metin başlık olur
        rich_html: str | None = None,  # zengin mesaj içeriği; metnin yerine gönderilir
        poll: dict | None = None,  # {"question", "options", "multiple"}; metin yok sayılır
    ) -> int: ...


class AiogramSender:
    def __init__(self, token: str) -> None:
        from aiogram import Bot

        self.bot = Bot(token=token)

    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        html: bool,
        preview_url: str | None,
        silent: bool,
        thread_id: int | None = None,
        reply_to: int | None = None,
        buttons: Buttons | None = None,
        large_preview: bool = False,
        photo: str | None = None,
        rich_html: str | None = None,
        poll: dict | None = None,
    ) -> int:
        import aiohttp
        from aiogram import exceptions
        from aiogram.types import LinkPreviewOptions, ReplyParameters

        # Yanıtlanan mesaj silinmişse yanıt yine de (yanıtsız olarak) gönderilir.
        reply = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True) if reply_to else None

        if preview_url and large_preview:  # haberin görseli metnin üstünde, büyük
            preview = LinkPreviewOptions(url=preview_url, prefer_large_media=True, show_above_text=True)
        elif preview_url:
            preview = LinkPreviewOptions(url=preview_url, prefer_small_media=True)
        else:
            preview = LinkPreviewOptions(is_disabled=True)
        target = int(chat_id) if chat_id.lstrip("-").isdigit() else chat_id
        common = {"disable_notification": silent, "message_thread_id": thread_id, "reply_parameters": reply}
        try:
            if poll is not None:
                from aiogram.types import InputPollOption

                message = await self.bot.send_poll(
                    chat_id=target, question=poll["question"],
                    options=[InputPollOption(text=option) for option in poll["options"]],
                    is_anonymous=True, allows_multiple_answers=bool(poll.get("multiple")), **common,
                )
            elif rich_html is not None:
                from aiogram.types import InputRichMessage

                message = await self.bot.send_rich_message(
                    chat_id=target, rich_message=InputRichMessage(html=rich_html), reply_markup=to_markup(buttons), **common,
                )
            elif photo is not None:
                from aiogram.types import FSInputFile

                message = await self.bot.send_photo(
                    chat_id=target, photo=FSInputFile(photo), caption=text, parse_mode="HTML" if html else None,
                    reply_markup=to_markup(buttons), **common,
                )
            else:
                message = await self.bot.send_message(
                    chat_id=target, text=text, parse_mode="HTML" if html else None, link_preview_options=preview,
                    reply_markup=to_markup(buttons), **common,
                )
        except FileNotFoundError as exc:
            raise SendBadRequest("photo file missing") from exc  # görsel yoksa mesaj görselsiz gider
        except exceptions.TelegramRetryAfter as exc:
            raise SendRetryAfter(float(exc.retry_after)) from exc
        except exceptions.TelegramBadRequest as exc:
            if is_access_error(exc.message):
                raise SendForbidden(exc.message) from exc
            raise SendBadRequest(exc.message) from exc
        except (exceptions.TelegramForbiddenError, exceptions.TelegramUnauthorizedError) as exc:
            raise SendForbidden(exc.message) from exc
        except exceptions.TelegramServerError as exc:
            raise SendTemporaryError(exc.message) from exc
        except exceptions.TelegramNetworkError as exc:
            # Bağlantı hiç kurulamadıysa mesaj gitmemiştir; diğer ağ hatalarında durum belirsizdir.
            # aiogram asıl hatayı `__cause__` olarak bağlamaz; adı mesajın başında ya da `__context__`'tedir.
            cause = exc.__cause__ or exc.__context__
            if isinstance(cause, aiohttp.ClientConnectorError) or exc.message.startswith("ClientConnectorError"):
                raise SendTemporaryError("bağlantı kurulamadı") from exc
            raise SendAmbiguousError(exc.message[:120]) from exc
        return message.message_id

    async def close(self) -> None:
        await self.bot.session.close()


class DrySender:
    """Göndermek yerine mesajı ekrana yazar (kuru çalıştırma)."""

    def __init__(self, write: Callable[[str], None] = print) -> None:
        self._write = write
        self._next_id = 1

    async def send(
        self,
        chat_id: str,
        text: str,
        *,
        html: bool,
        preview_url: str | None,
        silent: bool,
        thread_id: int | None = None,
        reply_to: int | None = None,
        buttons: Buttons | None = None,
        large_preview: bool = False,
        photo: str | None = None,
        rich_html: str | None = None,
        poll: dict | None = None,
    ) -> int:
        if poll is not None:
            text = "\n".join([f"[anket] {poll['question']}", *(f"  ( ) {option}" for option in poll["options"])])
        flags = ", ".join(filter(None, [
            "sessiz" if silent else "bildirimli",
            "kapak görseli" if photo else "",
            "zengin mesaj" if rich_html else "",
            ("görsel" if large_preview else "önizleme") if preview_url else "",
            f"yanıt: {reply_to}" if reply_to else "",
        ]))
        target = f"{chat_id} / konu {thread_id}" if thread_id else chat_id
        keys = "\n".join("  ".join(f"[{button['text']}]" for button in row) for row in buttons or [])
        self._write(f"\n----- {target} ({flags}) -----\n{text}\n{keys}\n" if keys else f"\n----- {target} ({flags}) -----\n{text}\n")
        self._next_id += 1
        return self._next_id - 1

    async def close(self) -> None:
        return None


@dataclass
class DrainStats:
    sent: int = 0
    retry_later: int = 0
    failed: int = 0
    unknown: int = 0


def recover_interrupted(conn: sqlite3.Connection) -> int:
    """Başlangıçta: gönderim sırasında yarıda kalmış satırlar `unknown` olur, yeniden gönderilmez."""
    cursor = conn.execute("UPDATE outbox SET state = 'unknown', error = 'interrupted' WHERE state = 'sending'")
    return cursor.rowcount


async def drain_outbox(
    conn: sqlite3.Connection,
    sender: Sender,
    clock: Clock,
    *,
    admin_ids: list[int],
    tz,
    dry_run: bool = False,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> DrainStats:
    stats = DrainStats()
    now = clock.now()
    # Duraklatma sohbet gönderimlerini durdurur; yönetici uyarıları ayrı sohbete gittiği için sürer
    # (yoksa "gönderemiyorum" uyarısının kendisi de duraklatmaya takılır).
    paused = _paused(conn, now)

    rows = conn.execute(
        f"SELECT * FROM outbox WHERE state = 'pending' ORDER BY {_KIND_PRIORITY}, id LIMIT ?", (FETCH_LIMIT,)
    ).fetchall()
    now_iso = to_iso(now)
    waiting_groups: set[str] = set()  # bir parçası bekleyen özetler: sonraki parçaları öne geçemez
    attempts = 0

    for row in rows:
        if attempts >= MAX_SENDS_PER_DRAIN:
            break
        if paused and row["kind"] != "admin":
            continue
        group = _order_group(row)
        if group in waiting_groups:
            continue
        if row["not_before"] and row["not_before"] > now_iso:
            waiting_groups.add(group)
            continue
        if attempts:
            await sleep(SEND_INTERVAL_SECONDS)
        attempts += 1
        outcome = await _send_one(conn, sender, clock, row, admin_ids=admin_ids, tz=tz, dry_run=dry_run)
        if outcome == "sent":
            stats.sent += 1
        elif outcome == "retry_later":
            stats.retry_later += 1
            paused = _paused(conn, clock.now())
            waiting_groups.add(group)
        elif outcome == "unknown":
            stats.unknown += 1
        elif outcome == "skipped":
            attempts -= 1  # gönderim yapılmadı; sınırdan ve beklemeden sayılmaz
        else:
            stats.failed += 1
    return stats


def _paused(conn: sqlite3.Connection, now) -> bool:
    paused_until = kv_get(conn, PAUSED_UNTIL_KEY)
    return bool(paused_until) and from_iso(paused_until) > now


def _order_group(row: sqlite3.Row) -> str:
    """Kendi içinde sırası korunması gereken mesajlar: aynı günün özet parçaları."""
    if row["kind"] == "digest":
        return row["dedup_key"].rsplit(":", 1)[0]
    return row["dedup_key"]


async def _send_one(
    conn: sqlite3.Connection, sender: Sender, clock: Clock, row: sqlite3.Row, *, admin_ids: list[int], tz, dry_run: bool
) -> str:
    # Satır yalnızca hâlâ bekliyorsa alınır: liste okunduktan sonra başka bir süreç göndermişse
    # (aynı veritabanında yanlışlıkla ikinci bir süreç) mesaj ikinci kez gönderilmez.
    claimed = conn.execute(
        "UPDATE outbox SET state = 'sending', attempts = attempts + 1 WHERE id = ? AND state = 'pending'",
        (row["id"],),
    ).rowcount
    if not claimed:
        log.warning("outbox row already taken", _event="telegram.send_skipped", outbox_id=row["id"], kind=row["kind"])
        return "skipped"
    attempts = row["attempts"] + 1
    started = time.monotonic()
    outcome = "unknown"
    silent, thread_id, reply_to = bool(row["silent"]), row["thread_id"], row["reply_to"]
    buttons = load(row["buttons_json"])
    common = {"silent": silent, "thread_id": thread_id, "reply_to": reply_to, "buttons": buttons}
    poll = json.loads(row["poll_json"]) if row["poll_json"] else None
    # Sırayla denenecek biçimler; Telegram biçimi reddederse bir sonrakine geçilir: görselli ya da
    # zengin mesaj -> klasik HTML -> düz metin. Anketin yedeği yoktur.
    variants: list[dict] = [{
        "text": row["text_html"], "html": True, "preview_url": row["preview_url"],
        "large_preview": bool(row["preview_large"]), "photo": row["photo_path"], "rich_html": row["rich_html"], "poll": poll,
    }]
    if poll is None:
        if row["photo_path"] or row["rich_html"]:
            variants.append({"text": row["text_html"], "html": True, "preview_url": None})
        variants.append({"text": strip_tags(row["text_html"]), "html": False, "preview_url": None, "plain": True})
    try:
        for index, variant in enumerate(variants):
            plain = variant.pop("plain", False)
            try:
                message_id = await sender.send(row["chat_id"], variant.pop("text"), **variant, **common)
            except SendBadRequest:
                if index == len(variants) - 1:
                    raise
                continue
            if plain:
                alert_admin(conn, admin_ids, "html_rejected", "Bir mesajın HTML biçimi reddedildi; düz metin gönderildi.", clock.now(), tz)
            break
        conn.execute(
            "UPDATE outbox SET state = ?, tg_message_id = ?, sent_at = ?, error = NULL WHERE id = ?",
            ("dry" if dry_run else "sent", message_id, to_iso(clock.now()), row["id"]),
        )
        if row["cleanup_minutes"] and not dry_run:  # kısa ömürlü mesaj: zamanı gelince silinir
            conn.execute(
                "INSERT OR IGNORE INTO cleanup (chat_id, message_id, delete_at) VALUES (?, ?, ?)",
                (row["chat_id"], message_id, to_iso(clock.now() + timedelta(minutes=row["cleanup_minutes"]))),
            )
        outcome = "sent"
    except SendRetryAfter as exc:
        # Hız sınırı sohbetin tamamı için geçerlidir: süre dolana kadar başka mesaj da denenmez.
        resume_at = clock.now() + timedelta(seconds=exc.retry_after + 1)
        if row["kind"] != "admin":
            kv_set(conn, PAUSED_UNTIL_KEY, to_iso(resume_at))
        _retry_later(conn, row["id"], resume_at, "flood_control")
        outcome = "retry_later"
    except SendForbidden as exc:
        if row["kind"] == "admin" or not str(row["chat_id"]).startswith("-"):
            # Özel sohbet: kişi bota hiç yazmamış ya da botu engellemiş. Yalnızca bu mesaj düşer; grup
            # gönderimi bundan etkilenmemeli.
            conn.execute("UPDATE outbox SET state = 'failed', error = ? WHERE id = ?", (f"forbidden: {exc}", row["id"]))
            outcome = "failed"
            return outcome
        kv_set(conn, PAUSED_UNTIL_KEY, to_iso(clock.now() + timedelta(hours=1)))
        _retry_later(conn, row["id"], clock.now() + timedelta(hours=1), f"forbidden: {exc}")
        alert_admin(
            conn, admin_ids, "forbidden",
            "Bot mesaj gönderemiyor: yetkisi yok, sohbetten çıkarılmış ya da hedef konu kapalı / silinmiş. "
            "Gönderim 1 saat duraklatıldı; mesajlar kuyrukta bekliyor.",
            clock.now(), tz,
        )
        outcome = "retry_later"
    except SendTemporaryError as exc:
        if attempts >= MAX_ATTEMPTS:
            conn.execute("UPDATE outbox SET state = 'failed', error = ? WHERE id = ?", (str(exc), row["id"]))
            outcome = "failed"
        else:
            _retry_later(conn, row["id"], clock.now() + timedelta(seconds=min(60 * attempts, 600)), str(exc))
            outcome = "retry_later"
    except SendAmbiguousError as exc:
        conn.execute("UPDATE outbox SET state = 'unknown', error = ? WHERE id = ?", (str(exc), row["id"]))
        alert_admin(conn, admin_ids, "send_unknown", "Bir mesajın gönderilip gönderilmediği doğrulanamadı; yeniden gönderilmedi.", clock.now(), tz)
        outcome = "unknown"
    except SendBadRequest as exc:
        conn.execute("UPDATE outbox SET state = 'failed', error = ? WHERE id = ?", (str(exc), row["id"]))
        outcome = "failed"
    finally:
        # Beklenmeyen istisnada satır 'sending' kalır ve yeniden başlatmada 'unknown' olur.
        log.info(
            "telegram message processed",
            _event="telegram.send",
            outbox_id=row["id"],
            kind=row["kind"],
            thread_id=thread_id,
            outcome=outcome,
            form="poll" if poll else "rich" if row["rich_html"] else "photo" if row["photo_path"] else "text",
            attempt=attempts,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
    return outcome


def _retry_later(conn: sqlite3.Connection, outbox_id: int, not_before, error: str) -> None:
    conn.execute(
        "UPDATE outbox SET state = 'pending', not_before = ?, error = ? WHERE id = ?",
        (to_iso(not_before), error, outbox_id),
    )
