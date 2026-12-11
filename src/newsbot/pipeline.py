"""Tek döngü: dinle -> üye linkleri -> topla -> rollup -> triage -> yayınla -> manşet -> günün özeti ->
haftanın özeti -> gönder -> zamanı gelen mesajları sil -> takip bildirimleri -> bakım.

Her aşama veritabanı durumundan ne yapacağına karar verir ve yeniden girilebilir; süreç
döngü ortasında yeniden başlarsa en kötü ihtimalle bir LLM isteği tekrarlanır.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
import structlog

from . import assistant, follows, members
from .admin_commands import CallbackResult, Reply, handle_callback, is_paused
from .clock import Clock, from_iso, to_iso
from .collect import FetchError, FetchResult, SourceState, fetch_source
from .config import AppConfig, ScoringConfig, SectionConfig, Settings, SourceConfig
from .db import backup, kv_get, kv_set, tx
from .digest import commit_digest, digest_due, prepare_digest
from .feedback import record_reaction
from .ingest import ingest_items
from .llm.client import LLMClient, LLMError, LLMUnavailable
from .llm.longread import LongreadOptions
from .llm.triage import run_triage
from .observability import alert_admin, apply_dynamic_log_level, get_logger
from .publish import BOT_USERNAME_KEY, LONGREAD_START, assistant_link, bot_start_link, process_headlines, process_posts
from .roles import ADMIN, FOUNDER, NONE, forget_member, remember_member, role_of
from .rollup import build_rollups, rollup_due
from .routing import route_story
from .shares import is_share, process_shares, record_share
from .telegram.inbox import (
    UPDATE_OFFSET_KEY,
    ActionError,
    Event,
    IncomingCallback,
    IncomingInline,
    IncomingMembership,
    IncomingMessage,
    IncomingReaction,
    ReceiveError,
    Receiver,
)
from .telegram.format import render_member_welcome
from .telegram.keyboard import dump, url_button
from .telegram.sender import Sender, drain_outbox
from .telegram.topics import CHAT, topics_for
from .weekly import run_weekly, weekly_due

log = get_logger(__name__)

LAST_TICK_KEY = "last_tick_at"
LAST_BACKUP_KEY = "last_backup_date"
FETCH_CONCURRENCY = 5
MAX_BACKOFF_MINUTES = 360
BACKUP_HOUR = 3
BACKUPS_TO_KEEP = 7
BODY_RETENTION_DAYS = 14
MEDIA_RETENTION_DAYS = 14  # üretilmiş özet kapakları bu süreden sonra silinir
WELCOMES_PER_HOUR = 6  # toplu katılımda sohbet konusu karşılama mesajıyla dolmasın
STALE_ALERT_HOURS = {1: 6, 2: 24}  # kaynak kademesine göre: bu kadar süre çekilemezse yöneticiye haber ver
INBOX_ALERT_AFTER = 5  # art arda bu kadar başarısız dinleme denemesinden sonra yöneticiye haber ver


@dataclass
class Context:
    settings: Settings
    app: AppConfig
    conn: sqlite3.Connection
    clock: Clock
    http: httpx.AsyncClient
    llm: LLMClient | None = None
    sender: Sender | None = None
    receiver: Receiver | None = None  # gelen mesajlar (yönetici komutları, üye linkleri); None ise dinlenmez
    base_sources: list[SourceConfig] | None = None  # dosyadaki kaynaklar; Telegram ayarları bunun üstüne uygulanır
    base_scoring: ScoringConfig | None = None  # dosyadaki ayarlar; Telegram'dan değiştirilenler üstüne uygulanır
    base_sections: list[SectionConfig] | None = None
    inbox_failures: int = 0
    dry_run: bool = False
    heartbeat: Callable[[], None] = lambda: None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    # Toplama sırasında etkilenen hikâyeye uygulanan karar. Gazete bölüm eşiğiyle yönlendirir;
    # web ürünü hikâyeyi kanallarla eşleştirdiği için burada bir şey yapmaz (None).
    on_story_touched: Callable[[sqlite3.Connection, int, AppConfig, datetime], None] | None = route_story

    @property
    def chat_id(self) -> str:
        """Gazetenin yayınlandığı grup ya da kanal."""
        return self.settings.telegram_chat_id or "dry-run"

    @property
    def tz(self):
        return self.app.scoring.tz


@dataclass
class SourceReport:
    source_id: str
    outcome: str  # ok | not_modified | failed
    fetched: int = 0
    new: int = 0
    by_status: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0


Stage = tuple[str, Callable[[], Awaitable[dict]]]


async def tick(ctx: Context) -> dict:
    """Gazetenin bir döngüsünü çalıştırır ve özetini döner."""
    stages: list[Stage] = [
        ("inbox", lambda: inbox_stage(ctx)),
        ("shares", lambda: shares_stage(ctx)),
        ("collect", lambda: collect_stage(ctx)),
        ("rollup", lambda: rollup_stage(ctx)),
        ("triage", lambda: triage_stage(ctx)),
        ("publish", lambda: publish_stage(ctx)),
        ("headline", lambda: headline_stage(ctx)),
        ("digest", lambda: digest_stage(ctx)),
        ("weekly", lambda: weekly_stage(ctx)),
        ("outbox", lambda: outbox_stage(ctx)),
        ("cleanup", lambda: cleanup_stage(ctx)),
        ("follows", lambda: follows_stage(ctx)),
        ("housekeeping", lambda: housekeeping_stage(ctx)),
    ]
    return await run_stages(ctx, stages)


async def run_stages(ctx: Context, stages: list[Stage]) -> dict:
    """Aşamaları sırayla çalıştırır ve özetini döner. Bir aşamanın hatası diğerlerini durdurmaz."""
    structlog.contextvars.bind_contextvars(request_id=uuid.uuid4().hex[:12])
    started = time.monotonic()
    summary: dict = {}
    failed_stages: list[str] = []
    try:
        apply_dynamic_log_level(ctx.conn, ctx.settings.log_level)
        for name, stage in stages:
            try:
                summary.update(await stage())
            except Exception:
                # Hatanın loglandığı tek nokta burasıdır; alt katmanlar yalnızca fırlatır.
                failed_stages.append(name)
                log.error("pipeline stage failed", _event="pipeline.stage_failed", stage=name, exc_info=True)
            ctx.heartbeat()
    finally:
        kv_set(ctx.conn, LAST_TICK_KEY, to_iso(ctx.clock.now()))
        summary = {key: value for key, value in summary.items() if value not in (0, None, "", [], {})}
        if failed_stages:
            summary["failed_stages"] = failed_stages
        emit = log.info if summary else log.debug  # boş döngüler gürültü yapmasın
        emit(
            "pipeline tick completed",
            _event="pipeline.tick",
            duration_ms=int((time.monotonic() - started) * 1000),
            **summary,
        )
        structlog.contextvars.clear_contextvars()
    return summary


# --- dinleme: yönetici komutları ve üyelerin paylaştığı linkler ---------------


async def receive(ctx: Context, timeout: int = 0) -> tuple[list[Event], int | None] | None:
    """Telegram'dan yeni mesajları alır (timeout > 0 ise o kadar saniye bekler). Alınamazsa None
    döner; veritabanına dokunmaz, bu yüzden beklerken iptal edilmesi güvenlidir."""
    if ctx.receiver is None:
        return None
    offset = kv_get(ctx.conn, UPDATE_OFFSET_KEY)
    started = time.monotonic()
    try:
        batch = await ctx.receiver.get_updates(int(offset) if offset else None, timeout)
    except ReceiveError as exc:
        ctx.inbox_failures += 1
        if ctx.inbox_failures in (1, INBOX_ALERT_AFTER):  # her denemede değil: ilkinde ve kalıcılaşınca
            log.warning(
                "telegram updates unavailable", _event="inbox.receive_failed", error=str(exc)[:100],
                consecutive_failures=ctx.inbox_failures, duration_ms=int((time.monotonic() - started) * 1000),
            )
        if ctx.inbox_failures == INBOX_ALERT_AFTER:
            alert_admin(
                ctx.conn, ctx.settings.admin_ids, "inbox_unavailable",
                "Bot gelen mesajları okuyamıyor (komutlar ve üye linkleri işlenmiyor). Aynı bot başka bir "
                "yerde de çalışıyor olabilir.",
                ctx.clock.now(), ctx.tz,
            )
        return None
    if ctx.inbox_failures:
        log.info("telegram updates recovered", _event="inbox.recovered", failed_attempts=ctx.inbox_failures)
        ctx.inbox_failures = 0
    return batch


async def process_incoming(ctx: Context, events: list[Event], next_offset: int | None) -> dict:
    """Gelen olayları işler. Her olaydan sonra konum kaydedilir; bozuk bir olay sırayı tıkamaz."""
    names = {
        "command": "commands_handled", "button": "buttons_handled", "share": "shares_received",
        "reaction": "reactions_recorded", "inline": "searches_answered", "membership": "members_changed",
        "service": "service_messages_deleted", "hint": "group_hints",
    }
    counts = dict.fromkeys(names.values(), 0)
    for event in events:
        try:
            kind = await _handle_event(ctx, event)
        except Exception:
            kind = "failed"
            log.error("incoming update failed", _event="inbox.update_failed", update_id=event.update_id, exc_info=True)
        if kind in names:
            counts[names[kind]] += 1
        kv_set(ctx.conn, UPDATE_OFFSET_KEY, str(event.update_id + 1))
    if next_offset is not None:
        kv_set(ctx.conn, UPDATE_OFFSET_KEY, str(next_offset))
    return counts


async def _handle_event(ctx: Context, event: Event) -> str:
    if isinstance(event, IncomingReaction):
        return "reaction" if record_reaction(ctx.conn, event, ctx.chat_id, ctx.clock.now()) else "ignored"
    if isinstance(event, IncomingCallback):
        return await _handle_button(ctx, event)
    if isinstance(event, IncomingInline):
        return await _handle_inline(ctx, event)
    if isinstance(event, IncomingMembership):
        return _handle_membership(ctx, event)
    if event.service:
        return await _delete_service(ctx, event) if event.chat_id == ctx.chat_id else "ignored"
    if event.chat_type == "private":
        return await _handle_private(ctx, event)
    if event.chat_id != ctx.chat_id:
        return "ignored"
    if is_share(event, ctx.conn, ctx.chat_id):
        return "share" if record_share(ctx.conn, event, ctx.clock.now()) else "ignored"
    if _is_our_command(ctx, event):
        return _hint_assistant(ctx, event)
    return "ignored"


async def _delete_service(ctx: Context, message: IncomingMessage) -> str:
    """Katılım, ayrılma, sabitleme, konu düzenleme bildirimleri: grup yalnızca haber ve sohbetten oluşur."""
    if not ctx.app.scoring.clean_service_messages:
        return "ignored"
    try:
        await ctx.receiver.delete_messages(ctx.chat_id, [message.message_id])
    except ActionError as exc:
        # Çoğunlukla botun "mesaj silme" yetkisi yoktur; bildirim grupta kalır, başka bir şey etkilenmez.
        log.warning("service message not deleted", _event="service.delete_failed", service=message.service, error=str(exc)[:100])
        return "ignored"
    log.debug("service message deleted", _event="service.deleted", service=message.service)
    return "service"


def _is_our_command(ctx: Context, message: IncomingMessage) -> bool:
    """Grupta bu bota yazılmış bir komut mu ("/ara" ya da "/ara@bot"; başka botların komutu değil)."""
    if message.is_bot or message.user_id is None or not message.text.startswith("/"):
        return False
    _, at, target = message.text.split()[0].partition("@")
    return not at or target.lower() == (kv_get(ctx.conn, BOT_USERNAME_KEY) or "").lower()


def _hint_assistant(ctx: Context, message: IncomingMessage) -> str:
    """Grupta yazılan komuta kısa yönlendirme: bu işler kişisel asistanda yapılır. Yanıt ve komut bir
    süre sonra silinir; grup kalabalıklaşmaz."""
    link = assistant_link(ctx.conn)
    if link is None:
        return "ignored"
    now, minutes = ctx.clock.now(), ctx.app.scoring.group_hint_cleanup_minutes
    with tx(ctx.conn):
        ctx.conn.execute(
            "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, reply_to, text_html, buttons_json, "
            "silent, state, created_at, cleanup_minutes) VALUES (?, 'reply', ?, ?, ?, ?, ?, 1, 'pending', ?, ?)",
            (
                f"hint:{message.message_id}", ctx.chat_id, message.thread_id, message.message_id,
                "🤖 Bunu kişisel asistanda yapalım: arama, takip ve link özeti orada size özel çalışır; "
                "yazdıklarınızı yalnızca siz görürsünüz.",
                dump([[url_button("🤖 Asistanı aç", link)]]), to_iso(now), minutes,
            ),
        )
        ctx.conn.execute(
            "INSERT OR IGNORE INTO cleanup (chat_id, message_id, delete_at) VALUES (?, ?, ?)",
            (ctx.chat_id, message.message_id, to_iso(now + timedelta(minutes=minutes))),
        )
    return "hint"


def _enqueue_direct(ctx: Context, chat_id: str, key: str, replies: list[Reply]) -> None:
    """Özel sohbete gidecek yanıtları kuyruğa alır (her güncelleme için bir kez)."""
    now_iso = to_iso(ctx.clock.now())
    with tx(ctx.conn):
        for part, reply in enumerate(replies, start=1):
            ctx.conn.execute(
                "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, text_html, rich_html, buttons_json, silent, "
                "state, created_at) VALUES (?, 'admin', ?, ?, ?, ?, 0, 'pending', ?)",
                (f"{key}:{part}", chat_id, reply.text, reply.rich_html, dump(reply.buttons), now_iso),
            )


async def _handle_private(ctx: Context, message: IncomingMessage) -> str:
    """Bota özelden yazılan mesaj: kişisel asistan yanıtlar (bkz. `assistant`)."""
    role = await role_of(ctx, message.user_id)
    if role == NONE:
        if message.text.startswith("/"):  # grubun üyesi olmayan biri: yanıt verilmez, kayda geçer
            log.info("command denied", _event="admin.command_denied", actor_id=message.user_id)
        return "ignored"
    kind, replies = await assistant.handle(ctx, message, role)
    if replies:
        _enqueue_direct(ctx, message.chat_id, f"cmd:{message.update_id}", replies)
    # Kişi başına bir satır; yazılan metin ve link loglanmaz.
    log.info("assistant request handled", _event="assistant.handled", kind=kind, role=role, replies=len(replies))
    return "share" if kind == "link" and not replies else "command"


async def _handle_button(ctx: Context, callback: IncomingCallback) -> str:
    """Düğme tıklaması: sonucu uygular (mesajı düzenler ya da yeni mesaj gönderir) ve tıklamayı yanıtlar."""
    role = await role_of(ctx, callback.user_id)
    kind = callback.data.partition(":")[0]
    if role == NONE:
        result = CallbackResult()
    elif kind == "lr":
        result = await _longread_button(ctx, callback)
    elif callback.chat_type != "private":
        result = CallbackResult()
    elif kind in members.MEMBER_CALLBACKS:
        result = await members.member_callback(ctx, callback)
    elif role in (FOUNDER, ADMIN):
        result = await handle_callback(ctx, callback, role)
    else:
        result = CallbackResult(notice="Bu işlem için yetkiniz yok.")

    replies = list(result.replies)
    if result.edit is not None:
        try:
            await ctx.receiver.edit_message(callback.chat_id, callback.message_id, result.edit.text, result.edit.buttons)
        except ActionError:
            replies.insert(0, result.edit)  # eski mesaj düzenlenemiyorsa sonuç yeni mesaj olarak gider
    _enqueue_direct(ctx, callback.chat_id, f"btn:{callback.update_id}", replies)
    try:
        await ctx.receiver.answer_callback(callback.callback_id, result.notice, url=result.url)
    except ActionError as exc:
        # Tıklama 15 saniyeden eskiyse Telegram yanıtı kabul etmez; işlem yine de yapılmıştır.
        log.debug("callback answer failed", _event="inbox.answer_failed", error=str(exc)[:100])
    return "button"


async def _longread_button(ctx: Context, callback: IncomingCallback) -> CallbackResult:
    """"Uzun okuma" düğmesi. Özel sohbette yazı yeni mesaj olarak gelir. Grupta yalnızca düğmeye
    basana görünen bir mesaj denenir; Telegram bunu kabul etmezse kişi bota özelden yönlendirilir."""
    story_id = callback.data.partition(":")[2]
    reply = members.longread_reply(ctx, int(story_id)) if story_id.isdigit() else None
    if reply is None:
        return CallbackResult(notice="Bu haberin uzun okuması artık yok.")
    if callback.chat_type == "private":
        return CallbackResult(replies=[reply])
    outcome = "ephemeral"
    try:
        await ctx.receiver.send_ephemeral(callback.callback_id, reply.rich_html, reply.buttons)
        return CallbackResult()
    except ActionError as exc:
        link = bot_start_link(ctx.conn, f"{LONGREAD_START}{story_id}")
        outcome = "redirected" if link else "unavailable"
        log.debug("ephemeral longread failed", _event="longread.ephemeral_failed", error=str(exc)[:100])
        if link:
            return CallbackResult(url=link)
        return CallbackResult(notice="Uzun okuma şu an açılamıyor; bota özelden /bugun yazabilirsiniz.")
    finally:
        log.info("longread opened", _event="longread.opened", story_id=int(story_id), outcome=outcome)


async def _handle_inline(ctx: Context, query: IncomingInline) -> str:
    """Sohbet içi arama ("@bot kelime"). Yalnızca grubun üyeleri sonuç alır."""
    role = await role_of(ctx, query.user_id)
    results = members.inline_results(ctx, query.query) if role != NONE else []
    try:
        await ctx.receiver.answer_inline(query.query_id, results)
    except ActionError as exc:
        # Sorgu birkaç saniyede eskir (kullanıcı yazmaya devam etti); yanıtın reddi olağandır.
        log.debug("inline answer failed", _event="inbox.inline_failed", error=str(exc)[:100])
        return "ignored"
    return "inline"


def _handle_membership(ctx: Context, change: IncomingMembership) -> str:
    """Gruba katılan üye karşılanır; ayrılanın takipleri silinir. Üyelik önbelleği güncellenir."""
    if change.chat_id != ctx.chat_id or change.is_bot:
        return "ignored"
    now = ctx.clock.now()
    if not change.joined:
        forget_member(ctx, change.user_id)
        follows.forget_user(ctx.conn, change.user_id)
        return "membership"
    remember_member(ctx, change.user_id)
    topics = topics_for(ctx.conn, ctx.chat_id)
    if not ctx.app.scoring.welcome_members or CHAT not in topics:
        return "membership"
    recent = ctx.conn.execute(
        "SELECT COUNT(*) FROM outbox WHERE dedup_key LIKE 'welcome:%' AND created_at >= ?",
        (to_iso(now - timedelta(hours=1)),),
    ).fetchone()[0]
    if recent >= WELCOMES_PER_HOUR:
        return "membership"
    link = assistant_link(ctx.conn)
    buttons = [[url_button("🤖 Asistanı aç", link)]] if link else None
    ctx.conn.execute(
        "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, buttons_json, silent, state, "
        "created_at) VALUES (?, 'reply', ?, ?, ?, ?, 1, 'pending', ?)",
        (
            f"welcome:{change.user_id}", ctx.chat_id, topics[CHAT]["thread_id"],
            render_member_welcome(
                change.user_name, change.user_id, ctx.app.scoring.digest_hour,
                "Manşet'e" if ctx.app.front_topic_name else "her haber konusuna",
            ),
            dump(buttons), to_iso(now),
        ),
    )
    return "membership"


async def inbox_stage(ctx: Context) -> dict:
    batch = await receive(ctx)
    if batch is None:
        return {"inbox": "unavailable"} if ctx.receiver is not None else {}
    return await process_incoming(ctx, *batch)


async def shares_stage(ctx: Context) -> dict:
    return await process_shares(ctx.conn, ctx.llm, ctx.http, ctx.app, ctx.clock, group_chat_id=ctx.chat_id)


async def respond(ctx: Context, messages: list[IncomingMessage], next_offset: int | None) -> dict:
    """Döngüler arasında gelen mesajları bekletmeden yanıtlar: işle, linkleri yorumla, kuyruğu gönder."""
    structlog.contextvars.bind_contextvars(request_id=uuid.uuid4().hex[:12])
    started = time.monotonic()
    summary: dict = {}
    failed = False
    try:
        summary.update(await process_incoming(ctx, messages, next_offset))
        if any(summary.get(key) for key in (
            "commands_handled", "buttons_handled", "shares_received", "members_changed", "group_hints",
        )):
            summary.update(await shares_stage(ctx))
            summary.update(await outbox_stage(ctx))
    except Exception:
        failed = True
        log.error("inbox batch failed", _event="inbox.batch_failed", exc_info=True)
    finally:
        summary = {key: value for key, value in summary.items() if value not in (0, None, "", [], {})}
        if summary or failed:
            log.info(
                "inbox batch completed", _event="inbox.batch", failed=failed,
                duration_ms=int((time.monotonic() - started) * 1000), **summary,
            )
        structlog.contextvars.clear_contextvars()
    return summary


# --- toplama -----------------------------------------------------------------


def due_sources(ctx: Context, *, force: bool = False) -> list[SourceConfig]:
    now_iso = to_iso(ctx.clock.now())
    next_poll = {
        row["source_id"]: row["next_poll_at"]
        for row in ctx.conn.execute("SELECT source_id, next_poll_at FROM source_state")
    }
    return [
        source
        for source in ctx.app.enabled_sources
        if force or not next_poll.get(source.id) or next_poll[source.id] <= now_iso
    ]


async def collect_sources(ctx: Context, sources: list[SourceConfig]) -> list[SourceReport]:
    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)
    states = {row["source_id"]: row for row in ctx.conn.execute("SELECT * FROM source_state")}
    now = ctx.clock.now()

    async def fetch_one(source: SourceConfig) -> tuple[SourceConfig, FetchResult | Exception, int]:
        row = states.get(source.id)
        state = SourceState(etag=row["etag"], last_modified=row["last_modified"]) if row else SourceState()
        async with semaphore:
            started = time.monotonic()
            try:
                outcome: FetchResult | Exception = await fetch_source(source, state, ctx.http, now)
            except Exception as exc:
                # FetchError beklenen durumdur; diğerleri adaptör hatasıdır. İkisinde de kaynak
                # başarısız sayılır, diğer kaynaklar sürer. Loglama _record_failure içinde, bir kez.
                outcome = exc
            return source, outcome, int((time.monotonic() - started) * 1000)

    fetched = await asyncio.gather(*(fetch_one(source) for source in sources))
    reports = []
    for source, outcome, duration_ms in fetched:
        if isinstance(outcome, Exception):
            reports.append(_record_failure(ctx, source, outcome, duration_ms))
        else:
            reports.append(_record_success(ctx, source, outcome, duration_ms))
    return reports


def _record_success(ctx: Context, source: SourceConfig, result: FetchResult, duration_ms: int) -> SourceReport:
    now = ctx.clock.now()
    report = SourceReport(
        source_id=source.id,
        outcome="not_modified" if result.not_modified else "ok",
        fetched=len(result.items),
        duration_ms=duration_ms,
    )
    with tx(ctx.conn):
        if not result.not_modified:
            stats = ingest_items(ctx.conn, source, result.items, ctx.app, now)
            if ctx.on_story_touched is not None:
                for story_id in stats.touched_stories:
                    ctx.on_story_touched(ctx.conn, story_id, ctx.app, now)
            report.new, report.by_status = stats.new, stats.by_status
            if stats.flood:
                log.warning(
                    "feed flood guarded", _event="source.flood_guard", source_id=source.id, fetched=len(result.items)
                )
                alert_admin(
                    ctx.conn, ctx.settings.admin_ids, f"flood:{source.id}",
                    f"Kaynak '{source.id}' tek seferde çok sayıda yeni haber döndürdü; hepsi görüldü olarak işaretlendi.",
                    now, ctx.tz,
                )
        ctx.conn.execute(
            "INSERT INTO source_state (source_id, etag, last_modified, next_poll_at, last_ok_at, last_error, "
            "consecutive_failures) VALUES (?, ?, ?, ?, ?, NULL, 0) ON CONFLICT(source_id) DO UPDATE SET "
            "etag = excluded.etag, last_modified = excluded.last_modified, next_poll_at = excluded.next_poll_at, "
            "last_ok_at = excluded.last_ok_at, last_error = NULL, consecutive_failures = 0",
            (
                source.id,
                result.etag,
                result.last_modified,
                to_iso(now + timedelta(minutes=source.poll_minutes)),
                to_iso(now),
            ),
        )
    log.info(
        "source fetched", _event="source.fetch", source_id=source.id, outcome=report.outcome,
        fetched=report.fetched, new=report.new, duration_ms=duration_ms,
    )
    return report


def _record_failure(ctx: Context, source: SourceConfig, exc: Exception, duration_ms: int) -> SourceReport:
    now = ctx.clock.now()
    crashed = not isinstance(exc, FetchError)
    error = type(exc).__name__ if crashed else str(exc)
    row = ctx.conn.execute(
        "SELECT consecutive_failures, last_ok_at FROM source_state WHERE source_id = ?", (source.id,)
    ).fetchone()
    failures = (row["consecutive_failures"] if row else 0) + 1
    backoff = min(source.poll_minutes * 2 ** min(failures, 8), MAX_BACKOFF_MINUTES)
    with tx(ctx.conn):
        ctx.conn.execute(
            "INSERT INTO source_state (source_id, next_poll_at, last_error, consecutive_failures) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(source_id) DO UPDATE SET next_poll_at = excluded.next_poll_at, "
            "last_error = excluded.last_error, consecutive_failures = excluded.consecutive_failures",
            (source.id, to_iso(now + timedelta(minutes=backoff)), error[:500], failures),
        )
        last_ok = from_iso(row["last_ok_at"]) if row and row["last_ok_at"] else None
        if last_ok and now - last_ok >= timedelta(hours=STALE_ALERT_HOURS[source.tier]):
            alert_admin(
                ctx.conn, ctx.settings.admin_ids, f"stale:{source.id}",
                f"Kaynak '{source.id}' uzun süredir çekilemiyor. Son hata: {error[:200]}",
                now, ctx.tz,
            )
    # Çekilemeyen kaynak ele alınmış bir durumdur (geri çekilerek yeniden denenir); adaptörün
    # beklenmeyen bir istisnayla çökmesi ise bizim hatamızdır ve yığın iziyle loglanır.
    emit = log.error if crashed else log.warning
    emit(
        "source fetch failed", _event="source.fetch_failed", source_id=source.id, error=error[:200],
        consecutive_failures=failures, retry_in_minutes=backoff, duration_ms=duration_ms,
        exc_info=exc if crashed else None,
    )
    return SourceReport(source_id=source.id, outcome="failed", error=error, duration_ms=duration_ms)


async def collect_stage(ctx: Context) -> dict:
    sources = due_sources(ctx)
    if not sources:
        return {}
    reports = await collect_sources(ctx, sources)
    return {
        "sources_polled": len(reports),
        "sources_failed": sum(report.outcome == "failed" for report in reports),
        "items_new": sum(report.new for report in reports),
        "items_pending": sum(report.by_status.get("pending_triage", 0) for report in reports),
    }


# --- rollup, triage, yayın, özet ---------------------------------------------


async def rollup_stage(ctx: Context) -> dict:
    now = ctx.clock.now()
    day = rollup_due(ctx.conn, ctx.app, now)
    if day is None:
        return {}
    with tx(ctx.conn):
        created = build_rollups(ctx.conn, ctx.app, now, day)
    return {"rollups_created": created}


async def triage_stage(ctx: Context, *, force: bool = False) -> dict:
    if ctx.llm is None:
        return {}
    reason = ctx.llm.unavailable_reason("triage")
    if reason:
        return {"triage_skipped": reason}
    try:
        stats = await run_triage(ctx.conn, ctx.llm, ctx.app, ctx.clock, force=force)
    except LLMUnavailable as exc:
        return {"triage_skipped": str(exc)}
    except LLMError as exc:
        _alert_llm_rejected(ctx, exc)
        return {"triage_skipped": "llm_rejected"}
    return {"items_triaged": stats.triaged, "triage_failed": stats.failed}


def _alert_llm_rejected(ctx: Context, exc: LLMError) -> None:
    log.error("llm request rejected", _event="llm.rejected", error=str(exc)[:300], model=ctx.settings.gemini_model)
    alert_admin(
        ctx.conn, ctx.settings.admin_ids, "llm_rejected",
        "Gemini isteği reddedildi (model adı ya da API anahtarı hatalı olabilir). 30 dakika sonra yeniden denenecek.",
        ctx.clock.now(), ctx.tz,
    )


def longread_options(ctx: Context) -> LongreadOptions | None:
    """Uzun okuma ayarları. Telegram içi gösterim açıksa içerik veritabanına yazılır; değilse ve
    Telegraph anahtarı varsa sayfa yayınlanır. İkisi de yoksa ya da kuru çalıştırmada None."""
    if ctx.dry_run:
        return None
    if ctx.app.scoring.longread_native:
        return LongreadOptions(native=True)
    token = ctx.settings.telegraph_access_token
    if not token:  # boş bırakılmış anahtar da "kapalı" demektir
        return None
    return LongreadOptions(token=token.get_secret_value(), author_name=ctx.settings.telegraph_author_name)


async def publish_stage(ctx: Context) -> dict:
    if is_paused(ctx):
        return {"publishing": "paused"}
    return await process_posts(
        ctx.conn, ctx.llm, ctx.http, ctx.app, ctx.clock, ctx.chat_id,
        admin_ids=ctx.settings.admin_ids, longread=longread_options(ctx),
    )


async def headline_stage(ctx: Context) -> dict:
    if is_paused(ctx):
        return {}
    return {"headlines_queued": process_headlines(ctx.conn, ctx.app, ctx.clock, ctx.chat_id)}


async def digest_stage(ctx: Context) -> dict:
    if is_paused(ctx):
        return {}
    day = digest_due(ctx.conn, ctx.app, ctx.clock.now())
    if day is None:
        return {}
    plan = prepare_digest(ctx.conn, ctx.app, ctx.clock, day)
    if plan.status == "waiting":
        return {"digest": "waiting_posts"}
    media_dir = ctx.settings.data_dir / "media" if ctx.app.scoring.digest_cover and not ctx.dry_run else None
    parts = commit_digest(ctx.conn, plan, ctx.clock, ctx.chat_id, media_dir=media_dir)
    log.info(
        "daily digest queued",
        _event="digest.queued",
        digest_date=day,
        status=plan.status,
        stories=len(plan.story_ids or []),
        parts=parts,
    )
    return {"digest": plan.status, "digest_parts": parts}


async def weekly_stage(ctx: Context) -> dict:
    if is_paused(ctx):
        return {}
    week = weekly_due(ctx.conn, ctx.app, ctx.clock.now())
    if week is None:
        return {}
    return await run_weekly(ctx, week)


async def follows_stage(ctx: Context) -> dict:
    return follows.process_follows(ctx)


# --- gönderim ve bakım -------------------------------------------------------


async def outbox_stage(ctx: Context) -> dict:
    if ctx.sender is None:
        return {}
    stats = await drain_outbox(
        ctx.conn, ctx.sender, ctx.clock,
        admin_ids=ctx.settings.admin_ids, tz=ctx.tz, dry_run=ctx.dry_run, sleep=ctx.sleep,
    )
    return {
        "messages_sent": stats.sent,
        "messages_retry_later": stats.retry_later,
        "messages_failed": stats.failed,
        "messages_unknown": stats.unknown,
    }


CLEANUP_BATCH = 100  # Telegram tek istekte en fazla 100 mesaj siler


async def cleanup_stage(ctx: Context) -> dict:
    """Zamanı gelen kısa ömürlü grup mesajlarını (grupta yazılan komut ve ona verilen yönlendirme) siler."""
    if ctx.receiver is None or ctx.dry_run:
        return {}
    due = ctx.conn.execute(
        "SELECT chat_id, message_id FROM cleanup WHERE delete_at <= ? ORDER BY delete_at LIMIT ?",
        (to_iso(ctx.clock.now()), CLEANUP_BATCH),
    ).fetchall()
    if not due:
        return {}
    by_chat: dict[str, list[int]] = {}
    for row in due:
        by_chat.setdefault(row["chat_id"], []).append(row["message_id"])
    failed = 0
    for chat_id, message_ids in by_chat.items():
        try:
            await ctx.receiver.delete_messages(chat_id, message_ids)
        except ActionError as exc:
            # Silinemeyen mesaj (yetki yok ya da 48 saatten eski) yeniden denenmez; grupta kalır.
            failed += len(message_ids)
            log.warning("scheduled deletion failed", _event="cleanup.failed", messages=len(message_ids), error=str(exc)[:100])
    with tx(ctx.conn):
        ctx.conn.executemany(
            "DELETE FROM cleanup WHERE chat_id = ? AND message_id = ?", [(row["chat_id"], row["message_id"]) for row in due]
        )
    return {"messages_cleaned": len(due) - failed, "cleanup_failed": failed}


async def housekeeping_stage(ctx: Context) -> dict:
    now = ctx.clock.now()
    cfg = ctx.app.scoring
    expired = ctx.conn.execute(
        "UPDATE items SET status = 'expired' WHERE status = 'pending_triage' AND fetched_at < ?",
        (to_iso(now - timedelta(hours=cfg.max_item_age_hours)),),
    ).rowcount

    result = {"items_expired": expired}
    local = now.astimezone(cfg.tz)
    day = local.date().isoformat()
    if local.hour >= BACKUP_HOUR and kv_get(ctx.conn, LAST_BACKUP_KEY) != day and not ctx.dry_run:
        result["backup"] = _nightly_maintenance(ctx, now, day)
    return result


def _nightly_maintenance(ctx: Context, now: datetime, day: str) -> str:
    db_path = ctx.settings.db_path
    if not db_path.exists():  # bellek içi veritabanı (testler, kuru çalıştırma)
        kv_set(ctx.conn, LAST_BACKUP_KEY, day)
        return "skipped"
    # Eski haberlerin gövde metni yer kaplar ve artık kullanılmaz.
    ctx.conn.execute(
        "UPDATE items SET body_text = NULL WHERE body_text IS NOT NULL AND fetched_at < ?",
        (to_iso(now - timedelta(days=BODY_RETENTION_DAYS)),),
    )
    cutoff = (now - timedelta(days=MEDIA_RETENTION_DAYS)).timestamp()
    for old in (db_path.parent / "media").glob("*-*.jpg"):  # özet kapakları; logolar kalır
        if old.name.startswith(("digest-", "weekly-")) and old.stat().st_mtime < cutoff:
            old.unlink()
    backups_dir = db_path.parent / "backups"
    backup(ctx.conn, backups_dir / f"newsbot-{day}.db")
    for old in sorted(backups_dir.glob("newsbot-*.db"))[:-BACKUPS_TO_KEEP]:
        old.unlink()
    kv_set(ctx.conn, LAST_BACKUP_KEY, day)
    return "done"
