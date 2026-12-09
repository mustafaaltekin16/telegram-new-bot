"""Kim neyi yapabilir: roller Telegram'daki grup üyeliğinden çıkar.

- **Kurucu**: grubun sahibi ve `.env` içindeki `ADMIN_USER_IDS`. Her şeyi yapar.
- **Yönetici**: grubun yöneticileri. Kaynakları yönetir, durumu ve raporu görür.
- **Üye**: grubun üyeleri. Bota özelden link gönderip özet alır, arşivde arar.
- Diğer herkes: bot yanıt vermez.

Yetki vermek ya da almak için ayrı bir ekran yoktur: kişi Telegram'da gruba yönetici yapılır ya da
yöneticilikten çıkarılır; bot bunu birkaç dakika içinde görür.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING

from .clock import from_iso, to_iso
from .db import kv_get, kv_set
from .observability import get_logger
from .telegram.inbox import MEMBER_STATUSES, ActionError

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

FOUNDER, ADMIN, MEMBER, NONE = "founder", "admin", "member", "none"
ROLE_NAMES = {FOUNDER: "Kurucu", ADMIN: "Yönetici", MEMBER: "Üye", NONE: "Yetkisiz"}
ADMINS_KEY = "roles_admins"
ADMINS_TTL = timedelta(minutes=10)
MEMBER_TTL = timedelta(hours=6)


async def group_admins(ctx: Context, *, refresh: bool = False) -> dict[int, str]:
    """Grubun (bot olmayan) yöneticileri: {kullanıcı: 'creator' | 'administrator'}. Kısa süre önbellekte
    tutulur; Telegram'a ulaşılamazsa son bilinen liste kullanılır."""
    now = ctx.clock.now()
    cached = json.loads(kv_get(ctx.conn, ADMINS_KEY) or "null")
    known = {int(user): status for user, status in (cached or {}).get("admins", {}).items()}
    if cached and not refresh and now - from_iso(cached["at"]) < ADMINS_TTL:
        return known
    if ctx.receiver is None or not ctx.settings.telegram_chat_id:
        return known
    try:
        admins = await ctx.receiver.chat_admins(ctx.chat_id)
    except ActionError as exc:
        log.warning("group admins unavailable", _event="roles.lookup_failed", error=str(exc)[:100])
        return known
    kv_set(ctx.conn, ADMINS_KEY, json.dumps({"at": to_iso(now), "admins": {str(user): status for user, status in admins.items()}}))
    return admins


async def role_of(ctx: Context, user_id: int | None) -> str:
    if user_id is None:
        return NONE
    if user_id in ctx.settings.admin_ids:
        return FOUNDER
    status = (await group_admins(ctx)).get(user_id)
    if status == "creator":
        return FOUNDER
    if status == "administrator":
        return ADMIN
    return MEMBER if await _is_member(ctx, user_id) else NONE


def remember_member(ctx: Context, user_id: int) -> None:
    """Kullanıcının gruba katıldığı görüldü: üyelik sorgusu beklenmeden üye sayılır."""
    kv_set(ctx.conn, f"member:{user_id}", f"1|{to_iso(ctx.clock.now())}")


def forget_member(ctx: Context, user_id: int) -> None:
    """Kullanıcı gruptan ayrıldı: bot ona artık yanıt vermez."""
    kv_set(ctx.conn, f"member:{user_id}", f"0|{to_iso(ctx.clock.now())}")


async def _is_member(ctx: Context, user_id: int) -> bool:
    now = ctx.clock.now()
    key = f"member:{user_id}"
    cached = kv_get(ctx.conn, key)
    if cached:
        flag, at = cached.split("|", 1)
        if now - from_iso(at) < MEMBER_TTL:
            return flag == "1"
    if ctx.receiver is None or not ctx.settings.telegram_chat_id:
        return False
    try:
        status = await ctx.receiver.member_status(ctx.chat_id, user_id)
    except ActionError:
        return False  # grupta hiç bulunmamış kullanıcı için Telegram hata döner; önbelleğe alınmaz
    member = status in MEMBER_STATUSES
    kv_set(ctx.conn, key, f"{int(member)}|{to_iso(now)}")
    return member
