"""Kişisel asistan: üyenin bota özelden yazdıkları.

Grup okuma ve sohbet yeridir; bot ise herkesin kendi asistanıdır ve orada yazılanları yalnızca o kişi
görür. Asistan komut ezberletmez: ekranın altındaki kalıcı klavye (Bugün, Ara, Takiplerim, Yardım;
yöneticilerde Panel) her şeye tek dokunuşla ulaştırır, ne yazılırsa anlamaya çalışır:

- link → okunur, özetlenir; kart Linkler konusuna konur (üye geri alabilir),
- düz kelime → arşivde arama (sonucun altında "takip et" düğmesi),
- komut (/ara, /takip, /bugun …) → eskisi gibi çalışır.

Gruptaki düğmeler asistanı bir başlangıç parametresiyle açar: `t_<etiket>` takibe alır, `link` link
bekler, `lr_<hikâye>` eski gönderilerin uzun okumasını açar, `merhaba` karşılar.
"""

from __future__ import annotations

import html
from dataclasses import replace
from typing import TYPE_CHECKING

from . import members
from .admin_commands import Reply, handle_command
from .intro import private_welcome
from .normalize import fold_tr, is_http_url
from .observability import get_logger
from .publish import FOLLOW_START, LINK_START, LONGREAD_START
from .roles import ADMIN, FOUNDER
from .telegram.inbox import IncomingMessage
from .telegram.keyboard import Buttons, reply_button

if TYPE_CHECKING:
    from .pipeline import Context

log = get_logger(__name__)

KEY_TODAY = "📅 Bugün"
KEY_SEARCH = "🔎 Ara"
KEY_FOLLOWS = "🔔 Takiplerim"
KEY_HELP = "❓ Yardım"
KEY_PANEL = "⚙️ Panel"
# Alt klavye düğmeleri, dokununca metinleri mesaj olarak gelir; her biri bir komuta karşılık gelir.
KEY_COMMANDS = {KEY_TODAY: "bugun", KEY_SEARCH: "ara", KEY_FOLLOWS: "takipler", KEY_HELP: "_yardim", KEY_PANEL: "panel"}
GREETINGS = {"merhaba", "selam", "slm", "mrb", "sa", "selamlar", "hi", "hello", "hey", "naber", "baslat", "basla"}
THANKS = {"tesekkurler", "tesekkur ederim", "tesekkur", "sagol", "sag ol", "sagolun", "eyvallah", "tsk", "thanks", "tamam", "ok"}
MAX_SEARCH_WORDS = 6  # daha uzun düz metin arama sayılmaz


def keyboard(manager: bool) -> Buttons:
    """Özel sohbetin altında hep duran klavye."""
    rows = [[reply_button(KEY_TODAY), reply_button(KEY_SEARCH)], [reply_button(KEY_FOLLOWS), reply_button(KEY_HELP)]]
    if manager:
        rows.append([reply_button(KEY_PANEL)])
    return rows


def _with_keyboard(reply: Reply, manager: bool) -> Reply:
    """Mesaj altı düğmesi olmayan yanıta alt klavye eklenir (bir mesaj ikisini birden taşıyamaz)."""
    if reply.buttons or reply.rich_html:
        return reply
    return Reply(reply.text, keyboard(manager))


def welcome(ctx: Context, message: IncomingMessage, manager: bool) -> list[Reply]:
    replies = [_with_keyboard(Reply(private_welcome(ctx, message.user_name)), manager)]
    if manager:
        replies.append(Reply("Yönetim için ⚙️ <b>Panel</b> düğmesi; tüm yönetim komutları için /yardim."))
    return replies


def _first_contact(ctx: Context, chat_id: str) -> bool:
    return ctx.conn.execute("SELECT 1 FROM outbox WHERE chat_id = ? LIMIT 1", (chat_id,)).fetchone() is None


async def handle(ctx: Context, message: IncomingMessage, role: str) -> tuple[str, list[Reply]]:
    """Grubun bir üyesinin özelden yazdığı mesajı yanıtlar: (tür, yanıtlar). Tür loglanır:
    link | search | command | key | start | chat."""
    manager = role in (FOUNDER, ADMIN)
    text = message.text.strip()
    if text in KEY_COMMANDS:
        return "key", await _command(ctx, message, role, KEY_COMMANDS[text], "")
    if text.startswith("/"):
        command = text.split()[0].lstrip("/").split("@", 1)[0].lower()
        kind = "start" if command == "start" else "command"
        return kind, await _command(ctx, message, role, command, text.partition(" ")[2].strip())
    if message.urls:
        if not any(is_http_url(url) for url in message.urls):
            return "link", [Reply("Bu linki açamadım; tam adresini (https://…) gönderin.")]
        members.record_private_share(ctx, message)  # yanıt, link okunup özetlenince gider
        return "link", []
    return _free_text(ctx, text, manager)


def _free_text(ctx: Context, text: str, manager: bool) -> tuple[str, list[Reply]]:
    folded = fold_tr(text).strip(" !.?,")
    if folded in GREETINGS:
        return "chat", [_with_keyboard(Reply(
            "Merhaba 👋 Bir link gönderin özetleyeyim, bir kelime yazın arayayım ya da alttaki düğmelerden birine dokunun."
        ), manager)]
    if folded in THANKS:
        return "chat", [Reply("Rica ederim 🙂 Başka bir şey ararsanız yazmanız yeterli.")]
    if len(text.split()) > MAX_SEARCH_WORDS:
        return "chat", [_with_keyboard(Reply(
            "Aramak için bir iki kelime yazın (ör. <i>kubernetes</i>); özetlememi istediğiniz bir yazı varsa linkini "
            "gönderin."
        ), manager)]
    return "search", [members.search(ctx, text)]


async def _command(ctx: Context, message: IncomingMessage, role: str, command: str, argument: str) -> list[Reply]:
    manager = role in (FOUNDER, ADMIN)
    if command == "ara":
        return [members.search(ctx, argument)]
    if command == "bugun":
        return [members.today(ctx)]
    if command == "takip":
        if not argument:
            return [members.follows_reply(ctx, message.user_id)]
        return [_with_keyboard(members.follow_term(ctx, message.user_id, argument), manager)]
    if command == "takipler":
        return [members.follows_reply(ctx, message.user_id)]
    if command == "birak":
        return [members.unfollow_command(ctx, message)]
    if command == "start":
        return _start(ctx, message, manager, argument)
    if command == "_yardim" or (command in ("yardim", "help") and not manager):
        return welcome(ctx, message, manager)
    if manager:
        return await handle_command(ctx, replace(message, text=f"/{command} {argument}".strip()), role)
    log.info("command denied", _event="admin.command_denied", actor_id=message.user_id)
    return [_with_keyboard(Reply("Bu komutu tanımıyorum. Alttaki düğmeleri kullanabilir ya da /yardim yazabilirsiniz."), manager)]


def _start(ctx: Context, message: IncomingMessage, manager: bool, argument: str) -> list[Reply]:
    """Botu açan link: gruptaki düğmenin parametresine göre doğrudan istenen işe gider. Kişi bota ilk kez
    geliyorsa ardından kısa karşılama da gönderilir."""
    first = _first_contact(ctx, message.chat_id)
    if argument.startswith(FOLLOW_START) and len(argument) > len(FOLLOW_START):
        reply = members.follow_term(ctx, message.user_id, argument[len(FOLLOW_START):])
    elif argument == LINK_START:
        reply = Reply(
            "🔗 Linki buraya gönderin: haber, blog yazısı ya da X gönderisi. Okuyup özetlerim; yorumumla birlikte "
            f"{html.escape(ctx.app.shared_topic_name)} konusuna koyarım."
        )
    elif argument.startswith(LONGREAD_START):
        # Eski gönderilerdeki "Uzun okuma" düğmesi botu bu parametreyle açar.
        story_id = argument[len(LONGREAD_START):]
        longread = members.longread_reply(ctx, int(story_id)) if story_id.isdigit() else None
        reply = longread or Reply("Bu haberin uzun okuması artık yok. Günün haberleri için 📅 Bugün'e dokunun.")
    else:
        return welcome(ctx, message, manager)
    if first:  # klavye karşılamada gelir
        return [reply, *welcome(ctx, message, manager)]
    return [_with_keyboard(reply, manager)]
