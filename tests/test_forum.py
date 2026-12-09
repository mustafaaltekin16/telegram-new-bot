"""Konulu grubun kurulumu: sahte bir bot ile."""

from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from newsbot.telegram.forum import PROBE_TEXT, setup_forum, wanted_topics
from newsbot.telegram.topics import CHAT, FRONT, SHARED, topics_for

CHAT_ID = "-1001234567890"


def bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message=message)


class FakeBot:
    def __init__(self, *, is_forum=True, can_manage_topics=True, closed_topics_accept_bot=True) -> None:
        self.is_forum = is_forum
        self.can_manage_topics = can_manage_topics
        self.closed_topics_accept_bot = closed_topics_accept_bot
        self.calls: list[tuple] = []
        self.closed: set[int] = set()
        self._next_thread = 10

    async def get_me(self):
        return SimpleNamespace(id=999, username="test_bot")

    async def get_chat(self, chat_id):
        return SimpleNamespace(id=chat_id, title="Gazete Test", type="supergroup", is_forum=self.is_forum)

    async def get_chat_member(self, chat_id, user_id):
        return SimpleNamespace(status="administrator", can_manage_topics=self.can_manage_topics)

    async def create_forum_topic(self, chat_id, name, icon_color=None):
        self._next_thread += 1
        self.calls.append(("create", name, icon_color))
        return SimpleNamespace(message_thread_id=self._next_thread, name=name)

    async def edit_forum_topic(self, chat_id, message_thread_id, name=None):
        self.calls.append(("edit", message_thread_id, name))

    async def close_forum_topic(self, chat_id, message_thread_id):
        if message_thread_id in self.closed:
            raise bad_request("Bad Request: TOPIC_NOT_MODIFIED")
        self.closed.add(message_thread_id)
        self.calls.append(("close", message_thread_id))

    async def reopen_forum_topic(self, chat_id, message_thread_id):
        self.closed.discard(message_thread_id)
        self.calls.append(("reopen", message_thread_id))

    async def hide_general_forum_topic(self, chat_id):
        self.calls.append(("hide_general",))

    async def send_message(self, chat_id, text, message_thread_id=None, disable_notification=False):
        if message_thread_id in self.closed and not self.closed_topics_accept_bot:
            raise bad_request("Bad Request: TOPIC_CLOSED")
        self.calls.append(("send", message_thread_id, text, disable_notification))
        return SimpleNamespace(message_id=500)

    async def delete_message(self, chat_id, message_id):
        self.calls.append(("delete", message_id))

    def count(self, name):
        return sum(call[0] == name for call in self.calls)


async def test_setup_creates_topics_closes_news_and_probes(conn, app, clock):
    bot = FakeBot()

    report = await setup_forum(bot, conn, app, CHAT_ID, clock.now())

    topics = topics_for(conn, CHAT_ID)
    assert report.ok and report.can_post_when_closed is True
    assert set(topics) == {FRONT, *app.section_ids, SHARED, CHAT}
    assert bot.calls[0] == ("create", "📰 Manşet", 16766590)
    # Haber konuları kapalı; üyelerin yazdığı iki konu (Üyelerden, Sohbet) açık.
    assert all(topics[key]["closed"] for key in [FRONT, *app.section_ids])
    assert not topics[CHAT]["closed"] and not topics[SHARED]["closed"]
    assert topics[CHAT]["thread_id"] not in bot.closed and topics[SHARED]["thread_id"] not in bot.closed
    # Deneme mesajı Manşet dışındaki kapalı bir konuya sessizce atılıp silindi.
    probe = next(call for call in bot.calls if call[0] == "send")
    assert probe == ("send", topics[app.section_ids[0]]["thread_id"], PROBE_TEXT, True)
    assert bot.count("delete") == 1 and bot.count("hide_general") == 1


async def test_setup_is_idempotent(conn, app, clock):
    bot = FakeBot()
    await setup_forum(bot, conn, app, CHAT_ID, clock.now())
    created, closed = bot.count("create"), bot.count("close")

    report = await setup_forum(bot, conn, app, CHAT_ID, clock.now())

    assert report.ok and report.created == [] and report.closed == []
    assert bot.count("create") == created and bot.count("close") == closed


async def test_new_section_gets_its_topic_and_renames_are_synced(conn, app, clock):
    bot = FakeBot()
    await setup_forum(bot, conn, app, CHAT_ID, clock.now())
    app.sections[0].name = "🧠 Yeni Ad"
    app.sections.append(app.sections[0].model_copy(update={"id": "data", "name": "📊 Veri"}))

    report = await setup_forum(bot, conn, app, CHAT_ID, clock.now())

    assert report.created == ["data"] and report.renamed == ["ai_models"]
    assert topics_for(conn, CHAT_ID)["ai_models"]["name"] == "🧠 Yeni Ad"
    assert topics_for(conn, CHAT_ID)["data"]["closed"] == 1


async def test_when_bot_cannot_post_into_closed_topics_they_are_reopened(conn, app, clock):
    bot = FakeBot(closed_topics_accept_bot=False)

    report = await setup_forum(bot, conn, app, CHAT_ID, clock.now())

    assert report.ok and report.can_post_when_closed is False
    assert bot.closed == set()  # gazete çalışmaya devam eder, yalnızca salt okunur değildir
    assert not any(row["closed"] for row in topics_for(conn, CHAT_ID).values())
    assert sorted(report.reopened) == sorted([FRONT, *app.section_ids])


async def test_no_close_leaves_topics_open_and_skips_probe(conn, app, clock):
    bot = FakeBot()

    report = await setup_forum(bot, conn, app, CHAT_ID, clock.now(), close=False)

    assert report.ok and report.can_post_when_closed is None
    assert bot.count("close") == 0 and bot.count("send") == 0


async def test_plain_group_or_missing_right_is_explained_and_nothing_is_created(conn, app, clock):
    for bot in (FakeBot(is_forum=False), FakeBot(can_manage_topics=False)):
        report = await setup_forum(bot, conn, app, CHAT_ID, clock.now())
        assert not report.ok and report.problem and bot.count("create") == 0
    assert topics_for(conn, CHAT_ID) == {}


def test_wanted_topics_order(app):
    keys = [topic.key for topic in wanted_topics(app)]
    assert keys[0] == FRONT and keys[-2:] == [SHARED, CHAT] and keys[1:-2] == list(app.section_ids)
    assert [topic.key for topic in wanted_topics(app) if not topic.read_only] == [SHARED, CHAT]
