"""Telegram'dan yönetim: roller, düğmeli panel, ayarlar, duraklatma, tepkiler, rapor ve üye özellikleri."""


import pytest

from newsbot import overrides, pipeline, scheduler, shares
from newsbot.admin_commands import commands_for
from newsbot.collect import FetchResult, RawItem
from newsbot.intro import publish_intro
from newsbot.roles import ADMIN, FOUNDER
from newsbot.telegram.inbox import IncomingCallback, IncomingMessage, IncomingReaction
from newsbot.telegram.topics import save_topic

CHAT = "-1001234567890"
FOUNDER_ID, OWNER_ID, EDITOR_ID, MEMBER_ID, STRANGER_ID = 42, 100, 200, 300, 999
THREADS = {"front": 10, "ai_models": 11, "ai_dev": 12, "software": 13, "security": 14, "industry": 15, "chat": 16, "shared": 17}
TITLE = "Kubernetes 2.0 released"
ARTICLE = "Uzun bir makale metni; bot bunu okuyup özetleyecek. " * 5


def private(update_id, text, user=FOUNDER_ID, name="Deniz", urls=()):
    return IncomingMessage(
        update_id=update_id, chat_id=str(user), chat_type="private", message_id=update_id, thread_id=None,
        user_id=user, user_name=name, is_bot=False, text=text, urls=tuple(urls),
    )


def press(update_id, data, user=FOUNDER_ID, message_id=77):
    return IncomingCallback(
        update_id=update_id, callback_id=f"cb{update_id}", chat_id=str(user), chat_type="private",
        message_id=message_id, user_id=user, user_name="Deniz", data=data,
    )


@pytest.fixture
def bot(ctx, receiver, conn, clock, monkeypatch):
    """Dinleyen bot; grupta bir sahip, bir yönetici ve bir üye var."""
    ctx.receiver = receiver
    receiver.admins = {OWNER_ID: "creator", EDITOR_ID: "administrator"}
    receiver.members = {MEMBER_ID}
    for key, thread_id in THREADS.items():
        save_topic(conn, CHAT, key, thread_id, key, clock.now())

    async def no_items(source, state, http, now):
        return FetchResult(items=[])

    async def read(_http, url):
        return ARTICLE, "article"

    async def no_article(_http, _url):
        return None

    monkeypatch.setattr(pipeline, "fetch_source", no_items)
    monkeypatch.setattr(shares, "read_shared", read)
    monkeypatch.setattr("newsbot.llm.writer.fetch_article_text", no_article)
    return ctx


def dms(sender, user):
    return [message for message in sender.sent if message["chat_id"] == str(user)]


async def say(bot, receiver, sender, event):
    """Tek bir olayı işler; ilgili kişinin özel sohbetine giden yeni mesajları döner."""
    user = event.user_id
    before = len(dms(sender, user))
    receiver.batches.append(([event], event.update_id + 1))
    await pipeline.tick(bot)
    return dms(sender, user)[before:]


# --- roller -------------------------------------------------------------------


async def test_roles_come_from_the_group(bot, receiver, sender):
    # Grubun sahibi kurucudur: ayarları açabilir.
    (reply,) = await say(bot, receiver, sender, private(1, "/ayarlar", user=OWNER_ID))
    assert ("<b>Ayarlar</b>" in reply["text"]) and reply["buttons"]

    # Grubun yöneticisi kaynakları görür ama ayarlara ve silmeye giremez.
    assert "<b>Kaynaklar</b>" in (await say(bot, receiver, sender, private(2, "/kaynaklar", user=EDITOR_ID)))[0]["text"]
    assert "yalnızca kurucuya" in (await say(bot, receiver, sender, private(3, "/ayarlar", user=EDITOR_ID)))[0]["text"]
    assert "yalnızca kurucuya" in (await say(bot, receiver, sender, private(4, "/kaynak_sil blog", user=EDITOR_ID)))[0]["text"]

    # Üye yönetim komutlarını kullanamaz; komut listesi de ona gösterilmez.
    (denied,) = await say(bot, receiver, sender, private(5, "/kaynaklar", user=MEMBER_ID))
    assert "tanımıyorum" in denied["text"] and "kaynak" not in denied["text"]

    # Grupta olmayan biri hiç yanıt almaz.
    assert await say(bot, receiver, sender, private(6, "/start", user=STRANGER_ID)) == []


async def test_command_menus_are_registered_per_role(bot, receiver):
    await scheduler.register_menus(bot)

    assert [name for name, _ in receiver.default_commands] == ["bugun", "ara", "takip", "takipler", "yardim"]
    founders, editors = receiver.registered
    assert founders == ([FOUNDER_ID, OWNER_ID], commands_for(FOUNDER)) and editors == ([EDITOR_ID], commands_for(ADMIN))
    assert "ayarlar" in dict(commands_for(FOUNDER)) and "ayarlar" not in dict(commands_for(ADMIN))


async def test_removed_admin_loses_access_after_the_cache_expires(bot, receiver, sender, clock):
    await say(bot, receiver, sender, private(1, "/durum", user=EDITOR_ID))
    receiver.admins.pop(EDITOR_ID)

    clock.advance(minutes=11)
    assert await say(bot, receiver, sender, private(2, "/durum", user=EDITOR_ID)) == []  # artık grupta da değil


# --- panel ve ayarlar ---------------------------------------------------------


async def test_panel_buttons_open_status_and_sources(bot, receiver, sender):
    (panel,) = await say(bot, receiver, sender, private(1, "/panel"))
    labels = [button["text"] for row in panel["buttons"] for button in row]
    assert labels == ["📡 Kaynaklar", "📊 Durum", "📈 Rapor", "⚙️ Ayarlar", "⏸ Yayını duraklat"]

    (status,) = await say(bot, receiver, sender, press(2, "m:status"))
    assert ("<b>Durum</b>" in status["text"]) and receiver.answers[-1][0] == "cb2"

    # Yönetici panelinde ayarlar ve duraklatma düğmesi yoktur; düğme verisi elle gönderilse de reddedilir.
    (editor_panel,) = await say(bot, receiver, sender, private(3, "/panel", user=EDITOR_ID))
    assert [button["text"] for row in editor_panel["buttons"] for button in row] == ["📡 Kaynaklar", "📊 Durum", "📈 Rapor"]
    await say(bot, receiver, sender, press(4, "m:pause", user=EDITOR_ID))
    assert "yalnızca kurucuya" in receiver.answers[-1][1] and receiver.edits == []


async def test_founder_changes_a_setting_with_buttons_and_it_survives_a_restart(bot, receiver, sender, conn):
    await say(bot, receiver, sender, press(1, "m:settings"))
    await say(bot, receiver, sender, press(2, "g:digest"))
    assert "Günün Özeti saati: <b>9</b>" in receiver.edits[-1]["text"]

    await say(bot, receiver, sender, press(3, "a:digest_hour:m"))
    await say(bot, receiver, sender, press(4, "a:digest_hour:m"))

    assert bot.app.scoring.digest_hour == 7 and receiver.answers[-1][1] == "Günün Özeti saati: 7"
    assert "Şu an: <b>7</b> ✏️" in receiver.edits[-1]["text"]

    # Yeniden başlatma: dosyadaki ayarlar yüklenir, Telegram'dan yapılan değişiklik üstüne uygulanır.
    bot.app.scoring = bot.base_scoring
    overrides.apply(bot)
    assert bot.app.scoring.digest_hour == 7

    await say(bot, receiver, sender, press(5, "r:digest_hour"))
    assert bot.app.scoring.digest_hour == 9 and conn.execute("SELECT COUNT(*) FROM setting_overrides").fetchone()[0] == 0


async def test_settings_cover_switches_times_limits_and_sections(bot, receiver, sender):
    await say(bot, receiver, sender, press(1, "a:post_images:t"))
    assert bot.app.scoring.post_images is True

    await say(bot, receiver, sender, press(2, "a:quiet_start:p"))
    assert bot.app.scoring.quiet_start == "00:00"  # 23:30 + 30 dk

    for update_id in range(3, 9):  # aralığın dışına çıkılamaz
        await say(bot, receiver, sender, press(update_id, "a:instant_threshold:p"))
    assert bot.app.scoring.instant_threshold == 10 and receiver.answers[-1][1] == "Sınıra ulaşıldı."

    await say(bot, receiver, sender, press(9, "a:section.security.min_score:p"))
    assert bot.app.section("security").min_score == 8 and bot.app.section("software").min_score == 6

    await say(bot, receiver, sender, press(10, "a:timezone:p"))  # listede olmayan ayar değiştirilemez
    assert receiver.answers[-1][1] == "Bu ayar artık yok." and bot.app.scoring.timezone == "Europe/Istanbul"


async def test_pause_holds_posts_until_resumed(bot, receiver, sender, backend, clock, monkeypatch):
    bot.app.scoring.flow_burst = 20
    backend.triage_script = {TITLE: {"event_type": "tool_or_repo", "section": "software", "importance": 7}}
    items = []

    async def feed(source, state, http, now):
        return FetchResult(items=list(items) if source.id == "blog" else [])

    monkeypatch.setattr(pipeline, "fetch_source", feed)
    replies = await say(bot, receiver, sender, private(1, "/duraklat"))
    assert "duraklatıldı" in replies[0]["text"]

    clock.advance(minutes=31)
    items.append(RawItem(external_id="k1", url="https://blog.example/k8s", title=TITLE, snippet="s", published_at=clock.now()))
    summary = await pipeline.tick(bot)
    assert summary["publishing"] == "paused" and summary["items_triaged"] == 1
    assert [message for message in sender.sent if message["chat_id"] == CHAT] == []

    await say(bot, receiver, sender, press(2, "m:resume"))
    clock.advance(minutes=1)
    await pipeline.tick(bot)
    (post,) = [message for message in sender.sent if message["thread_id"] == THREADS["software"]]
    assert (f"<b>TR {TITLE}</b>" in post["text"])


async def test_source_card_buttons_toggle_and_delete(bot, receiver, sender, monkeypatch):
    (card,) = await say(bot, receiver, sender, private(1, "/kaynak blog"))
    assert "<b>Some Blog</b> ✅ açık" in card["text"] and card["buttons"][0][0]["data"] == "t:blog:0"

    await say(bot, receiver, sender, press(2, "t:blog:0", user=EDITOR_ID))  # yönetici kapatabilir
    assert bot.app.source("blog").enabled is False and "⏸ kapalı" in receiver.edits[-1]["text"]
    assert receiver.edits[-1]["buttons"][0][0]["data"] == "t:blog:1"

    await say(bot, receiver, sender, press(3, "y:blog"))  # dosyadaki kaynak silinemez
    assert "silinemez" in receiver.answers[-1][1] and bot.app.source("blog") is not None


async def test_button_result_is_sent_as_a_new_message_when_the_old_one_cannot_be_edited(bot, receiver, sender):
    receiver.fail_edit = True

    (fallback,) = await say(bot, receiver, sender, press(1, "m:settings"))

    assert ("<b>Ayarlar</b>" in fallback["text"])


# --- tepkiler ve rapor --------------------------------------------------------


async def post_story(bot, clock, backend, monkeypatch, title=TITLE, section="software"):
    bot.app.scoring.flow_burst = 20
    backend.triage_script[title] = {"event_type": "tool_or_repo", "section": section, "importance": 7}
    item = RawItem(external_id=title, url=f"https://blog.example/{len(title)}", title=title, snippet="s", published_at=clock.now())

    async def feed(source, state, http, now):
        return FetchResult(items=[item] if source.id == "blog" else [])

    monkeypatch.setattr(pipeline, "fetch_source", feed)
    clock.advance(minutes=31)
    await pipeline.tick(bot)


def react(update_id, message_id, user, *emojis, chat=CHAT):
    return IncomingReaction(update_id=update_id, chat_id=chat, message_id=message_id, user_id=user, emojis=tuple(emojis))


async def test_reactions_are_counted_per_member_and_can_be_changed_or_withdrawn(bot, receiver, conn):
    receiver.batches = [(
        [
            react(1, 5, 1, "👍"), react(2, 5, 2, "🔥"), react(3, 5, 3, "👎"),
            react(4, 5, 3, "👍"),  # fikrini değiştirdi
            react(5, 5, 2),  # tepkisini geri aldı
            react(6, 5, None, "👍"),  # anonim tepki sayılmaz
            react(7, 5, 9, "👍", chat="-100555"),  # başka sohbet
        ],
        8,
    )]

    summary = await pipeline.tick(bot)

    assert summary["reactions_recorded"] == 5
    assert [tuple(row) for row in conn.execute("SELECT user_id, value FROM reactions ORDER BY user_id")] == [(1, 1), (3, 1)]


async def test_weekly_report_shows_sections_sources_and_liked_stories(bot, receiver, sender, backend, clock, conn, monkeypatch):
    await post_story(bot, clock, backend, monkeypatch)
    message_id = conn.execute("SELECT tg_message_id FROM outbox WHERE kind = 'post'").fetchone()[0]
    receiver.batches = [([react(1, message_id, 1, "👍"), react(2, message_id, 2, "❤"), react(3, message_id, 3, "👎")], 4)]
    await pipeline.tick(bot)

    (report,) = await say(bot, receiver, sender, private(5, "/rapor", user=EDITOR_ID))

    text = report["text"]
    assert "1 gönderi" in text and "3 tepki (3 kişiden)" in text
    assert "Yazılım Geliştirme: 1 gönderi · 👍 2 · 👎 1" in text
    assert f"👍 2 · <a href=\"https://t.me/c/1234567890/{THREADS['software']}/{message_id}\">TR {TITLE}</a>" in text
    assert "Some Blog: 1 · 2 · 1" in text and "hiç haberi paylaşılmayan 3 kaynak" in text

    (card,) = await say(bot, receiver, sender, private(6, "/kaynak blog"))
    assert "Son 7 gün: 1 gönderi · 👍 2 · 👎 1" in card["text"]


async def test_liked_stories_are_marked_in_the_daily_recap(bot, receiver, sender, backend, clock, conn, monkeypatch):
    await pipeline.tick(bot)  # bugünün (boş) özeti kapanır
    await post_story(bot, clock, backend, monkeypatch)
    message_id = conn.execute("SELECT tg_message_id FROM outbox WHERE kind = 'post'").fetchone()[0]
    receiver.batches = [([react(1, message_id, 1, "👍"), react(2, message_id, 2, "👍")], 3)]
    await pipeline.tick(bot)

    clock.advance(hours=24)
    await pipeline.tick(bot)

    digest = [message for message in sender.sent if message["thread_id"] == THREADS["front"]][-1]
    assert f"TR {TITLE}</a> · 👍 2" in digest["text"]


# --- üyeler: özelden link, grupta paylaşma, arama ------------------------------


async def test_member_gets_a_private_summary_and_can_publish_it_to_the_group(bot, receiver, sender, backend, conn, clock):
    (welcome,) = await say(bot, receiver, sender, private(1, "/start", user=MEMBER_ID, name="Ayşe"))
    assert welcome["text"].startswith("Merhaba Ayşe") and "Link gönderin" in welcome["text"]
    assert [button["text"] for row in welcome["buttons"] for button in row] == ["📅 Bugün", "🔎 Ara", "🔔 Takiplerim", "❓ Yardım"]

    link = "https://blog.example/yeni-arac"
    (summary,) = await say(bot, receiver, sender, private(2, f"buna bak {link}", user=MEMBER_ID, name="Ayşe", urls=[link]))
    assert ("<b>Paylaşılan haberin başlığı</b>" in summary["text"]) and summary["reply_to"] == 2
    assert summary["buttons"] == [[{"text": "📣 Grupta paylaş", "data": "pub:1"}]]
    assert [message for message in sender.sent if message["chat_id"] == CHAT] == []  # grupta hiçbir şey yok

    # Başkası bu özeti paylaşamaz.
    await say(bot, receiver, sender, press(3, "pub:1", user=EDITOR_ID))
    assert receiver.answers[-1][1] == "Bu özet artık paylaşılamıyor."

    await say(bot, receiver, sender, press(4, "pub:1", user=MEMBER_ID))
    assert receiver.answers[-1][1] == "Grupta paylaşıldı."
    (shared,) = [message for message in sender.sent if message["chat_id"] == CHAT]
    assert shared["thread_id"] == THREADS["shared"] and shared["text"].startswith("🔗 <b>Ayşe</b> paylaştı")
    assert shared["buttons"] == [[{"text": "🔗 Linki aç", "url": link}]] and shared["silent"] is True

    await say(bot, receiver, sender, press(5, "pub:1", user=MEMBER_ID))  # ikinci kez paylaşılmaz
    assert receiver.answers[-1][1] == "Bu özet zaten grupta paylaşıldı."
    assert len([message for message in sender.sent if message["chat_id"] == CHAT]) == 1

    # Paylaşılan özet ertesi günün özetinde botun gruptaki mesajına linklenir.
    clock.advance(hours=24)
    await pipeline.tick(bot)
    digest = [message for message in sender.sent if message["thread_id"] == THREADS["front"]][-1]
    assert f'/{THREADS["shared"]}/' in digest["text"] and "— Ayşe" in digest["text"]


async def test_private_summaries_that_stay_private_never_reach_the_recap(bot, receiver, sender, clock):
    await pipeline.tick(bot)
    link = "https://blog.example/ozel"
    await say(bot, receiver, sender, private(1, link, user=MEMBER_ID, urls=[link]))

    clock.advance(hours=24)
    summary = await pipeline.tick(bot)

    assert summary["digest"] == "empty"


async def test_member_without_a_link_gets_a_hint(bot, receiver, sender):
    (hint,) = await say(bot, receiver, sender, private(1, "selam", user=MEMBER_ID))

    assert "Bir link gönderin" in hint["text"]


async def test_archive_search_matches_turkish_text_and_tags(bot, receiver, sender, backend, clock, conn, monkeypatch):
    await post_story(bot, clock, backend, monkeypatch, title="Güvenlik açığı İstanbul sürümünde kapatıldı", section="security")
    backend.triage_script["Güvenlik açığı İstanbul sürümünde kapatıldı"]["importance"] = 9

    (found,) = await say(bot, receiver, sender, private(5, "/ara guvenlik ISTANBUL", user=MEMBER_ID))
    assert "için bulunanlar" in found["text"] and "TR Güvenlik açığı" in found["text"]
    assert f"https://t.me/c/1234567890/{THREADS['security']}/" in found["text"]

    (missing,) = await say(bot, receiver, sender, private(6, "/ara <b>yok</b>", user=MEMBER_ID))
    assert "bulamadım" in missing["text"] and "&lt;b&gt;yok&lt;/b&gt;" in missing["text"]

    (usage,) = await say(bot, receiver, sender, private(7, "/ara", user=MEMBER_ID))
    assert "Ne arayalım" in usage["text"]


# --- tanıtım ve yedek ---------------------------------------------------------


async def test_intro_is_posted_pinned_and_later_edited_in_place(bot, receiver, conn):
    notes = await publish_intro(bot, receiver)

    (sent,) = receiver.sent_now
    assert sent["thread_id"] == THREADS["front"] and "Teknoloji Gazetesi" in sent["text"] and "🔗 Üyelerden" in sent["text"]
    assert sent["buttons"][0][0]["url"] == "https://t.me/gazete_bot?start=merhaba"
    assert receiver.pinned == [(CHAT, 901)] and receiver.profile is not None and "sabitlendi" in notes

    again = await publish_intro(bot, receiver)

    assert len(receiver.sent_now) == 1 and receiver.edits[-1]["message_id"] == 901 and "güncellendi" in again


async def test_founder_can_request_intro_and_backup_from_telegram(bot, receiver, sender, tmp_path):
    (intro,) = await say(bot, receiver, sender, private(1, "/tanitim"))
    assert "Tanıtım mesajı Manşet konusuna gönderildi." in intro["text"]

    (backup,) = await say(bot, receiver, sender, private(2, "/yedek"))
    assert "Yedek yukarıda" in backup["text"] and receiver.documents[0][0] == str(FOUNDER_ID)
    assert receiver.documents[0][1].startswith("manual-") and list((tmp_path / "backups").glob("manual-*")) == []

    (denied,) = await say(bot, receiver, sender, private(3, "/yedek", user=EDITOR_ID))
    assert "yalnızca kurucuya" in denied["text"] and len(receiver.documents) == 1
