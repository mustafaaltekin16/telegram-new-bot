"""Botun dinlemesi: üyelerin paylaştığı linkler, yönetici komutları ve Telegram'dan kaynak yönetimi."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from newsbot import managed_sources, pipeline, scheduler, shares
from newsbot.clock import pacific_date
from newsbot.collect import FetchResult, RawItem
from newsbot.llm.client import BackendRateLimited
from newsbot.managed_sources import FeedInfo, SourceError, discover_feed, effective_sources
from newsbot.telegram.inbox import UPDATE_OFFSET_KEY, IncomingMessage, ReceiveError
from newsbot.telegram.topics import save_topic

CHAT = "-1001234567890"
ADMIN = 42
THREADS = {"front": 10, "ai_models": 11, "ai_dev": 12, "software": 13, "security": 14, "industry": 15, "chat": 16, "shared": 17}
ARTICLE = "Uzun bir makale metni; bot bunu okuyup özetleyecek. " * 5
LINK = "https://blog.example/yeni-arac"


def shared(update_id, text, *, user=7, name="Ayşe", thread=THREADS["shared"], chat=CHAT, is_bot=False, urls=None):
    found = tuple(word for word in text.split() if word.startswith("http")) if urls is None else tuple(urls)
    return IncomingMessage(
        update_id=update_id, chat_id=chat, chat_type="supergroup", message_id=500 + update_id, thread_id=thread,
        user_id=user, user_name=name, is_bot=is_bot, text=text, urls=found,
    )


def private(update_id, text, *, user=ADMIN):
    return IncomingMessage(
        update_id=update_id, chat_id=str(user), chat_type="private", message_id=update_id, thread_id=None,
        user_id=user, user_name="Yönetici", is_bot=False, text=text,
    )


@pytest.fixture
def forum(conn, clock):
    for key, thread_id in THREADS.items():
        save_topic(conn, CHAT, key, thread_id, key, clock.now())
    return THREADS


@pytest.fixture
def listening(ctx, receiver, forum, monkeypatch):
    """Dinleyen bot: kaynaklar boş döner, paylaşılan her link okunabilir bir makaledir."""
    ctx.receiver = receiver

    async def no_items(source, state, http, now):
        return FetchResult(items=[])

    async def read(_http, url):
        return ARTICLE, "article"

    monkeypatch.setattr(pipeline, "fetch_source", no_items)
    monkeypatch.setattr(shares, "read_shared", read)
    return ctx


def replies(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM outbox WHERE kind = 'reply' ORDER BY id")]


def admin_texts(sender):
    return [message["text"] for message in sender.sent if message["chat_id"] == str(ADMIN)]


def share_rows(conn):
    return [dict(row) for row in conn.execute("SELECT * FROM shared_links ORDER BY id")]


async def ask(ctx, receiver, sender, text, update_id=1):
    """Yöneticinin özelden yazdığı komutu işler ve botun yanıtını döner."""
    before = len(admin_texts(sender))
    receiver.batches.append(([private(update_id, text)], update_id + 1))
    await pipeline.tick(ctx)
    return "\n".join(admin_texts(sender)[before:])


# --- üyelerin paylaştığı linkler ----------------------------------------------


async def test_shared_link_gets_a_silent_reply_under_the_members_message(listening, receiver, backend, sender, conn):
    receiver.batches = [([shared(1, f"şuna bakın {LINK}")], 2)]

    summary = await pipeline.tick(listening)

    assert summary["shares_received"] == 1 and summary["shares_commented"] == 1
    (reply,) = [message for message in sender.sent if message["reply_to"] is not None]
    assert reply["reply_to"] == 501 and reply["thread_id"] == THREADS["shared"] and reply["silent"] is True
    assert ("<b>Paylaşılan haberin başlığı</b>" in reply["text"])
    assert "<b>Yorum:</b>" in reply["text"] and "blog.example" in reply["text"]
    (row,) = share_rows(conn)
    assert row["status"] == "commented" and row["note"] == "şuna bakın" and row["user_name"] == "Ayşe"
    # Modele üyenin notu ve sayfanın metni gider.
    payload = next(payload for name, payload in backend.calls if name == "ShareComment")
    assert payload["member_note"] == "şuna bakın" and payload["content"].startswith("Uzun bir makale")


async def test_only_member_links_in_the_shared_topic_are_picked_up(listening, receiver, backend, conn):
    receiver.batches = [(
        [
            shared(1, f"sohbette link {LINK}", thread=THREADS["chat"]),
            shared(2, f"başka grup {LINK}", chat="-100999"),
            shared(3, f"bot mesajı {LINK}", is_bot=True),
            shared(4, "link yok, sadece yorum"),
            shared(5, "ftp linki", urls=["ftp://example.com/x"]),
        ],
        6,
    )]

    summary = await pipeline.tick(listening)

    assert "shares_received" not in summary and share_rows(conn) == [] and backend.count("ShareComment") == 0


async def test_same_update_is_not_processed_twice(listening, receiver, backend, conn):
    message = shared(1, f"bir kez {LINK}")
    receiver.batches = [([message], 2), ([message], 2)]  # Telegram aynı güncellemeyi yeniden verirse

    await pipeline.tick(listening)
    await pipeline.tick(listening)

    assert len(share_rows(conn)) == 1 and len(replies(conn)) == 1 and backend.count("ShareComment") == 1
    assert receiver.offsets == [None, 2] and conn.execute(
        "SELECT value FROM kv WHERE key = ?", (UPDATE_OFFSET_KEY,)
    ).fetchone()[0] == "2"


async def test_link_to_a_story_already_in_the_paper_points_to_its_post(listening, receiver, backend, sender, clock, conn, monkeypatch):
    backend.triage_script = {"Orion 5 released": {"event_type": "major_release", "section": "ai_models", "importance": 10}}
    news = RawItem(
        external_id="o1", url="https://lab.example/orion-5", title="Orion 5 released", snippet="snippet",
        published_at=clock.now() - timedelta(minutes=5),
    )

    async def feed(source, state, http, now):
        return FetchResult(items=[news] if source.id == "official" else [])

    async def no_article(_http, _url):
        return None

    monkeypatch.setattr(pipeline, "fetch_source", feed)
    monkeypatch.setattr("newsbot.llm.writer.fetch_article_text", no_article)
    await pipeline.tick(listening)
    assert conn.execute("SELECT status FROM stories").fetchone()[0] == "posted"

    clock.advance(minutes=1)
    receiver.batches = [([shared(1, "https://www.lab.example/orion-5/?utm_source=x")], 2)]
    summary = await pipeline.tick(listening)

    assert summary["shares_commented"] == 1 and backend.count("ShareComment") == 0  # model çağrılmaz
    (reply,) = replies(conn)
    assert "Bu haber gazetede paylaşıldı:" in reply["text_html"]
    assert f'href="https://t.me/c/1234567890/{THREADS["ai_models"]}/1"' in reply["text_html"]
    assert share_rows(conn)[0]["status"] == "known"


async def test_unreadable_link_gets_a_notice_without_calling_the_model(listening, receiver, backend, conn, monkeypatch):
    async def unreadable(_http, _url):
        return "", "article"

    monkeypatch.setattr(shares, "read_shared", unreadable)
    receiver.batches = [([shared(1, LINK)], 2)]

    summary = await pipeline.tick(listening)

    assert summary["shares_skipped"] == 1 and backend.count("ShareComment") == 0
    assert "okuyamadım" in replies(conn)[0]["text_html"] and share_rows(conn)[0]["status"] == "unreadable"


async def test_members_own_text_is_used_when_the_link_cannot_be_read(listening, receiver, backend, conn, monkeypatch):
    async def unreadable(_http, _url):
        return "", "post"

    monkeypatch.setattr(shares, "read_shared", unreadable)
    note = "Yeni sürümde context window iki katına çıkmış ve fiyat yarıya inmiş. " * 4
    receiver.batches = [([shared(1, f"{note} https://x.com/someone/status/1", urls=["https://x.com/someone/status/1"])], 2)]

    await pipeline.tick(listening)

    payload = next(payload for name, payload in backend.calls if name == "ShareComment")
    assert payload["content"].startswith("Yeni sürümde") and share_rows(conn)[0]["status"] == "commented"


async def test_daily_limit_per_member(listening, receiver, backend, conn):
    listening.app.scoring.share_daily_cap_per_user = 1
    receiver.batches = [(
        [shared(1, f"{LINK}/1"), shared(2, f"{LINK}/2"), shared(3, f"{LINK}/3", user=8, name="Can")],
        4,
    )]

    await pipeline.tick(listening)

    assert [row["status"] for row in share_rows(conn)] == ["commented", "limit", "commented"]
    assert backend.count("ShareComment") == 2 and "en fazla 1" in replies(conn)[1]["text_html"]


async def test_share_waits_for_the_model_and_expires_quietly(listening, receiver, backend, clock, conn):
    backend.fail_with = BackendRateLimited()
    receiver.batches = [([shared(1, LINK)], 2)]

    await pipeline.tick(listening)
    assert share_rows(conn)[0]["status"] == "pending" and replies(conn) == []

    # Model geri gelince yorumlanır.
    backend.fail_with = None
    clock.advance(hours=2)
    await pipeline.tick(listening)
    assert share_rows(conn)[0]["status"] == "commented" and len(replies(conn)) == 1

    # Çok geç kalan paylaşım yanıtsız kapanır.
    backend.fail_with = BackendRateLimited()
    receiver.batches = [([shared(2, f"{LINK}/gec")], 3)]
    await pipeline.tick(listening)
    clock.advance(hours=7)
    await pipeline.tick(listening)
    assert share_rows(conn)[1]["status"] == "expired" and len(replies(conn)) == 1


async def test_ungrounded_comment_is_dropped_and_model_links_are_removed(listening, receiver, backend, conn):
    backend.share = {
        "tr_summary": "Ayrıntı için https://evil.example/x adresine gidin. İkinci cümle.",
        "tr_comment": "Kaynakta olmayan bir yorum.", "caveat": "İddia doğrulanmadı.", "grounded": False,
    }
    receiver.batches = [([shared(1, LINK)], 2)]

    await pipeline.tick(listening)

    text = replies(conn)[0]["text_html"]
    assert "evil.example" not in text and "Yorum:" not in text and "Dikkat: İddia doğrulanmadı." in text


async def test_turkish_without_its_letters_is_retried_once(listening, receiver, backend, clock, conn):
    flat = {
        "tr_summary": "Yazar yeni surumde gelen ozellikleri anlatiyor ve gecis icin oneriler veriyor. " * 2,
        "tr_comment": "Gelistiriciler icin faydali bir yazi.",
    }
    backend.share = flat
    receiver.batches = [([shared(1, LINK)], 2)]

    await pipeline.tick(listening)
    assert share_rows(conn)[0]["status"] == "pending" and replies(conn) == []

    # İkinci denemede de aynıysa yanıt yine de gider: düz yazılmış özet, yanıtsız kalmaktan iyidir.
    clock.advance(minutes=1)
    await pipeline.tick(listening)
    assert share_rows(conn)[0]["status"] == "commented" and backend.count("ShareComment") == 2


async def test_share_cannot_spend_the_writer_reserve(listening, receiver, backend, clock, conn):
    conn.execute(
        "INSERT INTO llm_usage (pacific_date, model, purpose, requests) VALUES (?, 'test-model', 'triage', 45)",
        (pacific_date(clock.now()),),
    )
    receiver.batches = [([shared(1, LINK)], 2)]

    await pipeline.tick(listening)

    assert backend.count("ShareComment") == 0 and share_rows(conn)[0]["status"] == "pending"


async def test_commented_shares_are_listed_once_in_the_daily_recap(listening, receiver, sender, clock, conn):
    await pipeline.tick(listening)  # bugünün (boş) özeti kapanır
    receiver.batches = [([shared(1, f"bakın {LINK}")], 2)]
    await pipeline.tick(listening)

    clock.advance(hours=24)
    summary = await pipeline.tick(listening)

    assert summary["digest"] == "ready"
    digest = sender.sent[-1]
    assert digest["thread_id"] == THREADS["front"] and "<b>🔗 Üyelerden</b>" in digest["text"]
    assert f'<a href="https://t.me/c/1234567890/{THREADS["shared"]}/501">Paylaşılan haberin başlığı</a> — Ayşe' in digest["text"]
    assert "Öne çıkanlar" not in digest["text"]  # haber yokken başlık vaat etmez
    assert share_rows(conn)[0]["digest_date"] is not None

    clock.advance(hours=24)
    assert (await pipeline.tick(listening))["digest"] == "empty"


async def test_x_post_is_read_through_the_public_embed_service():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "publish.twitter.com" and request.url.params["url"] == "https://x.com/dev/status/9"
        return httpx.Response(200, json={"author_name": "Dev", "html": "<blockquote><p>New model <b>out</b> today</p></blockquote>"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        assert await shares.read_shared(http, "https://x.com/dev/status/9") == ("Dev: New model out today", "post")

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(404))) as http:
        assert await shares.read_shared(http, "https://twitter.com/dev/status/9") == ("", "post")


# --- dinleme altyapısı --------------------------------------------------------


async def test_a_failing_message_does_not_block_the_ones_after_it(listening, receiver, conn, monkeypatch):
    real = pipeline.record_share

    def flaky(conn, message, now):
        if message.update_id == 1:
            raise RuntimeError("boom")
        return real(conn, message, now)

    monkeypatch.setattr(pipeline, "record_share", flaky)
    receiver.batches = [([shared(1, f"{LINK}/1"), shared(2, f"{LINK}/2")], 3)]

    summary = await pipeline.tick(listening)

    assert summary["shares_received"] == 1 and [row["message_id"] for row in share_rows(conn)] == [502]
    assert "failed_stages" not in summary


async def test_receive_failures_do_not_stop_the_tick_and_alert_the_admin_once(listening, receiver, sender, conn):
    receiver.batches = [ReceiveError("TelegramConflictError")] * 5 + [([], None)]

    for _ in range(5):
        summary = await pipeline.tick(listening)
        assert summary["inbox"] == "unavailable" and "failed_stages" not in summary
    assert len([text for text in admin_texts(sender) if "okuyamıyor" in text]) == 1

    await pipeline.tick(listening)
    assert listening.inbox_failures == 0


async def test_idle_answers_messages_between_ticks(ctx, receiver, sender, forum):
    ctx.receiver = receiver
    stop = asyncio.Event()
    receiver.batches = [([private(1, "/yardim")], 2)]
    real = receiver.get_updates

    async def get_updates(offset, timeout):
        if not receiver.batches:
            stop.set()  # betik bitti: bekleme sona ersin
        return await real(offset, timeout)

    receiver.get_updates = get_updates

    await asyncio.wait_for(scheduler.idle(ctx, stop, 30), timeout=5)

    assert "Yönetim komutları" in admin_texts(sender)[0] and receiver.offsets == [None, 2]


async def test_idle_stops_waiting_as_soon_as_shutdown_is_requested(ctx, receiver):
    ctx.receiver = receiver
    stop = asyncio.Event()
    cancelled = asyncio.Event()

    async def never(offset, timeout):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    receiver.get_updates = never
    waiting = asyncio.ensure_future(scheduler.idle(ctx, stop, 60))
    await asyncio.sleep(0.05)
    stop.set()

    await asyncio.wait_for(waiting, timeout=2)
    assert cancelled.is_set()


# --- yönetici komutları -------------------------------------------------------


async def test_only_the_admin_in_private_chat_gets_answers(listening, receiver, sender, conn):
    receiver.batches = [(
        [
            private(1, "/kaynaklar", user=999),  # yönetici olmayan biri
            shared(2, "/kaynaklar", user=ADMIN, thread=THREADS["chat"]),  # yönetici ama grupta
            private(3, "merhaba", user=999),  # komut bile değil
        ],
        4,
    )]

    summary = await pipeline.tick(listening)

    assert "commands_handled" not in summary and sender.sent == []
    assert conn.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0


async def test_admin_lists_sources_and_sees_status(listening, receiver, sender):
    text = await ask(listening, receiver, sender, "/kaynaklar")
    assert "<b>Kaynaklar</b> — 4 açık, 0 kapalı" in text
    assert "✅ <code>official</code> — Lab Blog" in text and "<code>hn</code>" in text

    status = await ask(listening, receiver, sender, "/durum", update_id=2)
    assert "Kaynaklar: 4 açık" in status and "LLM bugün: 0 / " in status

    assert "/kaynak_ekle" in await ask(listening, receiver, sender, "/yardim", update_id=3)
    assert "tanımıyorum" in await ask(listening, receiver, sender, "/olmayan", update_id=4)


async def test_admin_pauses_and_resumes_a_source(listening, receiver, sender, conn):
    text = await ask(listening, receiver, sender, "/kaynak_kapat blog")
    assert "Some Blog" in text and "durduruldu" in text
    assert "blog" not in [source.id for source in pipeline.due_sources(listening, force=True)]
    assert "⏸ <code>blog</code>" in await ask(listening, receiver, sender, "/kaynaklar", update_id=2)

    # Ayar veritabanındadır: süreç yeniden başlasa da geçerli kalır.
    restarted = effective_sources(listening.base_sources, conn)
    assert next(source for source in restarted if source.id == "blog").enabled is False

    assert "açıldı" in await ask(listening, receiver, sender, "/kaynak_ac blog", update_id=3)
    assert "blog" in [source.id for source in pipeline.due_sources(listening, force=True)]

    assert "kaynak yok" in await ask(listening, receiver, sender, "/kaynak_kapat yok_boyle", update_id=4)
    assert "Kullanım" in await ask(listening, receiver, sender, "/kaynak_kapat", update_id=5)


async def test_admin_adds_and_removes_a_source_from_telegram(listening, receiver, sender, conn, monkeypatch):
    async def found(_http, url):
        assert url == "newsite.example"
        return FeedInfo(url="https://newsite.example/feed.xml", title="New <Site>", recent_titles=["İlk başlık", "İkinci"])

    monkeypatch.setattr("newsbot.admin_commands.discover_feed", found)

    text = await ask(listening, receiver, sender, "/kaynak_ekle newsite.example software")

    assert "✅ Eklendi: <b>New &lt;Site&gt;</b> (<code>tg_newsite_example</code>)" in text and "• İlk başlık" in text
    added = listening.app.source("tg_newsite_example")
    assert (added.url, added.section_hint, added.tier, added.max_score) == ("https://newsite.example/feed.xml", "software", 2, 7)
    assert added in pipeline.due_sources(listening, force=True)
    assert "<code>tg_newsite_example</code> — New &lt;Site&gt; ➕" in await ask(listening, receiver, sender, "/kaynaklar", update_id=2)
    assert [source.id for source in effective_sources(listening.base_sources, conn)][-1] == "tg_newsite_example"

    # Aynı feed ikinci kez eklenmez; bilinmeyen bölüm reddedilir.
    assert "zaten" in await ask(listening, receiver, sender, "/kaynak_ekle newsite.example", update_id=3)
    assert "diye bir bölüm yok" in await ask(listening, receiver, sender, "/kaynak_ekle newsite.example spor", update_id=4)

    # Dosyadaki kaynak silinemez, Telegram'dan eklenen silinir.
    assert "silinemez" in await ask(listening, receiver, sender, "/kaynak_sil official", update_id=5)
    assert "silindi" in await ask(listening, receiver, sender, "/kaynak_sil tg_newsite_example", update_id=6)
    assert listening.app.source("tg_newsite_example") is None and len(listening.app.sources) == 4


async def test_feed_that_cannot_be_found_is_reported_to_the_admin(listening, receiver, sender, monkeypatch):
    async def missing(_http, _url):
        raise SourceError("Bu adreste bir RSS/Atom feed'i bulamadım.")

    monkeypatch.setattr("newsbot.admin_commands.discover_feed", missing)

    text = await ask(listening, receiver, sender, "/kaynak_ekle https://nofeed.example")

    assert text.startswith("⚠️ Bu adreste") and len(listening.app.sources) == 4


# --- feed keşfi ---------------------------------------------------------------

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Example Blog</title>
<item><title>First post</title><link>https://site.example/1</link></item>
<item><title>Second post</title><link>https://site.example/2</link></item></channel></rss>"""
PAGE = b'<html><head><link rel="alternate" type="application/rss+xml" href="/feed.xml"></head><body>Hi</body></html>'


@pytest.fixture
def public(monkeypatch):
    async def is_public(url):
        return "internal" not in url

    monkeypatch.setattr(managed_sources, "is_public_http_url", is_public)


async def test_discover_feed_accepts_a_feed_or_finds_it_on_the_page(public):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/feed.xml":
            return httpx.Response(200, content=RSS)
        if request.url.path == "/":
            return httpx.Response(200, content=PAGE)
        return httpx.Response(200, content=b"<html><body>no feed here</body></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        direct = await discover_feed(http, "https://site.example/feed.xml")
        assert (direct.url, direct.title, direct.recent_titles) == (
            "https://site.example/feed.xml", "Example Blog", ["First post", "Second post"],
        )
        assert (await discover_feed(http, "site.example/")).url == "https://site.example/feed.xml"
        with pytest.raises(SourceError, match="bulamadım"):
            await discover_feed(http, "https://site.example/about")


async def test_discover_feed_rejects_internal_addresses_and_fetch_errors(public):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(SourceError, match="genel ağda değil"):
            await discover_feed(http, "http://internal.example/feed")
        assert calls == []  # denetimden geçmeyen adrese istek atılmaz
        with pytest.raises(SourceError, match="çekilemedi"):
            await discover_feed(http, "https://down.example/feed")


def test_broken_managed_source_definition_is_ignored(app, conn, clock):
    conn.execute(
        "INSERT INTO source_settings (source_id, enabled, config_json, updated_at) VALUES ('tg_bad', 1, ?, ?)",
        (json.dumps({"id": "tg_bad"}), pipeline.to_iso(clock.now())),
    )

    assert [source.id for source in effective_sources(app.sources, conn)] == [source.id for source in app.sources]
