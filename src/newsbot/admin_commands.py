"""Telegram'dan yönetim: bota özelden yazılan komutlar ve düğmeli panel.

Komutlar yalnızca özel sohbette çalışır ve role göre açılır (bkz. `roles`): yöneticiler kaynakları
yönetir, durumu ve raporu görür; ayarlar, yayını duraklatma ve silme yalnızca kurucudadır. Grupta
yazılan komutlar ve yetkisiz kullanıcılar yanıt almaz. Her işlem kim tarafından yapıldığıyla loglanır.
"""

from __future__ import annotations

import html
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

from . import follows, overrides
from .clock import local_day_start, pacific_date, to_iso
from .db import backup, kv_get, kv_set
from .feedback import REPORT_DAYS, source_stats, weekly_report
from .intro import publish_intro
from .managed_sources import (
    SourceError,
    add_source,
    discover_feed,
    effective_sources,
    is_managed,
    remove_source,
    set_enabled,
)
from .observability import get_logger
from .roles import FOUNDER, ROLE_NAMES, group_admins
from .telegram.format import SAFE_LIMIT, pack_blocks
from .telegram.inbox import ActionError, IncomingCallback, IncomingMessage
from .telegram.keyboard import Buttons, action_button
from .telegram.forum import plain_name
from .telegram.topics import FRONT, thread_for

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

PAUSED_KEY = "publishing_paused"
FAILING_AFTER = 3  # art arda bu kadar hata alan kaynak listede uyarıyla görünür
ADMIN_COMMANDS: list[tuple[str, str]] = [
    ("panel", "Yönetim paneli"),
    ("kaynaklar", "Takip edilen kaynakları listeler"),
    ("kaynak", "Kaynağın kartı: /kaynak <id>"),
    ("kaynak_ekle", "Yeni kaynak ekler: /kaynak_ekle <adres> [bölüm]"),
    ("kaynak_kapat", "Bir kaynağı durdurur: /kaynak_kapat <id>"),
    ("kaynak_ac", "Durdurulmuş kaynağı açar: /kaynak_ac <id>"),
    ("durum", "Botun durumu: son döngü, kota, kuyruk"),
    ("rapor", "Son 7 günün raporu: bölümler, kaynaklar, tepkiler"),
    ("yardim", "Komutları gösterir"),
]
FOUNDER_COMMANDS: list[tuple[str, str]] = [
    ("ayarlar", "Ayarları değiştirir: eşikler, sınırlar, saatler, görünüm"),
    ("duraklat", "Yayını duraklatır (haberler toplanmaya devam eder)"),
    ("devam", "Duraklatılmış yayını sürdürür"),
    ("kaynak_sil", "Telegram'dan eklenmiş kaynağı siler: /kaynak_sil <id>"),
    ("duyuru", "Gruba bildirimli duyuru yazar: /duyuru <metin>"),
    ("tanitim", "Tanıtım mesajını gönderir, sabitler; bot profilini ayarlar"),
    ("marka", "Logoyu, konu simgelerini ve sohbet içi aramayı uygular"),
    ("yedek", "Veritabanının yedeğini bu sohbete gönderir"),
    ("roller", "Kim neyi yapabilir"),
]
COMMANDS = ADMIN_COMMANDS  # geriye dönük ad
_FOUNDER_ONLY = {name for name, _ in FOUNDER_COMMANDS}


@dataclass
class Reply:
    text: str
    buttons: Buttons | None = None
    rich_html: str | None = None  # zengin mesaj hali; gönderilemezse `text` gider


@dataclass
class CallbackResult:
    notice: str = ""  # düğmeye basana gösterilen kısa bildirim
    edit: Reply | None = None  # düğmenin bulunduğu mesajın yeni hali
    replies: list[Reply] = field(default_factory=list)  # yeni mesaj(lar)
    url: str | None = None  # düğmeye basanı bu adrese götürür (ör. bota özelden açan link)


def commands_for(role: str) -> list[tuple[str, str]]:
    return ADMIN_COMMANDS[:-1] + FOUNDER_COMMANDS + ADMIN_COMMANDS[-1:] if role == FOUNDER else list(ADMIN_COMMANDS)


def is_paused(ctx: Context) -> bool:
    return kv_get(ctx.conn, PAUSED_KEY) == "1"


def refresh_sources(ctx: Context) -> None:
    """Veritabanındaki kaynak ayarlarını çalışan yapılandırmaya uygular."""
    if ctx.base_sources is None:
        ctx.base_sources = list(ctx.app.sources)
    ctx.app.sources = effective_sources(ctx.base_sources, ctx.conn)


# --- komutlar -----------------------------------------------------------------


async def handle_command(ctx: Context, message: IncomingMessage, role: str = FOUNDER) -> list[Reply]:
    """Komutu çalıştırır; gönderilecek mesaj(lar)ı döner. Çağıran taraf rolün en az yönetici olduğunu denetler."""
    parts = message.text.split()
    command = parts[0].lstrip("/").split("@", 1)[0].lower()
    args = parts[1:]
    outcome = "ok"
    try:
        if command in _FOUNDER_ONLY and role != FOUNDER:
            outcome = "denied"
            return [Reply("Bu komut yalnızca kurucuya açık.")]
        if command in ("start", "help", "yardim"):
            return [Reply(_help(role))]
        if command == "panel":
            return [_panel(ctx, role)]
        if command == "kaynaklar":
            return _list_sources(ctx)
        if command == "kaynak":
            return [_source_card(ctx, _find(ctx, args, "kaynak"), role)]
        if command == "durum":
            return [Reply(_status(ctx))]
        if command == "rapor":
            return [Reply(weekly_report(ctx.conn, ctx.app, ctx.clock.now(), ctx.settings.llm_daily_budget))]
        if command == "kaynak_ekle":
            return [Reply(await _add(ctx, message.user_id, args))]
        if command in ("kaynak_kapat", "kaynak_ac"):
            source = _find(ctx, args, command)
            return [Reply(_toggle(ctx, source.id, message.user_id, enabled=command == "kaynak_ac"))]
        if command == "kaynak_sil":
            return [Reply(_remove(ctx, _find(ctx, args, command).id))]
        if command == "ayarlar":
            return [_settings_home(ctx)]
        if command in ("duraklat", "devam"):
            return [Reply(_set_paused(ctx, command == "duraklat"))]
        if command == "roller":
            return [Reply(await _roles(ctx))]
        if command == "tanitim":
            if ctx.receiver is None:
                return [Reply("Bu komut yalnızca sürekli çalışan süreçte kullanılabilir.")]
            return [Reply(await publish_intro(ctx, ctx.receiver))]
        if command == "yedek":
            return [Reply(await _send_backup(ctx, message.chat_id))]
        if command == "duyuru":
            return [_announce_draft(ctx, message)]
        if command == "marka":
            if ctx.receiver is None:
                return [Reply("Bu komut yalnızca sürekli çalışan süreçte kullanılabilir.")]
            from .branding import apply_branding

            return [Reply(await apply_branding(ctx, ctx.receiver))]
        outcome = "unknown_command"
        return [Reply("Bu komutu tanımıyorum. Komutlar için /yardim yazın.")]
    except SourceError as exc:
        outcome = "rejected"
        return [Reply(f"⚠️ {html.escape(str(exc))}")]
    finally:
        # Denetim kaydı: kim, hangi komut, sonuç. Komutun argümanları (adresler) loglanmaz.
        log.info(
            "admin command handled", _event="admin.command", actor_id=message.user_id, role=role, command=command,
            outcome=outcome,
        )


def _help(role: str) -> str:
    lines = [f"<b>Yönetim komutları</b> ({ROLE_NAMES[role]})", ""]
    lines += [f"/{name} — {html.escape(description)}" for name, description in commands_for(role)]
    lines += [
        "",
        "Komutlar yalnızca bu özel sohbette çalışır. Değişiklikler hemen geçerli olur; sunucuya dokunmak gerekmez.",
        "Üye komutları: bir link gönderin (özetini alırsınız) ya da /ara &lt;kelime&gt; yazın.",
    ]
    return "\n".join(lines)


def _panel(ctx: Context, role: str) -> Reply:
    conn, now = ctx.conn, ctx.clock.now()
    day_start = to_iso(local_day_start(now, ctx.tz))
    posted = conn.execute("SELECT COUNT(*) FROM stories WHERE posted_at >= ?", (day_start,)).fetchone()[0]
    used = conn.execute(
        "SELECT COALESCE(SUM(requests), 0) FROM llm_usage WHERE pacific_date = ?", (pacific_date(now),)
    ).fetchone()[0]
    paused = is_paused(ctx)
    text = "\n".join([
        "<b>Yönetim paneli</b>",
        f"Yayın: {'⏸ duraklatıldı' if paused else '▶️ açık'}",
        f"Kaynaklar: {len(ctx.app.enabled_sources)} açık · Bugün {posted} gönderi · LLM {used} / {ctx.settings.llm_daily_budget}",
    ])
    buttons = [
        [action_button("📡 Kaynaklar", "m:sources"), action_button("📊 Durum", "m:status")],
        [action_button("📈 Rapor", "m:report")],
    ]
    if role == FOUNDER:
        buttons[1].append(action_button("⚙️ Ayarlar", "m:settings"))
        buttons.append(
            [action_button("▶️ Yayını sürdür", "m:resume", "success")] if paused
            else [action_button("⏸ Yayını duraklat", "m:pause", "danger")]
        )
    return Reply(text, buttons)


def _set_paused(ctx: Context, paused: bool) -> str:
    kv_set(ctx.conn, PAUSED_KEY, "1" if paused else "0")
    if paused:
        return "⏸ Yayın duraklatıldı. Haberler toplanmaya devam eder; gönderiler /devam ile sürer."
    return "▶️ Yayın sürüyor. Bekleyen haberler sıradaki döngüde paylaşılır."


ANNOUNCE_CHARS = 3000


def _announce_key(user_id: int | None) -> str:
    return f"announce:{user_id}"


def _announce_draft(ctx: Context, message: IncomingMessage) -> Reply:
    """Duyuru taslağını saklar ve önizlemesini onay düğmeleriyle gösterir; onaylanmadan yayınlanmaz."""
    text = message.text.partition(" ")[2].strip()
    where = html.escape(plain_name(ctx.app.home_topic_name))
    if not text:
        return Reply(
            f"Kullanım: <code>/duyuru metin</code>\nMetin, onayınızdan sonra {where} konusunda bildirimli olarak "
            "yayınlanır (ör. bakım duyurusu, etkinlik, yeni bölüm)."
        )
    body = html.escape(text[:ANNOUNCE_CHARS], quote=False)
    kv_set(ctx.conn, _announce_key(message.user_id), body)
    preview = f"<i>Önizleme — {where} konusunda böyle görünecek:</i>\n\n📣 <b>Duyuru</b>\n\n{body}"
    return Reply(preview, [[action_button("📣 Yayınla", "an:1", "primary"), action_button("Vazgeç", "an:0")]])


def _announce_action(ctx: Context, callback: IncomingCallback, publish: bool) -> CallbackResult:
    key = _announce_key(callback.user_id)
    body = kv_get(ctx.conn, key)
    if not body:
        return CallbackResult(notice="Bekleyen duyuru yok.")
    kv_set(ctx.conn, key, "")
    if not publish:
        return CallbackResult(notice="Vazgeçildi.", edit=Reply("Duyuru yayınlanmadı."))
    ctx.conn.execute(
        "INSERT OR IGNORE INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, silent, state, created_at) "
        "VALUES (?, 'headline', ?, ?, ?, 0, 'pending', ?)",
        (
            f"announce:{callback.update_id}", ctx.chat_id, thread_for(ctx.conn, ctx.chat_id, FRONT),
            f"📣 <b>Duyuru</b>\n\n{body}", to_iso(ctx.clock.now()),
        ),
    )
    log.info("announcement queued", _event="admin.announcement", actor_id=callback.user_id, chars=len(body))
    where = html.escape(plain_name(ctx.app.home_topic_name))
    return CallbackResult(notice="Duyuru yayınlanıyor.", edit=Reply(f"✅ {where} konusunda yayınlandı:\n\n{body}"))


async def _send_backup(ctx: Context, chat_id: str) -> str:
    """Veritabanının tutarlı bir kopyasını kurucunun özel sohbetine dosya olarak gönderir."""
    if ctx.receiver is None:
        return "Bu komut yalnızca sürekli çalışan süreçte kullanılabilir."
    stamp = to_iso(ctx.clock.now()).replace(":", "").replace("-", "")
    path = ctx.settings.data_dir / "backups" / f"manual-{stamp}.db"
    try:
        backup(ctx.conn, path)
        await ctx.receiver.send_document(chat_id, path, "Veritabanı yedeği. Geri yüklemek için sunucuda data/newsbot.db yerine koyun.")
    except (ActionError, OSError) as exc:
        log.warning("backup delivery failed", _event="admin.backup_failed", error=type(exc).__name__)
        return "⚠️ Yedek gönderilemedi. Sunucudaki gecelik yedekler data/backups klasöründe duruyor."
    finally:
        path.unlink(missing_ok=True)
    return "Yedek yukarıda. Dosyada üyelerin adları ve paylaşımları da bulunur; başkasına iletmeyin."


async def _roles(ctx: Context) -> str:
    admins = await group_admins(ctx, refresh=True)
    founders = sum(status == "creator" for status in admins.values())
    lines = [
        "<b>Roller</b>",
        f"<b>Kurucu</b> — grubun sahibi ve sunucudaki ADMIN_USER_IDS listesi ({founders + len(ctx.settings.admin_ids)} kişi): "
        "her şey; ayarlar, yayını duraklatma, kaynak silme.",
        f"<b>Yönetici</b> — grubun yöneticileri ({len(admins) - founders} kişi): kaynak ekleme, açma, kapatma; durum ve rapor.",
        "<b>Üye</b> — grubun üyeleri: kişisel asistanda link özeti (Linkler'e konur), arşivde arama, konu takibi.",
        "",
        "Birine yönetici yetkisi vermek için onu Telegram'da grubun yöneticisi yapın; almak için yöneticilikten "
        "çıkarın. Bot değişikliği birkaç dakika içinde görür.",
    ]
    return "\n".join(lines)


# --- kaynaklar ----------------------------------------------------------------


def _find(ctx: Context, args: list[str], command: str):
    if not args:
        raise SourceError(f"Kullanım: /{command} <id> (id'ler için /kaynaklar)")
    refresh_sources(ctx)
    source = ctx.app.source(args[0])
    if source is None:
        raise SourceError(f"'{args[0]}' kimlikli bir kaynak yok. Liste için /kaynaklar yazın.")
    return source


def _list_sources(ctx: Context) -> list[Reply]:
    refresh_sources(ctx)
    states = {row["source_id"]: row for row in ctx.conn.execute("SELECT * FROM source_state")}
    sources = ctx.app.sources
    enabled = sum(source.enabled for source in sources)

    groups: dict[str | None, list[str]] = {}
    for source in sources:
        state = states.get(source.id)
        failures = state["consecutive_failures"] if state else 0
        icon = "⏸" if not source.enabled else ("⚠️" if failures >= FAILING_AFTER else "✅")
        line = f"{icon} <code>{html.escape(source.id)}</code> — {html.escape(source.name)}"
        if is_managed(ctx.conn, source.id):
            line += " ➕"
        if source.enabled and failures >= FAILING_AFTER:
            line += f" ({failures} hata)"
        groups.setdefault(source.section_hint, []).append(line)

    blocks = [f"<b>Kaynaklar</b> — {enabled} açık, {len(sources) - enabled} kapalı"]
    order = [section.id for section in ctx.app.sections if section.id in groups]
    order += [key for key in groups if key not in order]
    for key in order:
        section = ctx.app.section(key)
        heading = section.name if section else "Genel (bölüm ipucu yok)"
        blocks.append("\n".join([f"<b>{html.escape(heading)}</b>", *groups[key]]))
    blocks.append(
        "✅ açık · ⏸ kapalı · ⚠️ çekilemiyor · ➕ Telegram'dan eklendi\n"
        "Ayrıntı ve düğmeler için: /kaynak &lt;id&gt; · Yeni kaynak: /kaynak_ekle &lt;adres&gt; [bölüm]"
    )
    return [Reply("\n\n".join(part)) for part in pack_blocks(blocks, SAFE_LIMIT)]


def _source_card(ctx: Context, source, role: str) -> Reply:
    state = ctx.conn.execute("SELECT * FROM source_state WHERE source_id = ?", (source.id,)).fetchone()
    stats = source_stats(ctx.conn, ctx.clock.now() - timedelta(days=REPORT_DAYS)).get(source.id)
    section = ctx.app.section(source.section_hint)
    managed = is_managed(ctx.conn, source.id)
    lines = [
        f"<b>{html.escape(source.name)}</b> {'✅ açık' if source.enabled else '⏸ kapalı'}",
        f"<code>{html.escape(source.id)}</code> · {html.escape(source.kind)}" + (" · ➕ Telegram'dan eklendi" if managed else ""),
        html.escape(source.url),
        f"Bölüm ipucu: {html.escape(section.label) if section else 'yok'} · "
        f"{'resmi kaynak' if source.tier == 1 else 'ikincil kaynak'} · en fazla {source.max_score} puan",
        f"Günde en fazla {source.daily_cap} haber · {source.poll_minutes} dakikada bir bakılır",
    ]
    if state and state["last_ok_at"]:
        lines.append(f"Son başarılı çekim: {html.escape(state['last_ok_at'])}")
    if state and state["consecutive_failures"]:
        lines.append(f"⚠️ Art arda {state['consecutive_failures']} hata: {html.escape((state['last_error'] or '')[:150])}")
    posts, likes, dislikes = (stats["posts"], stats["likes"], stats["dislikes"]) if stats else (0, 0, 0)
    lines.append(f"Son {REPORT_DAYS} gün: {posts} gönderi · 👍 {likes} · 👎 {dislikes}")

    toggle = action_button("⏸ Kapat", f"t:{source.id}:0", "danger") if source.enabled else action_button("▶️ Aç", f"t:{source.id}:1", "success")
    row = [toggle]
    if managed and role == FOUNDER:
        row.append(action_button("🗑 Sil", f"x:{source.id}"))
    return Reply("\n".join(lines), [row])


async def _add(ctx: Context, actor: int | None, args: list[str]) -> str:
    section_ids = ", ".join(ctx.app.section_ids)
    if not args:
        return (
            "Kullanım: /kaynak_ekle &lt;adres&gt; [bölüm]\n"
            "Adres şunlardan biri olabilir: bir RSS/Atom feed'i, feed'i olan bir site, bir GitHub deposu "
            "(sürümleri izlenir), herkese açık bir Telegram kanalı (@kanal ya da t.me/kanal) ya da feed'i "
            "olmayan bir haber sayfası (sayfaya eklenen yeni linkler izlenir).\n"
            f"Bölüm (isteğe bağlı): {html.escape(section_ids)}"
        )
    section_hint = args[1].lower() if len(args) > 1 else None
    if section_hint and ctx.app.section(section_hint) is None:
        raise SourceError(f"'{section_hint}' diye bir bölüm yok. Bölümler: {section_ids}")

    refresh_sources(ctx)
    feed = await discover_feed(ctx.http, args[0])
    source = add_source(ctx.conn, ctx.app.sources, feed, section_hint, actor, ctx.clock.now())
    refresh_sources(ctx)

    section = ctx.app.section(section_hint)
    lines = [
        f"✅ Eklendi: <b>{html.escape(source.name)}</b> (<code>{html.escape(source.id)}</code>)",
        f"Tür: {html.escape(KIND_NAMES.get(source.kind, source.kind))}",
        f"Adres: {html.escape(source.url)}",
        f"Bölüm ipucu: {html.escape(section.name) if section else 'yok (model karar verir)'}",
        "",
        "Son başlıklar:",
        *[f"• {html.escape(title[:120])}" for title in feed.recent_titles],
        "",
        "İlk çekimde eski haberler görüldü sayılır; bundan sonra çıkan haberler değerlendirilir. "
        "Bu kaynak tek başına Manşet duyurusu üretmez ve puanı en fazla 7 olur.",
        f"Kart ve düğmeler: /kaynak {html.escape(source.id)}",
    ]
    return "\n".join(lines)


KIND_NAMES = {
    "feed": "RSS / Atom feed'i",
    "telegram_channel": "Telegram kanalı",
    "page": "Haber sayfası (yeni linkler izlenir)",
}


def _toggle(ctx: Context, source_id: str, actor: int | None, *, enabled: bool) -> str:
    source = ctx.app.source(source_id)
    set_enabled(ctx.conn, source_id, enabled, actor, ctx.clock.now())
    refresh_sources(ctx)
    state = "açıldı; bir sonraki döngüde çekilecek" if enabled else "durduruldu; artık çekilmeyecek"
    return f"{'✅' if enabled else '⏸'} <b>{html.escape(source.name)}</b> {state}."


def _remove(ctx: Context, source_id: str) -> str:
    source = ctx.app.source(source_id)
    remove_source(ctx.conn, source_id)
    refresh_sources(ctx)
    return f"🗑 <b>{html.escape(source.name)}</b> silindi. Daha önce paylaşılan haberleri yerinde kalır."


def _status(ctx: Context) -> str:
    conn, now = ctx.conn, ctx.clock.now()
    day_start = to_iso(local_day_start(now, ctx.tz))
    used = conn.execute(
        "SELECT COALESCE(SUM(requests), 0) FROM llm_usage WHERE pacific_date = ?", (pacific_date(now),)
    ).fetchone()[0]
    posted = conn.execute("SELECT COUNT(*) FROM stories WHERE posted_at >= ?", (day_start,)).fetchone()[0]
    waiting = conn.execute("SELECT COUNT(*) FROM stories WHERE status = 'post_pending'").fetchone()[0]
    queued = conn.execute("SELECT COUNT(*) FROM outbox WHERE state = 'pending'").fetchone()[0]
    shares = conn.execute("SELECT COUNT(*) FROM shared_links WHERE created_at >= ?", (day_start,)).fetchone()[0]
    failing = conn.execute(
        "SELECT COUNT(*) FROM source_state WHERE consecutive_failures >= ?", (FAILING_AFTER,)
    ).fetchone()[0]
    enabled = sum(source.enabled for source in ctx.app.sources)
    instant = ctx.llm is not None and ctx.llm.has_headroom(ctx.app.scoring.flow_burst)
    lines = [
        "<b>Durum</b>",
        f"Yayın: {'⏸ duraklatıldı' if is_paused(ctx) else '▶️ açık'} · Akış: {'anlık' if instant else 'biriktirerek'}",
        f"Son döngü: {html.escape(kv_get(conn, 'last_tick_at') or '-')}",
        f"Kaynaklar: {enabled} açık, {failing} tanesi çekilemiyor",
        f"Bugün paylaşılan haber: {posted} (yazılmayı bekleyen {waiting})",
        f"Bugün üyelerin paylaştığı link: {shares}",
        f"Konu takibi: {_follow_summary(ctx)}",
        f"Gönderim kuyruğu: {queued} mesaj",
        f"LLM bugün: {used} / {ctx.settings.llm_daily_budget} istek",
    ]
    blocked = kv_get(conn, "llm_blocked_until")
    if blocked and blocked > to_iso(now):
        lines.append(f"LLM ara verdi: {html.escape(blocked)} saatine kadar")
    paused = kv_get(conn, "telegram_paused_until")
    if paused and paused > to_iso(now):
        lines.append(f"Gönderim duraklatıldı: {html.escape(paused)} saatine kadar")
    return "\n".join(lines)


def _follow_summary(ctx: Context) -> str:
    """Takiplerin özeti: kişi sayısı ve en çok takip edilen konular (kimin takip ettiği gösterilmez)."""
    total = ctx.conn.execute("SELECT COUNT(*), COUNT(DISTINCT user_id) FROM follows").fetchone()
    if not total[0]:
        return "henüz yok"
    top = ", ".join(f"{html.escape(row['term'])} ({row['followers']})" for row in follows.popular(ctx.conn, 5))
    return f"{total[1]} üye, {total[0]} takip · en çok: {top}"


# --- ayarlar (düğmeli) ---------------------------------------------------------


def _settings_home(ctx: Context) -> Reply:
    changed = len(overrides.overridden(ctx.conn))
    text = "\n".join([
        "<b>Ayarlar</b>",
        "Bir gruba dokunun. Değişiklikler hemen geçerli olur ve sunucu yeniden başlasa da kalır.",
        f"Telegram'dan değiştirilmiş ayar: {changed}" if changed else "Şu an tüm ayarlar dosyadaki değerlerinde.",
    ])
    buttons = [[action_button(label, f"g:{group}")] for group, label in overrides.GROUPS.items()]
    return Reply(text, buttons)


def _settings_group(ctx: Context, group: str) -> Reply:
    changed = overrides.overridden(ctx.conn)
    items = [item for item in overrides.knobs(ctx.app) if item.group == group]
    lines = [f"<b>Ayarlar · {html.escape(overrides.GROUPS[group])}</b>", ""]
    buttons: Buttons = []
    for item in items:
        value = overrides.show(item, overrides.value_of(ctx.app, item.key))
        mark = " ✏️" if item.key in changed else ""
        lines.append(f"• {html.escape(item.label)}: <b>{html.escape(value)}</b>{mark}")
        buttons.append([action_button(f"{item.label}: {value}", f"k:{item.key}")])
    lines += ["", "Değiştirmek için ayara dokunun. ✏️ = Telegram'dan değiştirildi."]
    buttons.append([action_button("← Ayarlar", "m:settings")])
    return Reply("\n".join(lines), buttons)


def _setting_card(ctx: Context, item: overrides.Knob) -> Reply:
    value = overrides.value_of(ctx.app, item.key)
    changed = item.key in overrides.overridden(ctx.conn)
    lines = [f"<b>{html.escape(item.label)}</b>", f"Şu an: <b>{html.escape(overrides.show(item, value))}</b>" + (" ✏️" if changed else "")]
    if item.help:
        lines.append(html.escape(item.help))
    if item.kind == "int":
        lines.append(f"Aralık: {item.lo}–{item.hi}")
    if item.kind == "bool":
        row = [action_button("Kapat" if value else "Aç", f"a:{item.key}:t", "danger" if value else "success")]
    else:
        row = [action_button("−", f"a:{item.key}:m"), action_button("+", f"a:{item.key}:p")]
    buttons = [row]
    if changed:
        buttons.append([action_button("Dosyadaki değere dön", f"r:{item.key}")])
    buttons.append([action_button("← Geri", f"g:{item.group}")])
    return Reply("\n".join(lines), buttons)


# --- düğmeler -----------------------------------------------------------------


async def handle_callback(ctx: Context, callback: IncomingCallback, role: str) -> CallbackResult:
    """Paneldeki bir düğmeye basıldı. Çağıran taraf rolün en az yönetici olduğunu denetler."""
    kind, _, rest = callback.data.partition(":")
    outcome = "ok"
    try:
        if kind in ("g", "k", "a", "r", "an") or (kind == "m" and rest in ("settings", "pause", "resume")) or kind in ("x", "y"):
            if role != FOUNDER:
                outcome = "denied"
                return CallbackResult(notice="Bu işlem yalnızca kurucuya açık.")
        if kind == "m":
            return _menu(ctx, rest, role)
        if kind == "g" and rest in overrides.GROUPS:
            return CallbackResult(edit=_settings_group(ctx, rest))
        if kind in ("k", "a", "r"):
            return _setting_action(ctx, kind, rest, callback.user_id)
        if kind in ("t", "x", "y", "c"):
            return _source_action(ctx, kind, rest, callback.user_id, role)
        if kind == "an":
            return _announce_action(ctx, callback, publish=rest == "1")
        outcome = "unknown"
        return CallbackResult(notice="Bu düğme artık geçerli değil.")
    except SourceError as exc:
        outcome = "rejected"
        return CallbackResult(notice=str(exc)[:180])
    finally:
        log.info(
            "admin button handled", _event="admin.button", actor_id=callback.user_id, role=role, action=kind,
            target=rest[:60], outcome=outcome,
        )


def _menu(ctx: Context, name: str, role: str) -> CallbackResult:
    if name == "home":
        return CallbackResult(edit=_panel(ctx, role))
    if name == "sources":
        return CallbackResult(replies=_list_sources(ctx))
    if name == "status":
        return CallbackResult(replies=[Reply(_status(ctx))])
    if name == "report":
        return CallbackResult(replies=[Reply(weekly_report(ctx.conn, ctx.app, ctx.clock.now(), ctx.settings.llm_daily_budget))])
    if name == "settings":
        return CallbackResult(edit=_settings_home(ctx))
    if name in ("pause", "resume"):
        notice = _set_paused(ctx, name == "pause")
        return CallbackResult(notice=notice.split(".")[0][2:].strip() + ".", edit=_panel(ctx, role))
    return CallbackResult(notice="Bu düğme artık geçerli değil.")


def _setting_action(ctx: Context, kind: str, rest: str, actor: int) -> CallbackResult:
    key, direction = rest.rsplit(":", 1) if kind == "a" and ":" in rest else (rest, "")
    item = overrides.knob(ctx.app, key)
    if item is None:
        return CallbackResult(notice="Bu ayar artık yok.")
    notice = ""
    if kind == "a":
        old = overrides.value_of(ctx.app, key)
        new = overrides.stepped(item, old, {"m": -1, "p": 1}.get(direction, 0))
        if new == old:
            return CallbackResult(notice="Sınıra ulaşıldı.")
        overrides.set_value(ctx.conn, key, new, actor, ctx.clock.now())
        overrides.apply(ctx)
        notice = f"{item.label}: {overrides.show(item, new)}"
        log.info("setting changed", _event="settings.changed", actor_id=actor, key=key, old=str(old), new=str(new))
    elif kind == "r":
        overrides.reset(ctx.conn, key)
        overrides.apply(ctx)
        notice = "Dosyadaki değere dönüldü."
        log.info("setting reset", _event="settings.reset", actor_id=actor, key=key)
    return CallbackResult(notice=notice, edit=_setting_card(ctx, item))


def _source_action(ctx: Context, kind: str, rest: str, actor: int, role: str) -> CallbackResult:
    source_id, flag = rest.rsplit(":", 1) if kind == "t" and ":" in rest else (rest, "")
    refresh_sources(ctx)
    source = ctx.app.source(source_id)
    if source is None:
        return CallbackResult(notice="Bu kaynak artık yok.")
    if kind == "t":
        _toggle(ctx, source_id, actor, enabled=flag == "1")
        return CallbackResult(notice="Açıldı." if flag == "1" else "Kapatıldı.", edit=_source_card(ctx, ctx.app.source(source_id), role))
    if kind == "x":
        text = f"<b>{html.escape(source.name)}</b> silinsin mi? Daha önce paylaşılan haberleri yerinde kalır."
        return CallbackResult(edit=Reply(text, [[action_button("Evet, sil", f"y:{source_id}", "danger"), action_button("Vazgeç", f"c:{source_id}")]]))
    if kind == "y":
        return CallbackResult(notice="Silindi.", edit=Reply(_remove(ctx, source_id)))
    return CallbackResult(edit=_source_card(ctx, source, role))
