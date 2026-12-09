"""Görsel kimlik, Telegram içi uzun okuma, konu takibi, sohbet içi arama, haftalık özet ve anket,
duyuru, karşılama."""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from newsbot import brand, follows, pipeline
from newsbot.branding import apply_branding, pick_icon
from newsbot.collect import FetchResult, RawItem
from newsbot.db import kv_set
from newsbot.telegram.format import (
    SAFE_LIMIT,
    WeeklyEntry,
    WeeklyView,
    render_longread_rich,
    render_longread_text,
    render_weekly,
    utf16_len,
)
from newsbot.telegram.forum import plain_name
from newsbot.telegram.inbox import IncomingCallback, IncomingInline, IncomingMembership, IncomingMessage
from newsbot.telegram.sender import SendBadRequest
from newsbot.telegram.topics import save_topic, topics_for

CHAT = "-1001234567890"
FOUNDER_ID, OWNER_ID, EDITOR_ID, MEMBER_ID, STRANGER_ID = 42, 100, 200, 300, 999
THREADS = {"front": 10, "ai_models": 11, "ai_dev": 12, "software": 13, "security": 14, "industry": 15, "chat": 16, "shared": 17}
K8S = "Kubernetes 2.0 released"
ORION = "Introducing Orion 5 flagship model"
TOOL = {"event_type": "tool_or_repo", "section": "software", "importance": 7}
MAJOR = {"event_type": "major_release", "section": "ai_models", "importance": 10}
LONG_BODY = "Orion 5 is a new flagship model with a larger context window. " * 60


def private(update_id, text, user=MEMBER_ID, name="Ayşe"):
    return IncomingMessage(
        update_id=update_id, chat_id=str(user), chat_type="private", message_id=update_id, thread_id=None,
        user_id=user, user_name=name, is_bot=False, text=text,
    )


def press(update_id, data, user=MEMBER_ID, chat=None):
    return IncomingCallback(
        update_id=update_id, callback_id=f"cb{update_id}", chat_id=chat or str(user),
        chat_type="supergroup" if chat else "private", message_id=77, user_id=user, user_name="Ayşe", data=data,
    )


@pytest.fixture
def bot(ctx, receiver, conn, clock, monkeypatch):
    """Dinleyen bot; grupta bir sahip, bir yönetici ve bir üye var; anlık akış açık."""
    ctx.receiver = receiver
    ctx.app.scoring.flow_burst = 20
    receiver.admins = {OWNER_ID: "creator", EDITOR_ID: "administrator"}
    receiver.members = {MEMBER_ID}
    kv_set(conn, "bot_username", "gazete_bot")
    for key, thread_id in THREADS.items():
        save_topic(conn, CHAT, key, thread_id, key, clock.now())
    ctx.feed = {}

    async def fetch(source, state, http, now):
        return FetchResult(items=list(ctx.feed.get(source.id, [])))

    async def no_article(_http, _url):
        return None

    monkeypatch.setattr(pipeline, "fetch_source", fetch)
    monkeypatch.setattr("newsbot.llm.writer.fetch_article_text", no_article)
    monkeypatch.setattr("newsbot.llm.longread.fetch_article_text", no_article)
    return ctx


async def publish(bot, clock, backend, title, script=TOOL, *, source="blog", body=None):
    """Bir haberi kaynağa ekler ve bölümüne düşmesi için bir döngü çalıştırır."""
    backend.triage_script[title] = script
    slug = title.lower().replace(" ", "-")
    bot.feed.setdefault(source, []).append(RawItem(
        external_id=slug, url=f"https://{source}.example/{slug}", title=title, snippet="s", body_text=body,
        published_at=clock.now(),
    ))
    clock.advance(minutes=31)
    await pipeline.tick(bot)


def post_url(conn, title, key):
    """Haberin gruptaki gönderisinin linki (mesaj kimliği gönderim sırasına göre değişir)."""
    message_id = conn.execute(
        "SELECT o.tg_message_id FROM outbox o JOIN outbox_stories os ON os.outbox_id = o.id JOIN stories s ON s.id = os.story_id "
        "WHERE o.kind = 'post' AND s.title_en = ?", (title,),
    ).fetchone()[0]
    return f"https://t.me/c/1234567890/{THREADS[key]}/{message_id}"


def dms(sender, user):
    return [message for message in sender.sent if message["chat_id"] == str(user)]


def in_topic(sender, key):
    return [message for message in sender.sent if message["chat_id"] == CHAT and message["thread_id"] == THREADS[key]]


async def say(bot, receiver, sender, event):
    before = len(dms(sender, event.user_id))
    receiver.batches.append(([event], event.update_id + 1))
    await pipeline.tick(bot)
    return dms(sender, event.user_id)[before:]


# --- görsel kimlik ------------------------------------------------------------


def test_cover_and_logo_are_drawn_with_bundled_fonts(tmp_path):
    from PIL import Image

    assert brand.available()
    cover = brand.cover(
        tmp_path / "kapak.jpg", label="Günün Özeti", date_text="9 Aralık 2026 Çarşamba",
        headlines=["Çok uzun bir başlık " * 20, "İkinci haber", "Üçüncü haber"], stats="128 haber tarandı",
    )
    with Image.open(cover) as image:
        assert image.size == brand.COVER_SIZE and image.format == "JPEG"
    with Image.open(brand.save_logo(tmp_path / "logo.jpg", "light")) as image:
        assert image.size == (brand.LOGO_SIZE, brand.LOGO_SIZE)
    assert brand.tr_upper("günün özeti ılık") == "GÜNÜN ÖZETİ ILIK"


def test_long_headline_is_wrapped_and_cut_to_fit():
    from PIL import Image, ImageDraw

    draw = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    font = brand._font(brand.SERIF, 60)
    lines = brand.wrap(draw, "uzun bir başlık " * 30, font, 600, 3)
    assert len(lines) == 3 and lines[-1].endswith("…")
    assert all(draw.textlength(line, font=font) <= 600 for line in lines)


async def test_daily_digest_goes_out_under_a_generated_cover(bot, sender, backend, clock, conn):
    bot.app.scoring.digest_cover = True
    await publish(bot, clock, backend, K8S)

    clock.advance(hours=24)
    await pipeline.tick(bot)

    (digest,) = [message for message in in_topic(sender, "front") if "Günün Özeti" in message["text"]]
    assert Path(digest["photo"]).exists() and Path(digest["photo"]).parent == bot.settings.data_dir / "media"
    assert f"TR {K8S}</a>" in digest["text"] and digest["silent"] is False  # kısa özet görselin başlığıdır


async def test_long_digest_sends_the_cover_first_and_the_list_after_it(bot, sender, backend, clock, conn):
    bot.app.scoring.digest_cover = True
    bot.app.scoring.digest_size, bot.app.scoring.digest_max_per_section = 12, 12
    bot.app.section("software").daily_cap = 20
    await pipeline.tick(bot)  # bugünün (boş) özeti kapanır; haberler yarınki özete girer
    for index in range(12):
        await publish(bot, clock, backend, f"Framework number {index} with a fairly long and very descriptive headline that was released for everyone today")

    clock.set(datetime(2026, 12, 9, 6, 5, tzinfo=timezone.utc))  # ertesi sabah 09:05
    await pipeline.tick(bot)

    cover, listing = [message for message in in_topic(sender, "front")][-2:]
    assert cover["photo"] and cover["text"].startswith("<b>Günün Özeti") and cover["silent"] is False
    assert listing["photo"] is None and listing["silent"] is True and "Günün Özeti" not in listing["text"]
    assert listing["text"].count("• <a href=") == 12


async def test_message_falls_back_to_text_when_the_photo_cannot_be_sent(bot, sender, conn, clock):
    conn.execute(
        "INSERT INTO outbox (dedup_key, kind, chat_id, text_html, photo_path, state, created_at) "
        "VALUES ('digest:x:1', 'digest', ?, '<b>Özet</b>', '/yok/kapak.jpg', 'pending', '2026-12-08T07:00:00Z')", (CHAT,),
    )
    sender.errors = [SendBadRequest("photo file missing")]

    await pipeline.outbox_stage(bot)

    (message,) = sender.sent
    assert message["photo"] is None and message["text"] == "<b>Özet</b>" and message["html"] is True


async def test_branding_sets_photos_and_topic_icons_once(bot, receiver, conn):
    receiver.icons = {"📰": "icon-news", "🧠": "icon-brain", "🤖": "icon-bot", "💬": "icon-chat", "☁️": "icon-cloud"}

    report = await apply_branding(bot, receiver)

    assert receiver.photos == {"bot": "logo-bot.jpg", CHAT: "logo-group.jpg"}
    edits = {edit["thread_id"]: (edit["name"], edit["icon"]) for edit in receiver.topic_edits}
    # Simgesi olan konunun adı emojisiz yazılır; listede emojisi olmayan konuya dokunulmaz.
    assert edits == {10: ("Manşet", "icon-news"), 11: ("Modeller", "icon-brain"), 12: ("AI ile Geliştirme", "icon-bot"), 16: ("Sohbet", "icon-chat")}
    assert topics_for(conn, CHAT)["front"]["icon_emoji_id"] == "icon-news"
    assert "4 konunun simgesi" in report and receiver.inline_enabled == "Haber ara…"
    # Düzenlemelerin gruba bıraktığı dört "konu düzenlendi" bildirimi, iki işaret mesajının arasından silinir.
    assert receiver.deleted == [(CHAT, [901]), (CHAT, [906]), (CHAT, [902, 903, 904, 905])]

    receiver.topic_edits.clear()
    receiver.deleted.clear()
    assert "zaten güncel" in await apply_branding(bot, receiver) and receiver.topic_edits == []
    assert receiver.deleted == []  # düzenleme yoksa işaret mesajı da atılmaz


async def test_branding_leaves_edit_notices_when_another_message_arrived_in_between(bot, receiver):
    receiver.icons = {"📰": "icon-news", "💬": "icon-chat"}
    edit_topic = receiver.edit_topic

    async def edit_while_a_member_writes(*args, **kwargs):
        receiver.foreign_messages = 1
        await edit_topic(*args, **kwargs)

    receiver.edit_topic = edit_while_a_member_writes

    assert "2 konunun simgesi" in await apply_branding(bot, receiver)

    # Arada üç mesaj var ama iki düzenleme yapıldı: hangisinin bildirim olduğu bilinemez, yalnızca işaretler silinir.
    assert receiver.deleted == [(CHAT, [901]), (CHAT, [905])]


async def test_group_logo_is_sent_to_the_founder_when_the_bot_may_not_change_the_photo(bot, receiver):
    receiver.fail_chat_photo = True

    report = await apply_branding(bot, receiver)

    assert "Grup bilgilerini değiştir" in report and receiver.documents == [(str(FOUNDER_ID), "logo-group.jpg")]
    assert receiver.photos == {"bot": "logo-bot.jpg"}


def test_topic_icon_prefers_the_emoji_in_the_name_then_known_alternatives():
    icons = {"☁️": "cloud", "🔒": "lock", "📰": "news"}
    assert pick_icon("cloud_devops", "☁ Cloud, DevOps ve Veri", icons) == "cloud"  # varyasyon işareti farkı önemsiz
    assert pick_icon("security", "🔐 Güvenlik", icons) == "lock" and pick_icon("software", "💻 Yazılım", icons) is None
    assert plain_name("🔐 Güvenlik") == "Güvenlik" and plain_name("Sohbet odası") == "Sohbet odası"


# --- uzun okuma (Telegram içinde) ---------------------------------------------

CONTENT = {
    "lead": "Orion 5 duyuruldu.",
    "sections": [
        {"heading": "Ne oldu", "lines": ["Birinci <paragraf>.", "İkinci paragraf."], "list": False},
        {"heading": "Ayrıntılar", "lines": ["Sürüm 5.0", "Fiyat değişmedi"], "list": True},
    ],
    "source_url": "https://lab.example/orion?a=1&b=2", "source_name": "Lab Blog",
}


def test_longread_renders_as_rich_message_and_as_classic_text():
    rich = render_longread_rich("Orion 5 & ötesi", CONTENT)
    assert rich.startswith("<h2>Orion 5 &amp; ötesi</h2><p><b>Orion 5 duyuruldu.</b></p><h3>Ne oldu</h3><p>Birinci &lt;paragraf&gt;.</p>")
    assert "<ul><li>Sürüm 5.0</li><li>Fiyat değişmedi</li></ul>" in rich
    assert '<footer>Kaynak: <a href="https://lab.example/orion?a=1&amp;b=2">Lab Blog</a>' in rich

    text = render_longread_text("Orion 5 & ötesi", CONTENT)
    assert text.startswith("⚡ <b>Orion 5 &amp; ötesi</b>\n\n<b>Orion 5 duyuruldu.</b>\n\n<b>Ne oldu</b>\nBirinci &lt;paragraf&gt;.")
    assert "• Sürüm 5.0\n• Fiyat değişmedi" in text and "<h3>" not in text


def test_overlong_longread_text_drops_trailing_sections_but_keeps_the_source():
    content = {**CONTENT, "sections": [{"heading": f"Bölüm {n}", "lines": ["x" * 900], "list": False} for n in range(8)]}

    text = render_longread_text("Başlık", content)

    assert utf16_len(text) <= SAFE_LIMIT and "Bölüm 0" in text and "Bölüm 7" not in text and "Lab Blog</a>" in text


async def test_longread_stays_inside_telegram_and_opens_in_the_bot_chat(bot, receiver, sender, backend, clock, conn):
    bot.app.scoring.longread_native, bot.app.scoring.post_buttons = True, True
    await publish(bot, clock, backend, ORION, MAJOR, source="official", body=LONG_BODY)

    story = conn.execute("SELECT * FROM stories").fetchone()
    assert story["longread_url"] is None and json.loads(story["longread_json"])["source_url"] == "https://official.example/introducing-orion-5-flagship-model"
    (post,) = in_topic(sender, "ai_models")
    assert {"text": "⚡ Uzun okuma", "url": "https://t.me/gazete_bot?start=lr_1"} in post["buttons"][0]

    # Düğme botu "/start lr_1" ile açar: yazı zengin mesaj olarak gelir.
    (longread,) = await say(bot, receiver, sender, private(1, "/start lr_1"))
    assert longread["rich_html"].startswith(f"<h2>TR {ORION}</h2>") and "<h3>Ne yapmalı</h3>" in longread["rich_html"]
    assert longread["buttons"][0][0] == {"text": "📖 Kaynağı aç", "url": "https://official.example/introducing-orion-5-flagship-model"}
    assert longread["buttons"][0][1]["url"] == post_url(conn, ORION, "ai_models")

    # Grubun üyesi olmayan biri aynı linkle hiçbir şey alamaz.
    assert await say(bot, receiver, sender, private(2, "/start lr_1", user=STRANGER_ID)) == []
    (missing,) = await say(bot, receiver, sender, private(3, "/start lr_999"))
    assert "uzun okuması artık yok" in missing["text"]


async def test_longread_falls_back_to_a_classic_message_when_rich_messages_are_rejected(bot, receiver, sender, backend, clock):
    bot.app.scoring.longread_native = True
    await publish(bot, clock, backend, ORION, MAJOR, source="official", body=LONG_BODY)
    sender.errors = [SendBadRequest("rich messages are not supported")]

    (longread,) = await say(bot, receiver, sender, private(1, "/start lr_1"))

    assert longread["rich_html"] is None and longread["html"] is True
    assert longread["text"].startswith(f"⚡ <b>TR {ORION}</b>") and "<b>Ne oldu</b>" in longread["text"]


async def test_longread_can_open_in_the_group_only_for_the_member_who_tapped(bot, receiver, sender, backend, clock):
    bot.app.scoring.longread_native = bot.app.scoring.longread_inline = bot.app.scoring.post_buttons = True
    await publish(bot, clock, backend, ORION, MAJOR, source="official", body=LONG_BODY)
    (post,) = in_topic(sender, "ai_models")
    assert {"text": "⚡ Uzun okuma", "data": "lr:1"} in post["buttons"][0]

    await say(bot, receiver, sender, press(1, "lr:1", chat=CHAT))
    (shown,) = receiver.ephemeral
    assert shown["callback_id"] == "cb1" and shown["rich_html"].startswith(f"<h2>TR {ORION}</h2>")
    assert dms(sender, MEMBER_ID) == []  # grupta açıldı; özelden ayrıca mesaj gitmedi

    # Telegram yalnızca-basana-görünen mesajı kabul etmezse kişi bota özelden yönlendirilir.
    receiver.fail_ephemeral = True
    await say(bot, receiver, sender, press(2, "lr:1", chat=CHAT))
    assert receiver.answer_urls[-1] == "https://t.me/gazete_bot?start=lr_1" and len(receiver.ephemeral) == 1

    # Grubun üyesi olmayan birinin tıklaması yanıtsız kalır.
    await say(bot, receiver, sender, press(3, "lr:1", user=STRANGER_ID, chat=CHAT))
    assert len(receiver.ephemeral) == 1 and receiver.answer_urls[-1] is None


# --- konu takibi ---------------------------------------------------------------


async def test_member_follows_a_topic_and_is_told_privately_when_it_is_in_the_news(bot, receiver, sender, backend, clock, conn):
    (added,) = await say(bot, receiver, sender, private(1, "/takip Kubernetes"))
    assert "<b>Kubernetes</b> takibe alındı" in added["text"]
    (again,) = await say(bot, receiver, sender, private(2, "/takip KUBERNETES"))
    assert "zaten takip" in again["text"]

    await publish(bot, clock, backend, K8S)
    await publish(bot, clock, backend, "Postgres 19 released")
    await pipeline.tick(bot)

    (notice,) = [message for message in dms(sender, MEMBER_ID) if "Takip ettiğiniz konu" in message["text"]]
    assert "<b>Kubernetes</b>" in notice["text"] and f"<b>TR {K8S}</b>" in notice["text"]
    assert notice["buttons"] == [[{"text": "📰 Habere git", "url": post_url(conn, K8S, "software")}]]

    await pipeline.tick(bot)
    assert len([message for message in dms(sender, MEMBER_ID) if "Takip ettiğiniz konu" in message["text"]]) == 1


async def test_follow_list_has_remove_buttons_and_a_limit(bot, receiver, sender, conn):
    bot.app.scoring.follow_max_terms = 2
    await say(bot, receiver, sender, private(1, "/takip claude"))
    await say(bot, receiver, sender, private(2, "/takip #postgres"))
    (full,) = await say(bot, receiver, sender, private(3, "/takip rust"))
    assert "En fazla 2 konu" in full["text"]
    (invalid,) = await say(bot, receiver, sender, private(4, "/takip ?"))
    assert "en az iki harfli" in invalid["text"]

    (listing,) = await say(bot, receiver, sender, private(5, "/takipler"))
    assert "• claude\n• postgres" in listing["text"]
    assert listing["buttons"] == [[{"text": "✕ claude", "data": "fu:1"}], [{"text": "✕ postgres", "data": "fu:2"}]]

    # Başkasının takibi düğme verisiyle silinemez.
    await say(bot, receiver, sender, press(6, "fu:1", user=EDITOR_ID))
    assert [row["term"] for row in follows.list_for(conn, MEMBER_ID)] == ["claude", "postgres"]
    await say(bot, receiver, sender, press(7, "fu:1"))
    assert receiver.answers[-1][1] == "claude takipten çıkarıldı." and "claude" not in receiver.edits[-1]["text"]
    (removed,) = await say(bot, receiver, sender, private(8, "/birak Postgres"))
    assert "takipten çıkarıldı" in removed["text"] and follows.list_for(conn, MEMBER_ID) == []


def test_follow_terms_match_whole_short_words_and_word_starts():
    assert follows.matches("kubernetes", "kubernetes'in yeni surumu") and follows.matches("go", "go 1.30 cikti")
    assert not follows.matches("go", "google yeni model duyurdu") and not follows.matches("ai", "openai duyurdu")
    assert follows.matches("guvenlik", "yeni guvenlik acigi") and not follows.matches("rust", "trust me")


async def test_follow_notices_respect_the_daily_cap(bot, receiver, sender, backend, clock):
    bot.app.scoring.follow_daily_cap = 1
    await say(bot, receiver, sender, private(1, "/takip released"))
    await publish(bot, clock, backend, K8S)
    await publish(bot, clock, backend, "Postgres 19 released")
    await pipeline.tick(bot)

    assert len([message for message in dms(sender, MEMBER_ID) if "Takip ettiğiniz konu" in message["text"]]) == 1


# --- arama, bugün ---------------------------------------------------------------


async def test_inline_search_answers_members_only(bot, receiver, sender, backend, clock, conn):
    await publish(bot, clock, backend, K8S)
    await publish(bot, clock, backend, "Postgres 19 released")

    receiver.batches.append(([
        IncomingInline(update_id=1, query_id="q1", user_id=MEMBER_ID, query="KUBERNETES"),
        IncomingInline(update_id=2, query_id="q2", user_id=MEMBER_ID, query=""),
        IncomingInline(update_id=3, query_id="q3", user_id=STRANGER_ID, query="kubernetes"),
    ], 4))
    await pipeline.tick(bot)

    found, latest, stranger = (results for _query, results in receiver.inline_answers)
    assert [item["title"] for item in found] == [f"TR {K8S}"] and found[0]["text"].startswith(f"<b>TR {K8S}</b>\n")
    assert found[0]["buttons"][0][0] == {"text": "📰 Gazetede oku", "url": post_url(conn, K8S, "software")}
    assert [item["title"] for item in latest] == ["TR Postgres 19 released", f"TR {K8S}"]  # sorgu boşsa en yeniler
    assert stranger == []


async def test_today_lists_the_days_posts_by_section(bot, receiver, sender, backend, clock, conn):
    (empty,) = await say(bot, receiver, sender, private(1, "/bugun"))
    assert "henüz haber paylaşılmadı" in empty["text"]

    await publish(bot, clock, backend, K8S)
    (today,) = await say(bot, receiver, sender, private(2, "/bugun"))
    assert "<b>Bugün paylaşılan 1 haber</b>" in today["text"] and "<b>💻 Yazılım</b>" in today["text"]
    assert f'<a href="{post_url(conn, K8S, "software")}">TR {K8S}</a>' in today["text"]

    # Karşılama mesajındaki düğme de aynı listeyi verir.
    (same,) = await say(bot, receiver, sender, press(3, "mb:today"))
    assert same["text"] == today["text"]


# --- haftanın özeti ve anket ----------------------------------------------------


def test_weekly_digest_text():
    view = WeeklyView(
        span="7–13 Aralık 2026", posts=84, reactions=31, shares=0,
        entries=[WeeklyEntry("Birinci & haber", "https://t.me/c/1/2/3", likes=4), WeeklyEntry("İkinci", "https://t.me/c/1/2/4", likes=1)],
        winner=WeeklyEntry("Geçen haftanın kazananı", "https://t.me/c/1/2/1"), winner_votes=7, poll_topic="💬 Sohbet",
    )
    text = render_weekly(view)
    assert text.startswith("<b>Haftanın Özeti · 7–13 Aralık 2026</b>\n\n<i>Bu hafta 84 haber paylaşıldı, 31 tepki geldi.</i>")
    assert '1. <a href="https://t.me/c/1/2/3">Birinci &amp; haber</a> · 👍 4\n2. <a href="https://t.me/c/1/2/4">İkinci</a>' in text
    assert "🏆 <b>Geçen haftanın haberi</b> (7 oy)" in text and "anket 💬 Sohbet konusunda" in text


async def test_weekly_digest_and_poll_then_the_winner_next_week(bot, receiver, sender, backend, clock, conn):
    bot.app.scoring.weekly_digest = True
    await publish(bot, clock, backend, K8S)
    await publish(bot, clock, backend, "Postgres 19 released")
    assert not [message for message in sender.sent if message["poll"]]  # Salı: henüz vakti değil

    clock.set(datetime(2026, 12, 11, 14, 5, tzinfo=timezone.utc))  # Cuma 17:05 İstanbul
    await pipeline.tick(bot)
    await pipeline.tick(bot)

    (weekly,) = [message for message in in_topic(sender, "front") if "Haftanın Özeti" in message["text"]]
    assert "8–11" not in weekly["text"] and "5–11 Aralık 2026" in weekly["text"] and f"TR {K8S}</a>" in weekly["text"]
    (poll,) = [message for message in sender.sent if message["poll"]]
    assert poll["thread_id"] == THREADS["chat"] and poll["poll"]["question"] == "Haftanın haberi hangisiydi?"
    assert sorted(poll["poll"]["options"]) == sorted([f"TR {K8S}", "TR Postgres 19 released"])

    # Bir sonraki Cuma: anket kapatılır, en çok oy alan haber duyurulur.
    winner = poll["poll"]["options"][1]
    receiver.poll_votes = [2, 9]
    clock.set(datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc))
    await publish(bot, clock, backend, "Rust 2.0 released")
    clock.set(datetime(2026, 12, 18, 14, 5, tzinfo=timezone.utc))
    await pipeline.tick(bot)

    poll_message_id = conn.execute("SELECT tg_message_id FROM outbox WHERE dedup_key = 'weekly_poll:2026-W50'").fetchone()[0]
    assert receiver.stopped_polls == [(CHAT, poll_message_id)]
    second = [message for message in in_topic(sender, "front") if "Haftanın Özeti" in message["text"]][-1]
    assert "🏆 <b>Geçen haftanın haberi</b> (9 oy)" in second["text"] and f">{winner}</a>" in second["text"]
    assert len([message for message in sender.sent if message["poll"]]) == 1  # tek haberle anket açılmaz


# --- duyuru, karşılama -----------------------------------------------------------


async def test_founder_announces_to_the_front_page_after_confirming(bot, receiver, sender):
    (preview,) = await say(bot, receiver, sender, private(1, "/duyuru Cuma 15:00'te <demo> günü var", user=FOUNDER_ID))
    assert "Önizleme" in preview["text"] and "&lt;demo&gt;" in preview["text"] and in_topic(sender, "front") == []
    assert [button["data"] for button in preview["buttons"][0]] == ["an:1", "an:0"]

    await say(bot, receiver, sender, press(2, "an:1", user=FOUNDER_ID))
    (announcement,) = in_topic(sender, "front")
    assert announcement["text"] == "📣 <b>Duyuru</b>\n\nCuma 15:00'te &lt;demo&gt; günü var" and announcement["silent"] is False

    # Aynı taslak ikinci kez yayınlanamaz; yöneticiler duyuru yazamaz.
    await say(bot, receiver, sender, press(3, "an:1", user=FOUNDER_ID))
    assert receiver.answers[-1][1] == "Bekleyen duyuru yok." and len(in_topic(sender, "front")) == 1
    (denied,) = await say(bot, receiver, sender, private(4, "/duyuru deneme", user=EDITOR_ID))
    assert "yalnızca kurucuya" in denied["text"]


async def test_new_member_is_welcomed_and_a_leaving_member_is_forgotten(bot, receiver, sender, conn):
    bot.app.scoring.welcome_members = True
    newcomer = 555
    receiver.batches.append(([IncomingMembership(1, CHAT, newcomer, "Can", is_bot=False, joined=True)], 2))
    await pipeline.tick(bot)

    (welcome,) = in_topic(sender, "chat")
    assert f'<a href="tg://user?id={newcomer}">Can</a>' in welcome["text"] and welcome["silent"] is True
    assert welcome["buttons"][0][0]["url"] == "https://t.me/gazete_bot?start=merhaba"

    # Katıldığı görülen kişi, üyelik sorgusu beklenmeden botu kullanabilir.
    (added,) = await say(bot, receiver, sender, private(2, "/takip docker", user=newcomer, name="Can"))
    assert "takibe alındı" in added["text"]

    receiver.batches.append(([IncomingMembership(3, CHAT, newcomer, "Can", is_bot=False, joined=False)], 4))
    await pipeline.tick(bot)
    assert follows.list_for(conn, newcomer) == []
    assert await say(bot, receiver, sender, private(5, "/bugun", user=newcomer, name="Can")) == []
