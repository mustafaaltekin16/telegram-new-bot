"""Kişisel asistan: grup okuma ve sohbet yeridir, bot herkesin özel sohbetteki asistanıdır.

Asistana gönderilen link Linkler'e kendiliğinden konur ve geri alınabilir; düz kelime arama yapar;
alt klavye ve gruptaki düğmeler (takip et, sen de link ekle) asistanı doğrudan istenen işe açar.
Grupta servis bildirimleri silinir, yazılan komuta kısa ömürlü bir yönlendirme verilir.
"""

import pytest
from aiogram.types import Update

from newsbot import follows, pipeline, shares
from newsbot.collect import FetchResult, RawItem
from newsbot.db import kv_set
from newsbot.telegram.format import SAFE_LIMIT, StoryView, render_post, utf16_len
from newsbot.telegram.inbox import IncomingCallback, IncomingMessage, _parse
from newsbot.telegram.topics import save_topic

CHAT = "-1001234567890"
OWNER_ID, EDITOR_ID, MEMBER_ID, OTHER_ID, STRANGER_ID = 100, 200, 300, 301, 999
THREADS = {"front": 10, "ai_models": 11, "ai_dev": 12, "software": 13, "security": 14, "industry": 15, "chat": 16, "shared": 17}
LINK = "https://blog.example/yeni-arac"
ARTICLE = "Uzun bir makale metni; bot bunu okuyup özetleyecek. " * 5
K8S = "Kubernetes 2.0 released"
ORION = "Introducing Orion 5 flagship model"
LONG_BODY = "Orion 5 is a new flagship model with a larger context window. " * 60
KEYBOARD = ["📅 Bugün", "🔎 Ara", "🔔 Takiplerim", "❓ Yardım"]


def private(update_id, text, user=MEMBER_ID, name="Ayşe", urls=()):
    return IncomingMessage(
        update_id=update_id, chat_id=str(user), chat_type="private", message_id=update_id, thread_id=None,
        user_id=user, user_name=name, is_bot=False, text=text, urls=tuple(urls),
    )


def group(update_id, text="", thread="chat", user=MEMBER_ID, service=None, urls=()):
    return IncomingMessage(
        update_id=update_id, chat_id=CHAT, chat_type="supergroup", message_id=500 + update_id,
        thread_id=THREADS[thread] if thread else None, user_id=user, user_name="Ayşe", is_bot=False, text=text,
        urls=tuple(urls), service=service,
    )


def press(update_id, data, user=MEMBER_ID):
    return IncomingCallback(
        update_id=update_id, callback_id=f"cb{update_id}", chat_id=str(user), chat_type="private", message_id=77,
        user_id=user, user_name="Ayşe", data=data,
    )


def dms(sender, user):
    return [message for message in sender.sent if message["chat_id"] == str(user)]


def in_topic(sender, key):
    return [message for message in sender.sent if message["chat_id"] == CHAT and message["thread_id"] == THREADS[key]]


def texts(buttons):
    return [button["text"] for row in buttons or [] for button in row]


async def say(bot, receiver, sender, event):
    before = len(dms(sender, event.user_id))
    receiver.batches.append(([event], event.update_id + 1))
    await pipeline.tick(bot)
    return dms(sender, event.user_id)[before:]


@pytest.fixture
def bot(ctx, receiver, conn, clock, monkeypatch):
    """Dinleyen bot, asistan düzeninin ayarları açık; grupta bir sahip, bir yönetici ve iki üye var."""
    ctx.receiver = receiver
    cfg = ctx.app.scoring
    cfg.flow_burst, cfg.post_buttons = 20, True
    cfg.share_autopublish = cfg.longread_in_post = cfg.follow_buttons = cfg.clean_service_messages = True
    receiver.admins = {OWNER_ID: "creator", EDITOR_ID: "administrator"}
    receiver.members = {MEMBER_ID, OTHER_ID}
    kv_set(conn, "bot_username", "gazete_bot")
    for key, thread_id in THREADS.items():
        save_topic(conn, CHAT, key, thread_id, key, clock.now())
    ctx.feed = {}

    async def fetch(source, state, http, now):
        return FetchResult(items=list(ctx.feed.get(source.id, [])))

    async def read(_http, _url):
        return ARTICLE, "article"

    async def no_article(_http, _url):
        return None

    monkeypatch.setattr(pipeline, "fetch_source", fetch)
    monkeypatch.setattr(shares, "read_shared", read)
    monkeypatch.setattr("newsbot.llm.writer.fetch_article_text", no_article)
    monkeypatch.setattr("newsbot.llm.longread.fetch_article_text", no_article)
    return ctx


async def publish(bot, clock, backend, title, script, *, source="blog", body=None):
    backend.triage_script[title] = script
    slug = title.lower().replace(" ", "-")
    bot.feed.setdefault(source, []).append(RawItem(
        external_id=slug, url=f"https://{source}.example/{slug}", title=title, snippet="s", body_text=body,
        published_at=clock.now(),
    ))
    clock.advance(minutes=31)
    await pipeline.tick(bot)


# --- asistana gönderilen link ---------------------------------------------------


async def test_link_goes_to_linkler_and_the_member_can_undo_it(bot, receiver, sender, conn):
    (summary,) = await say(bot, receiver, sender, private(1, f"buna bak {LINK}", urls=[LINK]))

    assert "<b>Paylaşılan haberin başlığı</b>" in summary["text"] and "Linkler'e eklendi" in summary["text"]
    assert summary["buttons"] == [
        [{"text": "📍 Linkler'de gör", "url": f"https://t.me/c/1234567890/{THREADS['shared']}"}],
        [{"text": "↩️ Geri al", "data": "ud:1"}],
    ]
    (card,) = in_topic(sender, "shared")
    assert card["text"].startswith("🔗 <b>Ayşe</b> paylaştı") and card["silent"] is True
    assert card["buttons"] == [[
        {"text": "🔗 Linki aç", "url": LINK}, {"text": "➕ Sen de link ekle", "url": "https://t.me/gazete_bot?start=link"},
    ]]

    # Başkası geri alamaz; sahibi alınca kart gruptan silinir, özet üyede kalır.
    await say(bot, receiver, sender, press(2, "ud:1", user=OTHER_ID))
    assert receiver.answers[-1][1] == "Bu kart zaten kaldırılmış." and receiver.deleted == []
    await say(bot, receiver, sender, press(3, "ud:1"))
    card_id = conn.execute("SELECT tg_message_id FROM outbox WHERE dedup_key = 'pub:1'").fetchone()[0]
    assert receiver.deleted == [(CHAT, [card_id])] and receiver.answers[-1][1] == "Linkler'den kaldırıldı."
    assert "Linkler'den kaldırıldı" in receiver.edits[-1]["text"] and texts(receiver.edits[-1]["buttons"]) == ["🔗 Linki aç"]
    await say(bot, receiver, sender, press(4, "ud:1"))
    assert receiver.answers[-1][1] == "Bu kart zaten kaldırılmış." and len(receiver.deleted) == 1


async def test_undo_cancels_a_card_that_is_still_queued(bot, receiver, sender, conn):
    await say(bot, receiver, sender, private(1, LINK, urls=[LINK]))
    conn.execute("UPDATE outbox SET state = 'pending', tg_message_id = NULL WHERE dedup_key = 'pub:1'")

    await say(bot, receiver, sender, press(2, "ud:1"))

    assert conn.execute("SELECT state FROM outbox WHERE dedup_key = 'pub:1'").fetchone()[0] == "cancelled"
    assert receiver.deleted == [] and conn.execute("SELECT origin FROM shared_links").fetchone()[0] == "undone"


async def test_undo_expires(bot, receiver, sender, clock):
    await say(bot, receiver, sender, private(1, LINK, urls=[LINK]))
    clock.advance(hours=25)

    await say(bot, receiver, sender, press(2, "ud:1"))

    assert receiver.answers[-1][1] == "Geri alma süresi (24 saat) doldu." and receiver.deleted == []


async def test_the_same_link_is_not_added_twice_within_a_month(bot, receiver, sender, backend):
    await say(bot, receiver, sender, private(1, LINK, urls=[LINK]))

    (notice,) = await say(bot, receiver, sender, private(2, LINK, user=OTHER_ID, name="Can", urls=[LINK]))

    assert "Linkler'e eklendi:" in notice["text"] and f"/{THREADS['shared']}/" in notice["text"]
    assert len(in_topic(sender, "shared")) == 1 and backend.count("ShareComment") == 1


async def test_without_autopublish_the_member_shares_by_hand(bot, receiver, sender):
    bot.app.scoring.share_autopublish = False

    (summary,) = await say(bot, receiver, sender, private(1, LINK, urls=[LINK]))

    assert summary["buttons"] == [[{"text": "📣 Grupta paylaş", "data": "pub:1"}]] and in_topic(sender, "shared") == []


# --- yazılanı anlama: düz metin, alt klavye, başlangıç linkleri ------------------


async def test_plain_text_searches_and_offers_to_follow(bot, receiver, sender, backend, clock, conn):
    await publish(bot, clock, backend, K8S, {"event_type": "tool_or_repo", "section": "software", "importance": 7})

    (found,) = await say(bot, receiver, sender, private(1, "kubernetes"))
    assert "için bulunanlar" in found["text"] and f"TR {K8S}" in found["text"]
    assert found["buttons"] == [[{"text": "🔔 Takip et: kubernetes", "data": "fa:kubernetes"}]]

    await say(bot, receiver, sender, press(2, "fa:kubernetes"))
    assert receiver.answers[-1][1].startswith("🔔 kubernetes takibe alındı")
    assert [row["term"] for row in follows.list_for(conn, MEMBER_ID)] == ["kubernetes"]

    (missing,) = await say(bot, receiver, sender, private(3, "zigbee"))
    assert "bulamadım" in missing["text"] and "yazmamı ister misiniz" in missing["text"]
    assert texts(missing["buttons"]) == ["🔔 Takip et: zigbee"]

    (chat,) = await say(bot, receiver, sender, private(4, "teşekkürler"))
    assert chat["text"].startswith("Rica ederim")


async def test_keyboard_buttons_reach_every_feature(bot, receiver, sender):
    (welcome,) = await say(bot, receiver, sender, private(1, "/start"))
    assert welcome["text"].startswith("Merhaba Ayşe") and texts(welcome["buttons"]) == KEYBOARD
    assert all(button.get("reply") for row in welcome["buttons"] for button in row)

    (today,) = await say(bot, receiver, sender, private(2, "📅 Bugün"))
    assert "Bugün henüz haber paylaşılmadı" in today["text"]
    (ask,) = await say(bot, receiver, sender, private(3, "🔎 Ara"))
    assert "Ne arayalım" in ask["text"] and texts(ask["buttons"]) == ["🔎 Yazdıkça ara"]
    (mine,) = await say(bot, receiver, sender, private(4, "🔔 Takiplerim"))
    assert "Henüz bir konu takip etmiyorsunuz" in mine["text"]
    (helped,) = await say(bot, receiver, sender, private(5, "❓ Yardım"))
    assert helped["text"].startswith("Merhaba") and texts(helped["buttons"]) == KEYBOARD
    (panel,) = await say(bot, receiver, sender, private(6, "⚙️ Panel"))
    assert "tanımıyorum" in panel["text"]  # yönetim yalnızca kurucu ve yöneticilerde


async def test_managers_get_a_panel_key(bot, receiver, sender):
    welcome, hint = await say(bot, receiver, sender, private(1, "/start", user=OWNER_ID, name="Deniz"))
    assert texts(welcome["buttons"]) == [*KEYBOARD, "⚙️ Panel"] and "Panel" in hint["text"]

    panel = await say(bot, receiver, sender, private(2, "⚙️ Panel", user=OWNER_ID))
    assert panel and "tanımıyorum" not in panel[0]["text"]


async def test_follow_button_in_the_group_opens_the_assistant_and_follows(bot, receiver, sender, conn):
    confirm, welcome = await say(bot, receiver, sender, private(1, "/start t_kubernetes"))

    assert "<b>kubernetes</b> takibe alındı" in confirm["text"] and welcome["text"].startswith("Merhaba")
    assert texts(welcome["buttons"]) == KEYBOARD  # bota ilk gelişte karşılama ve klavye de gelir
    assert [row["term"] for row in follows.list_for(conn, MEMBER_ID)] == ["kubernetes"]

    (link,) = await say(bot, receiver, sender, private(2, "/start link"))
    assert "Linki buraya gönderin" in link["text"] and texts(link["buttons"]) == KEYBOARD


async def test_strangers_get_no_answer(bot, receiver, sender):
    assert await say(bot, receiver, sender, private(1, "kubernetes", user=STRANGER_ID)) == []
    assert await say(bot, receiver, sender, private(2, LINK, user=STRANGER_ID, urls=[LINK])) == []


# --- gönderi: takip düğmesi ve gönderinin içindeki uzun okuma -------------------


async def test_post_carries_a_follow_button_and_the_longread_inside(bot, sender, backend, clock):
    bot.app.scoring.longread_native = True
    script = {"event_type": "major_release", "section": "ai_models", "importance": 10, "tags": ["kubernetes"]}

    await publish(bot, clock, backend, ORION, script, source="official", body=LONG_BODY)

    (post,) = in_topic(sender, "ai_models")
    assert "⚡ <b>Uzun okuma</b>" in post["text"] and post["text"].count("<blockquote expandable>") == 2
    assert utf16_len(post["text"]) <= SAFE_LIMIT
    assert post["buttons"][1] == [{"text": "🔔 #kubernetes takip et", "url": "https://t.me/gazete_bot?start=t_kubernetes"}]
    assert "⚡ Uzun okuma" not in texts(post["buttons"])


def test_overlong_post_drops_longread_sections_then_the_box_then_details():
    def story(details, sections):
        return StoryView(
            title="Başlık", url="https://lab.example/a", section="ai_models", score=9, summary="Özet.",
            details=[f"Madde {n} " + "d" * details for n in range(6)], why="Önemli.",
            longread={"lead": "Giriş.", "sections": [
                {"heading": f"Bölüm {n}", "lines": ["x" * sections], "list": False} for n in range(6)
            ]},
        )

    some = render_post(story(200, 700))
    assert utf16_len(some) <= SAFE_LIMIT and "Bölüm 0" in some and "Bölüm 5" not in some and "Madde 5" in some

    none = render_post(story(700, 700))
    assert utf16_len(none) <= SAFE_LIMIT and "Uzun okuma" not in none and "Madde 0" in none and "Madde 5" not in none


# --- grup: servis bildirimleri ve yazılan komutlar ------------------------------


def test_service_messages_are_recognised_but_topic_creation_is_not():
    def parse(extra):
        return _parse(Update.model_validate({"update_id": 1, "message": {
            "message_id": 5, "date": 0, "chat": {"id": -1001234567890, "type": "supergroup"},
            "from": {"id": MEMBER_ID, "is_bot": False, "first_name": "Ayşe"}, **extra,
        }}))

    assert parse({"new_chat_members": [{"id": MEMBER_ID, "is_bot": False, "first_name": "Ayşe"}]}).service == "joined"
    assert parse({"forum_topic_edited": {"name": "Yeni"}}).service == "topic_edited"
    assert parse({"forum_topic_created": {"name": "Konu", "icon_color": 7322096}}).service is None
    assert parse({"text": "merhaba"}).service is None


async def test_service_messages_are_deleted_from_the_group(bot, receiver, sender):
    receiver.batches = [([group(1, service="joined", thread=None), group(2, "selam")], 3)]
    await pipeline.tick(bot)
    assert receiver.deleted == [(CHAT, [501])] and sender.sent == []

    bot.app.scoring.clean_service_messages = False
    receiver.batches = [([group(3, service="pinned")], 4)]
    await pipeline.tick(bot)
    assert receiver.deleted == [(CHAT, [501])]


async def test_a_command_typed_in_the_group_points_to_the_assistant_and_disappears(bot, receiver, sender, clock, conn):
    receiver.batches = [([
        group(1, "/ara kubernetes"), group(2, "/ara@baska_bot x"), group(3, "selam"),
        group(4, f"şuna bakın {LINK}", urls=[LINK]),
    ], 5)]
    await pipeline.tick(bot)

    (hint,) = [message for message in sender.sent if message["chat_id"] == CHAT]
    assert hint["reply_to"] == 501 and hint["thread_id"] == THREADS["chat"] and "kişisel asistanda" in hint["text"]
    assert hint["buttons"] == [[{"text": "🤖 Asistanı aç", "url": "https://t.me/gazete_bot?start=merhaba"}]]
    hint_id = conn.execute("SELECT tg_message_id FROM outbox WHERE dedup_key = 'hint:501'").fetchone()[0]
    assert sorted(row[0] for row in conn.execute("SELECT message_id FROM cleanup")) == sorted([501, hint_id])

    clock.advance(minutes=59)
    await pipeline.tick(bot)
    assert receiver.deleted == []
    clock.advance(minutes=2)
    summary = await pipeline.tick(bot)
    assert receiver.deleted == [(CHAT, [501, hint_id])] and summary["messages_cleaned"] == 2
    assert conn.execute("SELECT COUNT(*) FROM cleanup").fetchone()[0] == 0


# --- özet ve takip bildirimi -----------------------------------------------------


async def test_daily_digest_ends_with_the_assistant_button(bot, sender, backend, clock):
    await pipeline.tick(bot)  # bugünün (boş) özeti kapanır
    await publish(bot, clock, backend, K8S, {"event_type": "tool_or_repo", "section": "software", "importance": 7})
    clock.advance(hours=24)
    await pipeline.tick(bot)

    digest = in_topic(sender, "front")[-1]
    assert digest["buttons"] == [[{"text": "🤖 Kişisel asistan: ara, takip et, link özetle", "url": "https://t.me/gazete_bot?start=merhaba"}]]


async def test_follow_notice_can_stop_the_follow(bot, receiver, sender, backend, clock, conn):
    await say(bot, receiver, sender, private(1, "/takip kubernetes"))
    await publish(bot, clock, backend, K8S, {"event_type": "tool_or_repo", "section": "software", "importance": 7})
    await pipeline.tick(bot)
    (notice,) = [message for message in dms(sender, MEMBER_ID) if "Takip ettiğiniz konu" in message["text"]]
    assert notice["buttons"][1] == [{"text": "🔕 Takibi bırak: kubernetes", "data": "fn:1"}]

    await say(bot, receiver, sender, press(2, "fn:1"))

    assert receiver.answers[-1][1] == "kubernetes takipten çıkarıldı." and follows.list_for(conn, MEMBER_ID) == []
    assert receiver.edits == []  # bildirim olduğu gibi kalır
