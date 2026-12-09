"""Komut satırı arayüzü. Komut çıktıları stdout'a, loglar stderr'e yazılır."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path

from . import overrides
from .admin_commands import refresh_sources
from .clock import Clock, from_iso, pacific_date, to_iso
from .collect import make_http_client
from .config import Settings, load_config
from .db import connect, kv_get, kv_set, migrate
from .digest import commit_digest, prepare_digest
from .branding import apply_branding
from .intro import publish_intro
from .llm.client import GeminiBackend, LLMClient, LLMError
from .llm.triage import run_triage
from .observability import LOG_LEVEL_KEY, get_logger, setup_logging
from .pipeline import LAST_TICK_KEY, Context, collect_sources, due_sources, tick
from .scheduler import AlreadyRunning, SingleInstance, run_forever
from .telegraph import TelegraphError, create_account, create_page, element
from .digest import draw_cover
from .telegram.format import (
    StoryView,
    post_buttons,
    render_digest,
    render_longread_rich,
    render_longread_text,
    render_post,
    strip_tags,
    turkish_date,
)
from .telegram.forum import setup_forum, tg_chat, wanted_topics
from .telegram.inbox import AiogramReceiver
from .telegram.sender import AiogramSender, DrySender, SendBadRequest
from .telegram.topics import save_topic, thread_for, topics_for

log = get_logger(__name__)

HEALTHY_TICK_AGE = timedelta(minutes=5)
ENV_FILE = Path(".env")
TELEGRAPH_SHORT_NAME = "gazete"


def build_context(
    settings: Settings, *, dry_run: bool = False, memory_db: bool = False, listen: bool = False
) -> Context:
    app = load_config(settings.config_dir)
    conn = connect(":memory:" if memory_db else settings.db_path)
    applied = migrate(conn, None if memory_db else settings.db_path)
    if applied and not memory_db:
        log.info("database migrated", _event="db.migrated", migrations_applied=applied)
    clock = Clock()

    llm = None
    if settings.gemini_api_key:
        llm = LLMClient(
            GeminiBackend(settings.gemini_api_key.get_secret_value()),
            conn,
            clock,
            model=settings.gemini_model,
            daily_budget=settings.llm_daily_budget,
            writer_reserve=settings.writer_reserve,
            min_interval_seconds=settings.llm_min_interval_seconds,
        )

    sender = None
    if dry_run:
        sender = DrySender()
    elif settings.telegram_bot_token and settings.telegram_chat_id:
        sender = AiogramSender(settings.telegram_bot_token.get_secret_value())

    # Yalnızca sürekli çalışan süreç dinler: gelen mesajları başka bir komut (ya da kuru çalıştırma)
    # tüketirse asıl süreç onları göremez; Telegram aynı botu iki sürecin dinlemesine de izin vermez.
    receiver = AiogramReceiver(sender.bot) if listen and isinstance(sender, AiogramSender) else None
    ctx = Context(
        settings=settings, app=app, conn=conn, clock=clock, http=make_http_client(),
        llm=llm, sender=sender, receiver=receiver, dry_run=dry_run,
    )
    refresh_sources(ctx)  # Telegram'dan yapılan kaynak değişikliklerini dosyadaki listenin üstüne uygular
    overrides.apply(ctx)  # Telegram'dan değiştirilen ayarlar
    return ctx


async def _close(ctx: Context) -> None:
    await ctx.http.aclose()
    if ctx.sender is not None and hasattr(ctx.sender, "close"):
        await ctx.sender.close()
    ctx.conn.close()


# --- komutlar ----------------------------------------------------------------


async def cmd_run(ctx: Context, _args: argparse.Namespace) -> int:
    try:
        with SingleInstance(ctx.settings.data_dir / "newsbot.lock"):
            await run_forever(ctx)
    except AlreadyRunning:
        print("Başka bir newsbot süreci aynı veri klasörünü kullanıyor.", file=sys.stderr)
        return 1
    return 0


async def cmd_once(ctx: Context, _args: argparse.Namespace) -> int:
    # Gerçek gönderim yapan tek döngü, çalışan bir 'run' süreciyle aynı kuyruğu boşaltmamalı:
    # iki süreç aynı mesajı iki kez gönderebilir.
    try:
        with SingleInstance(ctx.settings.data_dir / "newsbot.lock"):
            summary = await tick(ctx)
    except AlreadyRunning:
        print(
            "Başka bir newsbot süreci ('newsbot run') aynı veri klasörünü kullanıyor; önce onu durdurun "
            "ya da DATA_DIR ile ayrı bir klasör verin.",
            file=sys.stderr,
        )
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


async def cmd_collect(ctx: Context, _args: argparse.Namespace) -> int:
    reports = await collect_sources(ctx, due_sources(ctx, force=True))
    print(f"{'kaynak':<28}{'sonuç':<14}{'çekilen':>8}{'yeni':>6}  durumlar")
    for report in sorted(reports, key=lambda r: r.source_id):
        detail = report.error or ", ".join(f"{key}={value}" for key, value in sorted(report.by_status.items()))
        print(f"{report.source_id:<28}{report.outcome:<14}{report.fetched:>8}{report.new:>6}  {detail}")

    print("\nTriage bekleyen haberler:")
    rows = ctx.conn.execute(
        "SELECT source_id, title FROM items WHERE status = 'pending_triage' ORDER BY source_id, published_at DESC"
    ).fetchall()
    for row in rows:
        print(f"  [{row['source_id']}] {row['title'][:110]}")
    if not rows:
        print("  (yok)")
    return 1 if all(report.outcome == "failed" for report in reports) else 0


async def cmd_triage(ctx: Context, _args: argparse.Namespace) -> int:
    if ctx.llm is None:
        print("GEMINI_API_KEY tanımlı değil.", file=sys.stderr)
        return 1
    try:
        stats = await run_triage(ctx.conn, ctx.llm, ctx.app, ctx.clock, force=True)
    except LLMError as exc:
        print(f"Triage çalıştırılamadı: {exc}", file=sys.stderr)
        return 1
    print(f"İstenen: {stats.requested}, sınıflandırılan: {stats.triaged}, başarısız: {stats.failed}\n")
    _print_stories(ctx, sorted(stats.touched_stories))
    return 0


async def cmd_report(ctx: Context, args: argparse.Namespace) -> int:
    since = to_iso(ctx.clock.now() - timedelta(hours=args.hours))
    ids = [row["id"] for row in ctx.conn.execute("SELECT id FROM stories WHERE last_seen_at >= ?", (since,))]
    _print_stories(ctx, ids)
    return 0


def _print_stories(ctx: Context, story_ids: list[int]) -> None:
    if not story_ids:
        print("(hikâye yok)")
        return
    placeholders = ",".join("?" * len(story_ids))
    rows = ctx.conn.execute(
        f"SELECT * FROM stories WHERE id IN ({placeholders}) ORDER BY final_score DESC, id", story_ids
    ).fetchall()
    print(f"{'id':>5} {'puan':>4} {'durum':<16}{'bölüm':<14}{'olay':<22}başlık")
    for row in rows:
        print(
            f"{row['id']:>5} {row['final_score'] or 0:>4} {row['status']:<16}{row['section'] or '':<14}"
            f"{row['event_type'] or '':<22}{row['title_en'][:90]}"
        )
        tags = " ".join(f"#{tag}" for tag in json.loads(row["tags"] or "[]"))
        print(f"{'':>11}{row['score_breakdown'] or ''} {tags}".rstrip())


async def cmd_digest(ctx: Context, _args: argparse.Namespace) -> int:
    now = ctx.clock.now()
    day = now.astimezone(ctx.tz).date().isoformat()
    if not ctx.dry_run and ctx.conn.execute("SELECT 1 FROM digests WHERE digest_date = ?", (day,)).fetchone():
        print(f"{day} için özet zaten hazırlanmış.", file=sys.stderr)
        return 1
    plan = prepare_digest(ctx.conn, ctx.app, ctx.clock, day)
    if plan.status == "empty":
        print("Son 24 saatte paylaşılmış, özete girecek hikâye yok.")
        return 0
    if plan.status == "waiting":
        print("Seçilen gönderiler henüz gönderilmedi; önce 'newsbot once' çalıştırın ya da birkaç dakika bekleyin.")
        return 0
    if ctx.dry_run:
        for part in plan.parts:
            for message in render_digest(part.view):
                print(f"\n----- özet: {part.topic or 'Manşet'} ({len(message)} karakter) -----\n{message}")
        return 0
    parts = commit_digest(ctx.conn, plan, ctx.clock, ctx.chat_id)
    print(f"Özet {parts} parça olarak kuyruğa alındı; 'newsbot once' ya da çalışan süreç gönderecek.")
    return 0


async def cmd_send_test(ctx: Context, args: argparse.Namespace) -> int:
    if not isinstance(ctx.sender, AiogramSender):
        print("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID tanımlı olmalı.", file=sys.stderr)
        return 1
    from aiogram.exceptions import TelegramAPIError

    bot = ctx.sender.bot
    chat_id = tg_chat(ctx.chat_id)
    thread_id = None
    if args.section:
        if args.section not in topics_for(ctx.conn, ctx.chat_id):
            print(f"'{args.section}' için kayıtlı konu yok. Önce 'newsbot setup-forum' çalıştırın.", file=sys.stderr)
            return 1
        thread_id = thread_for(ctx.conn, ctx.chat_id, ctx.app.topic_key(args.section))
    try:
        me = await bot.get_me()
        chat = await bot.get_chat(chat_id)
        member = await bot.get_chat_member(chat_id, me.id)
        can_post = member.status == "creator" or bool(getattr(member, "can_post_messages", False))
        print(f"Bot: @{me.username}\nSohbet: {chat.title} (id {chat.id}, tür {chat.type})\nBot durumu: {member.status}")
        if chat.type == "channel" and not can_post:
            print("Bot bu kanalda mesaj paylaşma yetkisine sahip değil.", file=sys.stderr)
            return 1
        await bot.send_message(
            chat_id, "newsbot bağlantı testi: bot buraya mesaj gönderebiliyor.", message_thread_id=thread_id
        )
    except TelegramAPIError as exc:
        print(f"Telegram hatası: {exc}", file=sys.stderr)
        return 1
    print("Test mesajı gönderildi.")
    return 0


async def cmd_setup_forum(ctx: Context, args: argparse.Namespace) -> int:
    """Konulu grupta gazetenin bölümlerini kurar; yeniden çalıştırılabilir."""
    if not isinstance(ctx.sender, AiogramSender):
        print("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID tanımlı olmalı.", file=sys.stderr)
        return 1
    known = {topic.key for topic in wanted_topics(ctx.app)}
    for key in args.forget:
        ctx.conn.execute("DELETE FROM topics WHERE chat_id = ? AND key = ?", (ctx.chat_id, key))
    for pair in args.adopt:
        key, _, value = pair.partition("=")
        if key not in known or not value.isdigit():
            print(f"--adopt biçimi 'anahtar=konu_id' olmalı; geçerli anahtarlar: {', '.join(sorted(known))}", file=sys.stderr)
            return 1
        # Ad boş kaydedilir: kurulum konunun Telegram'daki adını yapılandırmadaki adla günceller.
        save_topic(ctx.conn, ctx.chat_id, key, int(value), "", ctx.clock.now())

    report = await setup_forum(
        ctx.sender.bot, ctx.conn, ctx.app, ctx.chat_id, ctx.clock.now(), close=not args.no_close, prune=args.prune
    )
    if report.problem:
        print(report.problem, file=sys.stderr)
    _print_topics(ctx)
    if not report.ok:
        return 1
    print(
        f"\nOluşturulan: {len(report.created)}, adı güncellenen: {len(report.renamed)}, "
        f"kapatılan: {len(report.closed)}, silinen: {len(report.deleted)}"
    )
    if not report.general_hidden:
        print("Not: 'Genel' konusu gizlenemedi; grup ayarlarından elle gizleyebilirsiniz.")
    if report.can_post_when_closed is True:
        print("Deneme başarılı: bot kapalı konuya yazabiliyor. Haber bölümleri üyeler için salt okunur.")
    elif report.can_post_when_closed is False:
        print(
            "UYARI: bot kapalı konuya yazamadı. Konular yeniden açıldı; haber bölümleri şu an herkese açık.\n"
            "Seçenekler: grubu tümüyle salt okunur yapıp sohbeti ayrı gruba almak ya da üyelerin haber\n"
            "bölümlerine yazdıklarını botun silmesi (botun sürekli dinlediği sonraki aşama)."
        )
        return 2
    return 0


def _print_topics(ctx: Context) -> None:
    topics = topics_for(ctx.conn, ctx.chat_id)
    if not topics:
        print("Konular: (yok; mesajlar düz akışa gider)")
        return
    print(f"{'anahtar':<14}{'konu id':>8}  {'durum':<8}ad")
    for topic in wanted_topics(ctx.app):
        row = topics.get(topic.key)
        if row is None:
            print(f"{topic.key:<14}{'-':>8}  {'eksik':<8}{topic.name}")
        else:
            print(f"{topic.key:<14}{row['thread_id']:>8}  {'kapalı' if row['closed'] else 'açık':<8}{row['name']}")


async def cmd_invite(ctx: Context, _args: argparse.Namespace) -> int:
    """Botu gerekli yetkilerle gruba ya da kanala yönetici olarak ekleyen linkleri yazar."""
    if not ctx.settings.telegram_bot_token:
        print("Önce .env dosyasına TELEGRAM_BOT_TOKEN yazın.", file=sys.stderr)
        return 1
    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError

    bot = Bot(token=ctx.settings.telegram_bot_token.get_secret_value())
    try:
        me = await bot.get_me()
    except TelegramAPIError as exc:
        print(f"Telegram hatası: {exc}", file=sys.stderr)
        return 1
    finally:
        await bot.session.close()
    rights = "manage_topics+delete_messages+pin_messages+restrict_members+change_info"
    print("Konulu gruba eklemek için (bağlantıyı Telegram'da açın, grubu seçin, yetkileri onaylayın):")
    print(f"  https://t.me/{me.username}?startgroup&admin={rights}")
    print("Kanala eklemek için:")
    print(f"  https://t.me/{me.username}?startchannel&admin=post_messages")
    return 0


async def cmd_find_chat(ctx: Context, _args: argparse.Namespace) -> int:
    """Botun eklendiği kanal ve grupları listeler; TELEGRAM_CHAT_ID için sayısal id buradan alınır."""
    if not ctx.settings.telegram_bot_token:
        print("Önce .env dosyasına TELEGRAM_BOT_TOKEN yazın.", file=sys.stderr)
        return 1
    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError
    from aiogram.utils.token import TokenValidationError

    try:
        bot = Bot(token=ctx.settings.telegram_bot_token.get_secret_value())
    except TokenValidationError:
        print("TELEGRAM_BOT_TOKEN biçimi geçersiz; @BotFather'ın verdiği değeri aynen kopyalayın.", file=sys.stderr)
        return 1
    try:
        me = await bot.get_me()
        updates = await bot.get_updates(timeout=0, allowed_updates=["message", "channel_post", "my_chat_member"])
    except TelegramAPIError as exc:
        print(f"Telegram hatası: {exc}", file=sys.stderr)
        return 1
    finally:
        await bot.session.close()

    chats = {}
    for update in updates:
        for part in (update.my_chat_member, update.channel_post, update.message):
            if part is not None:
                chats[part.chat.id] = part.chat
    print(f"Bot: @{me.username}")
    if not chats:
        print(
            "Henüz görünen bir sohbet yok. Botu gruba ya da kanala yönetici olarak ekleyin ('newsbot invite' "
            "gerekli linki verir) ve komutu yeniden çalıştırın."
        )
        return 1
    print(f"{'id':<18}{'tür':<12}ad")
    for chat in chats.values():
        print(f"{chat.id:<18}{chat.type:<12}{chat.title or chat.full_name or ''}")
    print("\nGrubun (ya da kanalın) id değerini .env dosyasında TELEGRAM_CHAT_ID olarak yazın.")
    return 0


async def cmd_status(ctx: Context, _args: argparse.Namespace) -> int:
    conn = ctx.conn
    now = ctx.clock.now()
    used = conn.execute(
        "SELECT COALESCE(SUM(requests), 0), COALESCE(SUM(http_429), 0) FROM llm_usage WHERE pacific_date = ?",
        (pacific_date(now),),
    ).fetchone()
    print(f"Son döngü: {kv_get(conn, LAST_TICK_KEY) or '-'}")
    print(f"LLM bugün: {used[0]} / {ctx.settings.llm_daily_budget} istek, {used[1]} adet 429")
    print(f"LLM bloke: {kv_get(conn, 'llm_blocked_until') or '-'}")
    print(f"Uzun okuma: {'açık' if ctx.settings.telegraph_access_token else 'kapalı (TELEGRAPH_ACCESS_TOKEN yok)'}")
    for table, column in (("items", "status"), ("stories", "status"), ("outbox", "state")):
        counts = conn.execute(f"SELECT {column} AS k, COUNT(*) AS n FROM {table} GROUP BY {column} ORDER BY n DESC")
        print(f"{table}: " + ", ".join(f"{row['k']}={row['n']}" for row in counts))
    _print_topics(ctx)
    print("Kaynaklar:")
    for row in conn.execute("SELECT * FROM source_state ORDER BY source_id"):
        health = "ok" if not row["consecutive_failures"] else f"{row['consecutive_failures']} hata: {row['last_error']}"
        print(f"  {row['source_id']:<28}son başarı {row['last_ok_at'] or '-':<22}{health}")
    return 0


async def cmd_healthcheck(ctx: Context, _args: argparse.Namespace) -> int:
    last_tick = kv_get(ctx.conn, LAST_TICK_KEY)
    healthy = bool(last_tick) and ctx.clock.now() - from_iso(last_tick) <= HEALTHY_TICK_AGE
    return 0 if healthy else 1


async def cmd_loglevel(ctx: Context, args: argparse.Namespace) -> int:
    kv_set(ctx.conn, LOG_LEVEL_KEY, args.level.upper())
    print(f"Log seviyesi {args.level.upper()} olarak ayarlandı; çalışan süreç bir sonraki döngüde uygular.")
    return 0


async def cmd_telegraph_setup(ctx: Context, args: argparse.Namespace) -> int:
    """Uzun okuma sayfaları için Telegraph hesabı açar; anahtarı ekrana yazmadan .env dosyasına ekler."""
    secret = ctx.settings.telegraph_access_token
    token = secret.get_secret_value() if secret else None
    author = ctx.settings.telegraph_author_name
    if ctx.dry_run:
        print("Kuru çalıştırma: Telegraph'a istek atılmaz (hesap ve sayfalar geri alınamaz).")
        print(f"Anahtar: {'tanımlı' if token else 'tanımlı değil'}; yazar adı: {author}")
        return 0
    try:
        if token is None:
            token = await create_account(ctx.http, TELEGRAPH_SHORT_NAME, author)
            with ENV_FILE.open("a", encoding="utf-8") as env:
                env.write(f"\nTELEGRAPH_ACCESS_TOKEN={token}\n")
            print(f"Telegraph hesabı açıldı; anahtar {ENV_FILE} dosyasına TELEGRAPH_ACCESS_TOKEN olarak eklendi.")
        else:
            print("TELEGRAPH_ACCESS_TOKEN zaten tanımlı; yeni hesap açılmadı.")
        if args.test_page:
            nodes = [
                element("p", "Bu, uzun okuma sayfalarının görünümünü denemek için açılmış bir deneme sayfasıdır."),
                element("h3", "Ara başlık"),
                element("ul", element("li", "Birinci madde"), element("li", "İkinci madde")),
                element("hr"),
                element("p", element("i", "Deneme içeriği.")),
            ]
            url = await create_page(ctx.http, token, "Deneme sayfası", nodes, author)
            print(f"Deneme sayfası: {url}")
            print("Linki Telegram'da ve şirket ağında açmayı deneyin. Sayfa herkese açıktır ve silinemez.")
    except TelegraphError as exc:
        print(f"Telegraph isteği başarısız: {exc}", file=sys.stderr)
        return 1
    return 0


async def cmd_eval(ctx: Context, args: argparse.Namespace) -> int:
    from .evaluation import run_eval

    return await run_eval(ctx, Path(args.file))


async def cmd_intro(ctx: Context, _args: argparse.Namespace) -> int:
    """Tanıtım mesajını Manşet'e (yoksa Sohbet'e) gönderir ve sabitler (varsa günceller); botun adını ve
    profil metinlerini ayarlar."""
    if not isinstance(ctx.sender, AiogramSender):
        print("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID tanımlı olmalı.", file=sys.stderr)
        return 1
    print(await publish_intro(ctx, AiogramReceiver(ctx.sender.bot)))
    return 0


async def cmd_brand(ctx: Context, _args: argparse.Namespace) -> int:
    """Logoyu botun ve grubun fotoğrafı yapar, konu simgelerini ayarlar, sohbet içi aramayı açar."""
    if not isinstance(ctx.sender, AiogramSender):
        print("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID tanımlı olmalı.", file=sys.stderr)
        return 1
    print(strip_tags(await apply_branding(ctx, AiogramReceiver(ctx.sender.bot))))
    return 0


async def cmd_sample(ctx: Context, _args: argparse.Namespace) -> int:
    """Gönderinin görünümünü denemek için yöneticinin özel sohbetine örnek bir haber gönderir."""
    if not isinstance(ctx.sender, AiogramSender) or not ctx.settings.admin_ids:
        print("TELEGRAM_BOT_TOKEN ve ADMIN_USER_IDS tanımlı olmalı.", file=sys.stderr)
        return 1
    story = StoryView(
        title="Örnek haber: Python 3.15 yayınlandı",
        url="https://www.python.org/downloads/",
        section="software", score=8, section_label="Yazılım Geliştirme",
        summary="Bu bir görünüm denemesidir. Yeni JIT varsayılan olarak açık geliyor; ortalama %15 hız artışı bildiriliyor.",
        details=["JIT derleyici varsayılan olarak etkin", "Hata mesajları daha açıklayıcı", "Eski C API'lerinin bir kısmı kaldırıldı"],
        why="Çoğu servis kod değişikliği olmadan hızlanır; yükseltmeden önce bağımlılıkları denemek gerekir.",
        tags=["python"], event_type="major_release",
        discussion_url="https://news.ycombinator.com/", discussion_points=640,
    )
    message_id = await ctx.sender.send(
        str(ctx.settings.admin_ids[0]), render_post(story, links=False), html=True,
        preview_url="https://www.python.org/static/opengraph-icon-200x200.png", silent=True,
        buttons=post_buttons(story), large_preview=True,
    )
    print(f"Örnek gönderi yöneticinin özel sohbetine gönderildi (mesaj {message_id}).")

    # Özet kapağı ve Telegram içi uzun okuma (zengin mesaj) örnekleri.
    admin = str(ctx.settings.admin_ids[0])
    cover = draw_cover(
        ctx.settings.data_dir / "media", "sample-cover", label="Günün Özeti", date_text=turkish_date(ctx.clock.now().date()),
        headlines=[story.title, "Örnek ikinci haber başlığı", "Örnek üçüncü haber başlığı"],
        stats="128 haber tarandı · 17 haber paylaşıldı",
    )
    if cover:
        await ctx.sender.send(admin, "<b>Örnek özet kapağı</b>", html=True, preview_url=None, silent=True, photo=cover)
        print("Örnek özet kapağı gönderildi.")
    content = {
        "lead": "Bu, Telegram içinde açılan uzun okumanın görünüm denemesidir.",
        "sections": [
            {"heading": "Ne oldu", "lines": ["Örnek paragraf: duyurunun ne olduğu, kimin yaptığı ve öncesine göre neyin değiştiği burada anlatılır."], "list": False},
            {"heading": "Ayrıntılar", "lines": ["Sürüm 3.15", "JIT varsayılan olarak açık", "Lisans değişmedi"], "list": True},
            {"heading": "Ne yapmalı", "lines": ["Bağımlılıkları yeni sürümle deneyin", "Sürüm notlarını okuyun"], "list": True},
        ],
        "source_url": story.url, "source_name": "python.org",
    }
    try:
        await ctx.sender.send(
            admin, render_longread_text(story.title, content), html=True, preview_url=None, silent=True,
            rich_html=render_longread_rich(story.title, content), buttons=[[{"text": "📖 Kaynağı aç", "url": story.url}]],
        )
        print("Örnek uzun okuma zengin mesaj olarak gönderildi.")
    except SendBadRequest as exc:
        print(f"Zengin mesaj kabul edilmedi ({exc}); uzun okumalar klasik mesaj olarak gidecek.")
    return 0


COMMANDS: dict[str, tuple[Callable[[Context, argparse.Namespace], Awaitable[int]], str]] = {
    "run": (cmd_run, "Sürekli çalışır (60 saniyede bir döngü)."),
    "once": (cmd_once, "Tek döngü çalıştırır ve özetini yazar."),
    "collect": (cmd_collect, "Tüm kaynakları şimdi çeker ve sonucu tablo olarak yazar."),
    "triage": (cmd_triage, "Bekleyen haberleri şimdi sınıflandırır ve puan dökümünü yazar."),
    "report": (cmd_report, "Son hikâyeleri puan dökümüyle listeler."),
    "digest": (cmd_digest, "Günün Özeti'ni şimdi hazırlar (--dry-run ile yalnızca gösterir)."),
    "invite": (cmd_invite, "Botu gruba ya da kanala yönetici olarak ekleme linklerini yazar."),
    "find-chat": (cmd_find_chat, "Botun eklendiği kanal ve grupların id'lerini listeler."),
    "setup-forum": (cmd_setup_forum, "Konulu grupta gazetenin bölümlerini (konularını) kurar."),
    "intro": (cmd_intro, "Tanıtım mesajını gönderir, sabitler; botun adını ve profilini ayarlar."),
    "brand": (cmd_brand, "Logoyu bot ve grup fotoğrafı yapar, konu simgelerini ayarlar, sohbet içi aramayı açar."),
    "sample": (cmd_sample, "Görünümü denemek için yöneticiye örnek haber, özet kapağı ve uzun okuma gönderir."),
    "send-test": (cmd_send_test, "Bot yetkisini denetler ve test mesajı gönderir (--section ile bir bölüme)."),
    "telegraph-setup": (cmd_telegraph_setup, "Uzun okuma sayfaları için Telegraph hesabı açar (--test-page ile dener)."),
    "status": (cmd_status, "Kota kullanımı, kuyruklar ve kaynak sağlığı."),
    "healthcheck": (cmd_healthcheck, "Son döngü yakın zamanda çalıştıysa 0 ile çıkar."),
    "loglevel": (cmd_loglevel, "Çalışan sürecin log seviyesini değiştirir."),
    "eval": (cmd_eval, "Etiketli altın set üzerinde triage doğruluğunu ölçer."),
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="newsbot", description="Teknoloji gazetesi botu")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, (_handler, help_text) in COMMANDS.items():
        command = sub.add_parser(name, help=help_text)
        command.add_argument(
            "--dry-run", action="store_true",
            help="Telegram'a göndermez, mesajları ekrana yazar. 'collect' ile birlikte veritabanına da yazmaz.",
        )
        if name == "report":
            command.add_argument("--hours", type=int, default=24)
        if name == "send-test":
            command.add_argument("--section", help="Mesajın gideceği konu: bir bölüm kimliği, 'front' ya da 'chat'.")
        if name == "setup-forum":
            command.add_argument("--no-close", action="store_true", help="Haber konularını üyelere kapatmaz.")
            command.add_argument(
                "--prune", action="store_true",
                help="Yapılandırmada artık olmayan konuları içindeki mesajlarla birlikte siler (geri alınamaz).",
            )
            command.add_argument(
                "--adopt", action="append", default=[], metavar="ANAHTAR=KONU_ID",
                help="Elle oluşturulmuş bir konuyu bir bölüme bağlar (yinelenebilir).",
            )
            command.add_argument(
                "--forget", action="append", default=[], metavar="ANAHTAR",
                help="Bir konunun kaydını siler; komut onu yeniden oluşturur (Telegram'da silinmiş konu için).",
            )
        if name == "telegraph-setup":
            command.add_argument("--test-page", action="store_true", help="Görünümü denemek için bir deneme sayfası yayınlar.")
        if name == "loglevel":
            command.add_argument("level", choices=["DEBUG", "INFO", "WARNING", "ERROR"], type=str.upper)
        if name == "eval":
            command.add_argument("--file", default="tests/fixtures/golden_set.jsonl")
    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows konsolunun varsayılan kod sayfası Türkçe karakterlerde hata verebilir.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    settings = Settings()
    # Komut çıktısı okunabilir kalsın diye tek seferlik komutlarda yalnızca uyarılar loglanır.
    one_shot_quiet = args.command not in ("run", "once")
    setup_logging("WARNING" if one_shot_quiet and settings.log_level == "INFO" else settings.log_level, settings.environment)

    handler = COMMANDS[args.command][0]

    async def runner() -> int:
        ctx = build_context(
            settings, dry_run=args.dry_run, memory_db=args.dry_run and args.command == "collect",
            listen=args.command == "run",
        )
        try:
            return await handler(ctx, args)
        finally:
            await _close(ctx)

    try:
        return asyncio.run(runner())
    except KeyboardInterrupt:
        return 130
    except Exception:
        # Sürecin dış sınırı: yakalanmamış hata burada bir kez loglanır.
        log.critical("command crashed", _event="app.crashed", command=args.command, exc_info=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
