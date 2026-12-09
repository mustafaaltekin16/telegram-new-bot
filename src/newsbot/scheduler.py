"""Sürekli çalışan döngü, tek süreç kilidi ve takılma bekçisi."""

from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
from pathlib import Path

from . import __version__
from .branding import INLINE_PLACEHOLDER
from .db import kv_get, kv_set
from .intro import INTRO_KEY
from .observability import alert_admin, get_logger
from .publish import BOT_USERNAME_KEY
from .roles import ADMIN, ADMINS_KEY, FOUNDER, group_admins
from .telegram.inbox import UPDATE_OFFSET_KEY, ActionError
from .admin_commands import commands_for
from .members import MEMBER_COMMANDS
from .pipeline import Context, receive, respond, tick
from .telegram.sender import recover_interrupted

log = get_logger(__name__)

TICK_SECONDS = 60
LISTEN_SECONDS = 25  # Telegram'a tek bir "yeni mesaj var mı" sorusunun en uzun bekleme süresi
LISTEN_RETRY_SECONDS = 15  # dinleme başarısız olursa bu kadar beklenir
WATCHDOG_STALL_SECONDS = 15 * 60


class AlreadyRunning(Exception):
    pass


class SingleInstance:
    """Aynı veri klasörü üzerinde ikinci bir sürecin çalışmasını engeller."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._file = None

    def __enter__(self) -> "SingleInstance":
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self._path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                self._file.seek(0)
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._file.close()
            raise AlreadyRunning(str(self._path)) from exc
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._file is not None:
            self._file.close()  # kilit dosya kapanınca bırakılır


class Watchdog(threading.Thread):
    """Olay döngüsü takılırsa süreci sonlandırır; Docker yeniden başlatır."""

    def __init__(self, stall_seconds: float = WATCHDOG_STALL_SECONDS) -> None:
        super().__init__(daemon=True, name="watchdog")
        self._stall_seconds = stall_seconds
        self._last_beat = time.monotonic()

    def beat(self) -> None:
        self._last_beat = time.monotonic()

    def run(self) -> None:
        while True:
            time.sleep(30)
            stalled_for = time.monotonic() - self._last_beat
            if stalled_for > self._stall_seconds:
                log.critical(
                    "event loop stalled, exiting", _event="app.watchdog_exit", stalled_seconds=int(stalled_for)
                )
                os._exit(1)


async def run_forever(ctx: Context) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, stop.set)
        except NotImplementedError:
            pass  # Windows: Ctrl+C KeyboardInterrupt olarak gelir, cli yakalar

    watchdog = Watchdog()
    ctx.heartbeat = watchdog.beat
    watchdog.start()

    interrupted = recover_interrupted(ctx.conn)
    if interrupted:
        log.warning("interrupted sends marked unknown", _event="outbox.recovered", count=interrupted)
        alert_admin(
            ctx.conn, ctx.settings.admin_ids, "send_interrupted",
            f"Yeniden başlatma sırasında {interrupted} mesajın gönderimi yarıda kalmıştı; yeniden gönderilmedi.",
            ctx.clock.now(), ctx.tz,
        )

    log.info(
        "application started",
        _event="app.started",
        version=__version__,
        sources=len(ctx.app.enabled_sources),
        model=ctx.settings.gemini_model,
        llm_configured=ctx.llm is not None,
        telegram_configured=ctx.sender is not None,
        dry_run=ctx.dry_run,
        llm_daily_budget=ctx.settings.llm_daily_budget,
    )
    if ctx.receiver is not None:
        await register_menus(ctx)
    try:
        while not stop.is_set():
            started = time.monotonic()
            await tick(ctx)
            watchdog.beat()
            await idle(ctx, stop, max(1.0, TICK_SECONDS - (time.monotonic() - started)))
    finally:
        log.info("application stopped", _event="app.stopped")


BOT_ID_KEY = "bot_id"
# Bota bağlı durum: güncelleme sırası (her botun kendi sayacı vardır), botun gönderdiği tanıtım
# mesajı (başka bot düzenleyemez) ve yönetici listesi önbelleği.
BOT_BOUND_KEYS = (UPDATE_OFFSET_KEY, INTRO_KEY, ADMINS_KEY)


async def check_bot_identity(ctx: Context) -> bool:
    """Token başka bir bota aitse (bot değiştirildi) bota bağlı durumu sıfırlar; sıfırlandıysa True.
    Yoksa yeni botun mesajları eski botun güncelleme sırasına takılıp hiç okunmaz."""
    try:
        bot_id = str(await ctx.receiver.bot_id())
    except ActionError as exc:
        log.warning("bot identity not checked", _event="app.bot_check_failed", error=str(exc)[:100])
        return False
    known = kv_get(ctx.conn, BOT_ID_KEY)
    if known == bot_id:
        return False
    if known:
        placeholders = ",".join("?" * len(BOT_BOUND_KEYS))
        ctx.conn.execute(f"DELETE FROM kv WHERE key IN ({placeholders})", BOT_BOUND_KEYS)
        log.warning("bot identity changed, bot-bound state reset", _event="app.bot_changed", reset_keys=len(BOT_BOUND_KEYS))
    kv_set(ctx.conn, BOT_ID_KEY, bot_id)
    return bool(known)


async def register_menus(ctx: Context) -> None:
    """Komut menülerini role göre ayarlar: herkes üye komutlarını, yöneticiler ve kurucu kendi listesini
    görür. Botun adını (özelden açılan linkler için) kaydeder ve sohbet içi aramayı açar."""
    await check_bot_identity(ctx)
    try:
        username = await ctx.receiver.username()
        if username:
            kv_set(ctx.conn, BOT_USERNAME_KEY, username)
        await ctx.receiver.enable_inline(INLINE_PLACEHOLDER)
    except ActionError as exc:
        log.warning("inline search not enabled", _event="app.inline_failed", error=str(exc)[:100])
    admins = await group_admins(ctx, refresh=True)
    founders = set(ctx.settings.admin_ids) | {user for user, status in admins.items() if status == "creator"}
    managers = set(admins) - founders
    try:
        await ctx.receiver.register_default_commands(MEMBER_COMMANDS)
    except ActionError as exc:
        log.warning("command menu not registered", _event="app.menu_failed", error=str(exc)[:100])
    await ctx.receiver.register_commands(sorted(founders), commands_for(FOUNDER))
    await ctx.receiver.register_commands(sorted(managers), commands_for(ADMIN))


async def idle(ctx: Context, stop: asyncio.Event, seconds: float) -> None:
    """İki döngü arasındaki bekleme. Bot dinliyorsa bu süre Telegram'dan mesaj bekleyerek geçer;
    böylece komutlar ve paylaşılan linkler bir sonraki döngüyü beklemeden yanıtlanır."""
    deadline = time.monotonic() + seconds
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if ctx.receiver is None or remaining < 2:
            await _wait(stop, remaining)
            return
        # Yalnızca bekleme iptal edilebilir; alınan mesajların işlenmesi yarıda kesilmez.
        asked = time.monotonic()
        waiting = asyncio.ensure_future(receive(ctx, timeout=int(min(remaining, LISTEN_SECONDS))))
        stopping = asyncio.ensure_future(stop.wait())
        await asyncio.wait({waiting, stopping}, return_when=asyncio.FIRST_COMPLETED)
        stopping.cancel()
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
            return
        batch = None if waiting.exception() else waiting.result()
        if waiting.exception() is not None:
            log.error("listen failed", _event="inbox.listen_failed", exc_info=waiting.exception())
        if batch is None:
            await _wait(stop, min(LISTEN_RETRY_SECONDS, max(0.0, deadline - time.monotonic())))
        elif batch[0] or batch[1] is not None:
            await respond(ctx, *batch)
        elif time.monotonic() - asked < 1:
            await _wait(stop, 1)  # beklemeden boş dönen yanıt döngüyü boşa çevirmesin
        ctx.heartbeat()


async def _wait(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=max(0.0, seconds))
    except TimeoutError:
        pass
