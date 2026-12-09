"""Sade düzen: iki haber konusu (bölümler bunlarda toplanır), Linkler ve Sohbet; Manşet yok."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from newsbot import pipeline, scheduler
from newsbot.admin_commands import handle_command
from newsbot.collect import FetchResult, RawItem
from newsbot.config import AppConfig, NewsTopicConfig, ScoringConfig, SectionConfig
from newsbot.db import kv_get, kv_set
from newsbot.intro import BOT_NAME, publish_intro
from newsbot.telegram.forum import setup_forum, wanted_topics
from newsbot.telegram.inbox import IncomingCallback, IncomingMessage
from newsbot.telegram.sender import SendForbidden
from newsbot.telegram.topics import save_topic, topics_for

CHAT = "-1001234567890"
OWNER_ID, MEMBER_ID = 100, 300
THREADS = {"ai": 21, "tech": 22, "shared": 23, "chat": 24}
DESK = {"ai_models": "ai", "ai_dev": "ai", "software": "tech", "security": "tech", "industry": "tech"}
K8S = "Kubernetes 2.0 released"
ORION = "Introducing Orion 5 flagship model"
TOOL = {"event_type": "tool_or_repo", "section": "software", "importance": 7}
MAJOR = {"event_type": "major_release", "section": "ai_models", "importance": 10}


@pytest.fixture
def bot(ctx, receiver, conn, clock, monkeypatch):
    """Sade düzende dinleyen bot: haber konuları Yapay Zeka ve Yazılım ve Altyapı."""
    app = ctx.app
    app.news_topics = [NewsTopicConfig(id="ai", name="🧠 Yapay Zeka"), NewsTopicConfig(id="tech", name="💻 Yazılım ve Altyapı")]
    for section in app.sections:
        section.topic = DESK[section.id]
    app.front_topic_name = None
    app.shared_topic_name = "🔗 Linkler"
    app.scoring.flow_burst = 20
    ctx.receiver = receiver
    receiver.admins = {OWNER_ID: "creator"}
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


async def publish(bot, clock, backend, title, script=TOOL, *, source="blog"):
    backend.triage_script[title] = script
    slug = title.lower().replace(" ", "-")
    bot.feed.setdefault(source, []).append(RawItem(
        external_id=slug, url=f"https://{source}.example/{slug}", title=title, snippet="s", published_at=clock.now(),
    ))
    clock.advance(minutes=31)
    await pipeline.tick(bot)


def in_topic(sender, key):
    return [message for message in sender.sent if message["chat_id"] == CHAT and message["thread_id"] == THREADS[key]]


def post_of(sender, title):
    (post,) = [message for message in sender.sent if f"<b>TR {title}</b>" in message["text"]]
    return post


# --- yapılandırma ---------------------------------------------------------------


def _sections(**topics):
    return [
        SectionConfig(id=key, name=key, label=key, description="d", topic=topic) for key, topic in topics.items()
    ]


def test_sections_must_belong_to_a_defined_news_topic():
    topics = [NewsTopicConfig(id="ai", name="Yapay Zeka")]
    AppConfig(sources=[], scoring=ScoringConfig(), sections=_sections(ai_models="ai"), news_topics=topics)
    with pytest.raises(ValidationError, match="topic"):
        AppConfig(sources=[], scoring=ScoringConfig(), sections=_sections(ai_models="tech"), news_topics=topics)
    with pytest.raises(ValidationError, match="news_topics"):
        AppConfig(sources=[], scoring=ScoringConfig(), sections=_sections(ai_models="ai"))
    with pytest.raises(ValidationError, match="konu kimliği"):
        NewsTopicConfig(id="chat", name="Sohbet")


def test_the_group_has_four_topics_and_no_front_page(bot):
    assert [(topic.key, topic.read_only) for topic in wanted_topics(bot.app)] == [
        ("ai", True), ("tech", True), ("shared", False), ("chat", False),
    ]
    assert bot.app.topic_key("security") == "tech" and bot.app.topic_sections("ai") == ["ai_models", "ai_dev"]


def test_the_shipped_configuration_uses_the_simple_layout():
    from pathlib import Path

    from newsbot.config import load_config

    app = load_config(Path(__file__).parent.parent / "config")
    assert app.front_topic_name is None and [key for key, _, _ in app.news_topic_list] == ["ai", "tech"]
    assert {app.topic_key(section.id) for section in app.sections} == {"ai", "tech"}


# --- akış -----------------------------------------------------------------------


async def test_each_story_lands_in_the_topic_of_its_section(bot, sender, backend, clock):
    await publish(bot, clock, backend, K8S)
    await publish(bot, clock, backend, ORION, {**MAJOR, "importance": 7})

    assert post_of(sender, K8S)["thread_id"] == THREADS["tech"]
    assert post_of(sender, ORION)["thread_id"] == THREADS["ai"]
    assert post_of(sender, K8S)["silent"] is True


async def test_important_story_is_announced_by_its_own_post(bot, sender, backend, clock, conn):
    await pipeline.tick(bot)  # kaynakların ilk çekimi: eski haberler duyurulmaz
    await publish(bot, clock, backend, ORION, MAJOR, source="official")
    clock.advance(minutes=1)
    await pipeline.tick(bot)

    post = post_of(sender, ORION)
    assert post["thread_id"] == THREADS["ai"] and post["silent"] is False
    assert post["text"].startswith("🔴 <b>ÖNEMLİ</b> · 🚀")
    assert not conn.execute("SELECT 1 FROM outbox WHERE kind = 'headline'").fetchone()  # ikinci mesaj yok


async def test_story_that_becomes_important_later_gets_a_reply_in_its_topic(bot, sender, backend, clock, conn):
    await publish(bot, clock, backend, K8S)
    post = post_of(sender, K8S)
    conn.execute("UPDATE stories SET headline_at = ?, final_score = 9", (clock.now().isoformat().replace("+00:00", "Z"),))

    clock.advance(minutes=1)
    await pipeline.tick(bot)

    (headline,) = [message for message in sender.sent if "ÖNEMLİ" in message["text"]]
    assert headline["thread_id"] == THREADS["tech"] and headline["reply_to"] == sender.sent.index(post) + 1
    assert headline["buttons"] is None  # yanıt zaten gönderiyi gösteriyor


async def test_each_news_topic_gets_its_own_morning_digest(bot, sender, backend, clock, conn):
    await pipeline.tick(bot)  # bugünün (boş) özeti kapanır
    await publish(bot, clock, backend, K8S)
    await publish(bot, clock, backend, ORION, {**MAJOR, "importance": 7})

    clock.advance(hours=22)
    await pipeline.tick(bot)

    (tech,) = [message for message in in_topic(sender, "tech") if "Günün Özeti" in message["text"]]
    (ai,) = [message for message in in_topic(sender, "ai") if "Günün Özeti" in message["text"]]
    assert f"TR {K8S}" in tech["text"] and ORION not in tech["text"] and "bu konuda 1 tanesi" in tech["text"]
    assert f"TR {ORION}" in ai["text"] and K8S not in ai["text"]
    assert tech["silent"] is False and ai["silent"] is False
    assert conn.execute("SELECT COUNT(*) FROM digests").fetchone()[0] == 2  # dün (boş) ve bugün


async def test_intro_and_announcements_go_to_the_chat_topic(bot, receiver, sender, conn, clock):
    report = await publish_intro(bot, receiver)

    (intro,) = receiver.sent_now
    assert intro["thread_id"] == THREADS["chat"] and "Sohbet konusuna gönderildi" in report
    assert "🧠 Yapay Zeka — Modeller ve Araştırma, AI ile Geliştirme" in intro["text"]
    assert "Manşet" not in intro["text"] and "Her haber konusuna her sabah 09:00'da Günün Özeti gelir" in intro["text"]
    assert receiver.name == BOT_NAME

    message = IncomingMessage(
        update_id=5, chat_id=str(OWNER_ID), chat_type="private", message_id=5, thread_id=None,
        user_id=OWNER_ID, user_name="Sahip", is_bot=False, text="/duyuru Yarın bakım var",
    )
    (preview,) = await handle_command(bot, message)
    assert "Sohbet konusunda böyle görünecek" in preview.text
    receiver.batches.append(([IncomingCallback(
        update_id=6, callback_id="cb6", chat_id=str(OWNER_ID), chat_type="private", message_id=77,
        user_id=OWNER_ID, user_name="Sahip", data="an:1",
    )], 7))
    await pipeline.tick(bot)
    (announcement,) = [message for message in sender.sent if "Duyuru" in message["text"]]
    assert announcement["thread_id"] == THREADS["chat"]


# --- kurulum ----------------------------------------------------------------------


class ForumBot:
    """setup_forum'un kullandığı aiogram yöntemlerinin sahtesi."""

    def __init__(self):
        self.created, self.renamed, self.deleted = [], [], []

    async def get_me(self):
        return type("Me", (), {"id": 1})()

    async def get_chat(self, _chat):
        return type("Chat", (), {"is_forum": True})()

    async def get_chat_member(self, _chat, _user):
        return type("Member", (), {"status": "administrator", "can_manage_topics": True})()

    async def create_forum_topic(self, _chat, name, icon_color=None):
        self.created.append(name)
        return type("Topic", (), {"message_thread_id": 90 + len(self.created)})()

    async def edit_forum_topic(self, _chat, thread_id, name=None):
        self.renamed.append((thread_id, name))

    async def delete_forum_topic(self, _chat, thread_id):
        self.deleted.append(thread_id)

    async def hide_general_forum_topic(self, _chat):
        return True


async def test_setup_deletes_old_section_topics_only_when_asked(bot, conn, clock):
    for key, thread_id in {"front": 3, "ai_dev": 5, "security": 8}.items():
        save_topic(conn, CHAT, key, thread_id, key, clock.now())
    save_topic(conn, CHAT, "ai", THREADS["ai"], "", clock.now())  # --adopt ile devralınan eski konu
    forum = ForumBot()

    report = await setup_forum(forum, conn, bot.app, CHAT, clock.now(), close=False)
    assert report.deleted == [] and forum.deleted == [] and "front" in topics_for(conn, CHAT)
    assert (THREADS["ai"], "🧠 Yapay Zeka") in forum.renamed

    report = await setup_forum(forum, conn, bot.app, CHAT, clock.now(), close=False, prune=True)
    assert sorted(report.deleted) == ["ai_dev", "front", "security"] and sorted(forum.deleted) == [3, 5, 8]
    assert set(topics_for(conn, CHAT)) == set(THREADS) and forum.created == []


# --- bot değişimi -------------------------------------------------------------------


async def test_new_bot_token_resets_bot_bound_state(bot, receiver, conn):
    assert await scheduler.check_bot_identity(bot) is False  # ilk kayıt
    for key, value in {"tg_update_offset": "486450700", "intro_message": f"{CHAT}:47", "roles_admins": "{}"}.items():
        kv_set(conn, key, value)

    assert await scheduler.check_bot_identity(bot) is False  # aynı bot: dokunulmaz
    assert kv_get(conn, "tg_update_offset") == "486450700"

    receiver.identity = 2
    assert await scheduler.check_bot_identity(bot) is True
    assert kv_get(conn, "tg_update_offset") is None and kv_get(conn, "intro_message") is None
    assert kv_get(conn, "roles_admins") is None and kv_get(conn, "bot_username") == "gazete_bot"


async def test_member_who_never_started_the_bot_does_not_pause_the_group(bot, sender, clock, conn):
    conn.execute(
        "INSERT INTO outbox (dedup_key, kind, chat_id, text_html, state, created_at) "
        "VALUES ('reply:1', 'reply', ?, 'özel yanıt', 'pending', '2026-12-08T07:00:00Z')", (str(MEMBER_ID),),
    )
    conn.execute(
        "INSERT INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, state, created_at) "
        "VALUES ('post:x', 'post', ?, 22, 'haber', 'pending', '2026-12-08T07:00:01Z')", (CHAT,),
    )
    sender.errors = [SendForbidden("bot can't initiate conversation with a user")]

    await pipeline.outbox_stage(bot)

    states = dict(conn.execute("SELECT dedup_key, state FROM outbox").fetchall())
    assert states == {"reply:1": "failed", "post:x": "sent"}
    assert not kv_get(conn, "telegram_paused_until")


async def test_network_errors_are_classified_by_aiogram_message():
    from aiogram.exceptions import TelegramNetworkError
    from aiogram.methods import SendMessage

    from newsbot.telegram.sender import AiogramSender, SendAmbiguousError, SendTemporaryError

    sender = AiogramSender("123456:TEST")
    method = SendMessage(chat_id=1, text="x")

    async def refused(**_kwargs):
        raise TelegramNetworkError(method=method, message="ClientConnectorError: Cannot connect to host")

    async def dropped(**_kwargs):
        raise TelegramNetworkError(method=method, message="ServerDisconnectedError: Server disconnected")

    try:
        sender.bot.send_message = refused
        with pytest.raises(SendTemporaryError):  # hiç bağlanılamadı: mesaj gitmedi, yeniden denenir
            await sender.send("1", "x", html=True, preview_url=None, silent=True)
        sender.bot.send_message = dropped
        with pytest.raises(SendAmbiguousError, match="ServerDisconnectedError"):
            await sender.send("1", "x", html=True, preview_url=None, silent=True)
    finally:
        await sender.close()
