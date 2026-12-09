from datetime import timedelta

from conftest import no_sleep

from newsbot.clock import from_iso, to_iso
from newsbot.db import kv_get
from newsbot.telegram.format import channel_message_url
from newsbot.telegram.sender import (
    MAX_SENDS_PER_DRAIN,
    PAUSED_UNTIL_KEY,
    SendAmbiguousError,
    SendBadRequest,
    SendForbidden,
    SendRetryAfter,
    SendTemporaryError,
    drain_outbox,
    is_access_error,
    recover_interrupted,
)
from newsbot.telegram.topics import CHAT, FRONT, save_topic, thread_for, topic_missing


def enqueue(conn, clock, key, *, kind="digest", chat_id="-100123", text="<b>merhaba</b>", thread_id=None, not_before=None):
    conn.execute(
        "INSERT INTO outbox (dedup_key, kind, chat_id, thread_id, text_html, silent, state, not_before, created_at) "
        "VALUES (?, ?, ?, ?, ?, 0, 'pending', ?, ?)",
        (key, kind, chat_id, thread_id, text, not_before, to_iso(clock.now())),
    )


async def drain(conn, sender, clock, app):
    return await drain_outbox(conn, sender, clock, admin_ids=[42], tz=app.scoring.tz, sleep=no_sleep)


def state(conn, key):
    return conn.execute("SELECT state FROM outbox WHERE dedup_key = ?", (key,)).fetchone()["state"]


async def test_sends_pending_rows_in_order_once(conn, clock, sender, app):
    enqueue(conn, clock, "digest:d:1", text="bir")
    enqueue(conn, clock, "digest:d:2", text="iki")

    stats = await drain(conn, sender, clock, app)
    again = await drain(conn, sender, clock, app)

    assert stats.sent == 2 and again.sent == 0
    assert [message["text"] for message in sender.sent] == ["bir", "iki"]
    row = conn.execute("SELECT tg_message_id, sent_at FROM outbox WHERE dedup_key = 'digest:d:1'").fetchone()
    assert row["tg_message_id"] == 1 and row["sent_at"]


async def test_flood_control_delays_and_keeps_order(conn, clock, sender, app):
    enqueue(conn, clock, "digest:d:1")
    enqueue(conn, clock, "digest:d:2")
    sender.errors = [SendRetryAfter(30)]

    stats = await drain(conn, sender, clock, app)

    assert stats.retry_later == 1 and sender.sent == []  # ikinci parça birinciyi beklemeli
    not_before = conn.execute("SELECT not_before FROM outbox WHERE dedup_key = 'digest:d:1'").fetchone()[0]
    assert from_iso(not_before) == clock.now() + timedelta(seconds=31)

    assert (await drain(conn, sender, clock, app)).sent == 0  # süre dolmadan gönderilmez
    clock.advance(seconds=32)
    assert (await drain(conn, sender, clock, app)).sent == 2


async def test_rejected_html_is_resent_as_plain_text(conn, clock, sender, app):
    enqueue(conn, clock, "instant:1", kind="instant", text="<b>A &amp; B</b>")
    sender.errors = [SendBadRequest("can't parse entities")]

    await drain(conn, sender, clock, app)

    assert sender.sent[0]["text"] == "A & B" and sender.sent[0]["html"] is False
    assert state(conn, "instant:1") == "sent"


async def test_ambiguous_failure_is_never_resent(conn, clock, sender, app):
    enqueue(conn, clock, "instant:1", kind="instant")
    sender.errors = [SendAmbiguousError("TimeoutError")]

    stats = await drain(conn, sender, clock, app)
    clock.advance(hours=2)
    await drain(conn, sender, clock, app)

    assert stats.unknown == 1 and state(conn, "instant:1") == "unknown"
    assert [message for message in sender.sent if message["chat_id"] == "-100123"] == []


async def test_temporary_error_retries_with_backoff(conn, clock, sender, app):
    enqueue(conn, clock, "instant:1", kind="instant")
    sender.errors = [SendTemporaryError("bad gateway")]

    await drain(conn, sender, clock, app)
    assert state(conn, "instant:1") == "pending"
    clock.advance(minutes=2)
    assert (await drain(conn, sender, clock, app)).sent == 1


async def test_forbidden_channel_pauses_sending(conn, clock, sender, app):
    enqueue(conn, clock, "instant:1", kind="instant")
    sender.errors = [SendForbidden("bot is not a member")]

    await drain(conn, sender, clock, app)

    assert kv_get(conn, PAUSED_UNTIL_KEY) is not None
    assert state(conn, "instant:1") == "pending"
    enqueue(conn, clock, "instant:2", kind="instant")
    await drain(conn, sender, clock, app)
    # Duraklatma sürerken sohbete hiçbir şey gitmez; yönetici uyarısı ise ulaşır.
    assert [message["chat_id"] for message in sender.sent] == ["42"]
    assert state(conn, "instant:2") == "pending"


async def test_forbidden_admin_dm_does_not_pause_channel(conn, clock, sender, app):
    enqueue(conn, clock, "admin:x:42:2026-12-08", kind="admin", chat_id="42")
    enqueue(conn, clock, "instant:1", kind="instant")
    sender.errors = [SendForbidden("bot can't initiate conversation")]

    stats = await drain(conn, sender, clock, app)

    assert kv_get(conn, PAUSED_UNTIL_KEY) is None
    assert state(conn, "admin:x:42:2026-12-08") == "failed"
    assert stats.sent == 1 and state(conn, "instant:1") == "sent"


async def test_rows_interrupted_mid_send_become_unknown(conn, clock, sender, app):
    enqueue(conn, clock, "instant:1", kind="instant")
    conn.execute("UPDATE outbox SET state = 'sending'")  # süreç gönderim sırasında çöktü

    assert recover_interrupted(conn) == 1
    await drain(conn, sender, clock, app)

    assert state(conn, "instant:1") == "unknown" and sender.sent == []


# --- konular (topics) --------------------------------------------------------


async def test_thread_id_reaches_sender_also_on_plain_text_fallback(conn, clock, sender, app):
    enqueue(conn, clock, "post:1", kind="post", thread_id=77, text="<b>A</b>")
    enqueue(conn, clock, "post:2", kind="post", thread_id=78, text="<b>B</b>")
    sender.errors = [SendBadRequest("can't parse entities")]

    await drain(conn, sender, clock, app)

    assert [(message["text"], message["thread_id"], message["html"]) for message in sender.sent] == [
        ("A", 77, False), ("<b>B</b>", 78, True),
    ]


async def test_closed_or_deleted_topic_keeps_message_queued_and_alerts_admin(conn, clock, sender, app):
    enqueue(conn, clock, "post:1", kind="post", thread_id=77)
    sender.errors = [SendForbidden("Bad Request: TOPIC_CLOSED")]

    await drain(conn, sender, clock, app)
    await drain(conn, sender, clock, app)

    assert state(conn, "post:1") == "pending"  # düşmedi; konu düzelince gider
    assert [message["chat_id"] for message in sender.sent] == ["42"]
    clock.advance(minutes=61)
    assert (await drain(conn, sender, clock, app)).sent == 1 and sender.sent[-1]["thread_id"] == 77


def test_topic_and_rights_errors_are_not_treated_as_formatting_errors():
    for message in (
        "Bad Request: message thread not found",
        "Bad Request: TOPIC_CLOSED",
        "Bad Request: TOPIC_DELETED",
        "Bad Request: not enough rights to send text messages to the chat",
        "Bad Request: CHAT_WRITE_FORBIDDEN",
    ):
        assert is_access_error(message), message
    assert not is_access_error("Bad Request: can't parse entities: Unsupported start tag")
    assert not is_access_error("Bad Request: message is too long")


async def test_flood_control_stops_the_whole_drain(conn, clock, sender, app):
    enqueue(conn, clock, "post:1", kind="post")
    enqueue(conn, clock, "post:2", kind="post")
    sender.errors = [SendRetryAfter(20)]

    stats = await drain(conn, sender, clock, app)

    assert stats.retry_later == 1 and sender.sent == []  # ikinci mesaj denenmedi
    clock.advance(seconds=22)
    assert (await drain(conn, sender, clock, app)).sent == 2


async def test_waiting_rows_do_not_starve_ready_ones_and_drain_is_capped(conn, clock, sender, app):
    later = to_iso(clock.now() + timedelta(hours=1))
    for index in range(30):
        enqueue(conn, clock, f"post:wait{index}", kind="post", not_before=later)
    for index in range(MAX_SENDS_PER_DRAIN + 3):
        enqueue(conn, clock, f"post:ready{index}", kind="post", text=f"hazır {index}")

    stats = await drain(conn, sender, clock, app)

    assert stats.sent == MAX_SENDS_PER_DRAIN
    assert sender.sent[0]["text"] == "hazır 0"
    assert (await drain(conn, sender, clock, app)).sent == 3


async def test_priority_is_admin_then_headline_then_digest_then_posts(conn, clock, sender, app):
    enqueue(conn, clock, "post:1", kind="post", text="gönderi")
    enqueue(conn, clock, "digest:d:1", kind="digest", text="özet")
    enqueue(conn, clock, "headline:1", kind="headline", text="manşet")
    enqueue(conn, clock, "admin:x:42:d", kind="admin", chat_id="42", text="uyarı")

    await drain(conn, sender, clock, app)

    assert [message["text"] for message in sender.sent] == ["uyarı", "manşet", "özet", "gönderi"]


def test_message_url_includes_thread():
    assert channel_message_url("-1001234567890", 7, 55) == "https://t.me/c/1234567890/55/7"
    assert channel_message_url("@grup", 7, 55) == "https://t.me/grup/55/7"
    assert channel_message_url("-1001234567890", 7, None) == "https://t.me/c/1234567890/7"


def test_thread_lookup_falls_back_to_front_and_is_scoped_to_chat(conn, clock):
    assert thread_for(conn, "-100111", "security") is None  # konu yok: düz akış
    assert not topic_missing(conn, "-100111", "security")

    save_topic(conn, "-100111", FRONT, 2, "Manşet", clock.now())
    save_topic(conn, "-100111", "ai_dev", 5, "AI", clock.now())

    assert thread_for(conn, "-100111", "ai_dev") == 5
    assert thread_for(conn, "-100111", "security") == 2 and topic_missing(conn, "-100111", "security")
    assert thread_for(conn, "-100111", CHAT) == 2
    # Başka sohbete geçince eski kimlikler kullanılmaz.
    assert thread_for(conn, "-100222", "ai_dev") is None


async def test_row_sent_by_another_process_is_not_sent_again(conn, clock, sender, app):
    """Liste okunduktan sonra başka bir süreç satırı gönderdiyse ikinci kez gönderilmez."""
    enqueue(conn, clock, "post:1", kind="post", text="bir")
    enqueue(conn, clock, "post:2", kind="post", text="iki")

    class RacingSender:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, chat_id, text, **_options):
            # İlk mesaj giderken "öteki süreç" ikinci satırı göndermiş olsun.
            conn.execute("UPDATE outbox SET state = 'sent', tg_message_id = 99 WHERE dedup_key = 'post:2'")
            self.sent.append(text)
            return len(self.sent)

    racing = RacingSender()
    stats = await drain(conn, racing, clock, app)

    assert racing.sent == ["bir"] and stats.sent == 1 and stats.failed == 0
    row = conn.execute("SELECT state, tg_message_id, attempts FROM outbox WHERE dedup_key = 'post:2'").fetchone()
    assert (row["state"], row["tg_message_id"], row["attempts"]) == ("sent", 99, 0)
