"""Uçtan uca tekrar oynatma: sahte kaynaklar, sahte LLM ve elle ilerletilen saatle birkaç günlük akış."""

from datetime import datetime, timedelta, timezone

import pytest

from newsbot import pipeline
from newsbot.collect import FetchError, FetchResult, RawItem
from newsbot.llm.client import BackendRateLimited
from newsbot.telegram.sender import SendAmbiguousError, recover_interrupted
from newsbot.telegram.topics import save_topic

FLAGSHIP = "Introducing Orion 5 flagship model"
CACHING = "Notes on prompt caching latency"
CHAT = "-1001234567890"
THREADS = {"front": 10, "ai_models": 11, "ai_dev": 12, "software": 13, "security": 14, "industry": 15, "chat": 16}
MAJOR = {"event_type": "major_release", "section": "ai_models", "importance": 10}


class FakeFeeds:
    def __init__(self) -> None:
        self.items: dict[str, list[RawItem]] = {}
        self.failing: set[str] = set()

    def add(self, source_id: str, item: RawItem) -> None:
        self.items.setdefault(source_id, []).append(item)

    async def fetch(self, source, state, http, now):
        if source.id in self.failing:
            raise FetchError("HTTP 503")
        return FetchResult(items=list(self.items.get(source.id, [])))


@pytest.fixture
def feeds(monkeypatch) -> FakeFeeds:
    fake = FakeFeeds()
    monkeypatch.setattr(pipeline, "fetch_source", fake.fetch)

    async def no_article(_http, _url):
        return None

    monkeypatch.setattr("newsbot.llm.writer.fetch_article_text", no_article)
    return fake


def item(ext_id, title, url, clock, **kwargs):
    return RawItem(
        external_id=ext_id, url=url, title=title, snippet=f"{title} snippet",
        published_at=clock.now() - timedelta(minutes=5), **kwargs,
    )


@pytest.fixture
def forum(conn, clock) -> dict[str, int]:
    """Sohbeti konulu grup yapar: Manşet, bölümler ve Sohbet konuları kayıtlıdır."""
    for key, thread_id in THREADS.items():
        save_topic(conn, CHAT, key, thread_id, key, clock.now())
    return THREADS


def outbox(conn):
    return [dict(row) for row in conn.execute("SELECT dedup_key, kind, state, silent, text_html FROM outbox ORDER BY id")]


def keys(conn, kind=None):
    rows = conn.execute("SELECT dedup_key, kind FROM outbox ORDER BY id")
    return [row["dedup_key"] for row in rows if kind is None or row["kind"] == kind]


def channel_messages(sender):
    return [message for message in sender.sent if message["chat_id"] == CHAT]


def story(conn, title):
    return conn.execute("SELECT * FROM stories WHERE title_en = ?", (title,)).fetchone()


def set_local_time(clock, day, hour, minute=0):
    """İstanbul saatine göre (UTC+3) saati ayarlar."""
    clock.set(datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc) - timedelta(hours=3))


async def test_full_flow_post_headline_then_recap_without_duplicates(ctx, feeds, backend, sender, clock, conn, forum):
    backend.triage_script = {
        FLAGSHIP: MAJOR,
        CACHING: {"event_type": "tutorial_or_analysis", "section": "ai_dev", "importance": 6, "tags": ["claude", "x"]},
    }

    # 1. gün 10:00 — ilk çalıştırma: kaynaklarda haber yok, özet boş geçilir.
    summary = await pipeline.tick(ctx)
    assert summary["digest"] == "empty" and outbox(conn) == []

    # 14:00 — resmi kaynakta büyük duyuru: önce kendi bölümüne sessiz bir gönderi olarak düşer.
    set_local_time(clock, 8, 14)
    feeds.add("official", item("o1", FLAGSHIP, "https://lab.example/orion-5", clock))
    summary = await pipeline.tick(ctx)

    (post,) = channel_messages(sender)
    assert post["thread_id"] == forum["ai_models"] and post["silent"] is True and post["preview_url"] is None
    assert (f"<b>TR {FLAGSHIP}</b>" in post["text"])
    assert "<blockquote expandable>" in post["text"] and "• Birinci ayrıntı" in post["text"]
    assert '<a href="https://lab.example/orion-5">lab.example</a>' in post["text"]
    assert summary["posts_queued"] == 1 and "headlines_queued" not in summary
    assert story(conn, FLAGSHIP)["status"] == "posted"

    # Sonraki döngü — gönderinin mesaj kimliği oluştu: Manşet'e bildirimli duyuru, gönderiye linkli.
    clock.advance(minutes=1)
    summary = await pipeline.tick(ctx)
    headline = channel_messages(sender)[-1]
    assert summary["headlines_queued"] == 1 and len(channel_messages(sender)) == 2
    assert headline["thread_id"] == forum["front"] and headline["silent"] is False
    assert headline["preview_url"] == "https://lab.example/orion-5"
    assert ("<b>ÖNEMLİ · Modeller ve Araştırma</b>" in headline["text"])
    assert f"<b>TR {FLAGSHIP}</b>" in headline["text"]
    assert '<a href="https://t.me/c/1234567890/11/1">Habere git</a>' in headline["text"]
    assert keys(conn) == ["post:1", "headline:1"]

    # Aynı döngü tekrar çalışınca hiçbir şey değişmez.
    before = outbox(conn)
    clock.advance(minutes=1)
    assert await pipeline.tick(ctx) == {}
    assert outbox(conn) == before and len(channel_messages(sender)) == 2

    # 17:00 — aynı haber HN'de (aynı URL); ayrıca başka bölüme düşecek bir yazı.
    set_local_time(clock, 8, 17)
    feeds.add("hn", item("900", "Orion 5", "https://www.lab.example/orion-5/?utm_source=hn", clock,
                         discussion_url="https://news.ycombinator.com/item?id=900", metrics={"points": 812}))
    feeds.add("blog", item("b1", CACHING, "https://blog.example/caching", clock))
    await pipeline.tick(ctx)
    clock.advance(minutes=50)  # tek haber için triage biriktirme süresi dolsun
    await pipeline.tick(ctx)

    assert conn.execute("SELECT status FROM items WHERE external_id = '900'").fetchone()["status"] == "url_dup"
    assert len(channel_messages(sender)) == 3  # duyuru yeniden paylaşılmadı; yalnızca yeni yazı geldi
    second = channel_messages(sender)[-1]
    assert second["thread_id"] == forum["ai_dev"] and second["silent"] is True
    assert (f"<b>TR {CACHING}</b>" in second["text"]) and second["text"].endswith("#claude")
    caching = story(conn, CACHING)
    assert caching["status"] == "posted" and caching["headline_at"] is None

    # 2. gün 09:05 — Günün Özeti: Manşet'te, her haber bölümündeki gönderisine linkli tek satır.
    set_local_time(clock, 9, 9, 5)
    summary = await pipeline.tick(ctx)

    assert summary["digest"] == "ready"
    digest = channel_messages(sender)[-1]
    assert digest["thread_id"] == forum["front"] and digest["silent"] is False and digest["preview_url"] is None
    assert ("<b>Günün Özeti · 9 Aralık 2026 Çarşamba</b>" in digest["text"])
    assert "3 haber tarandı, 2 tanesi paylaşıldı" in digest["text"]
    assert f'• <a href="https://t.me/c/1234567890/11/1">TR {FLAGSHIP}</a>' in digest["text"]
    assert f'• <a href="https://t.me/c/1234567890/12/3">TR {CACHING}</a>' in digest["text"]
    assert digest["text"].index("🧠 Modeller") < digest["text"].index("🤖 AI ile Geliştirme")
    assert "hakkında özet" not in digest["text"]  # özet haberi yeniden anlatmaz
    assert keys(conn) == ["post:1", "headline:1", "post:2", "digest:2026-12-09:1"]

    # Aynı gün içinde özet ikinci kez üretilmez; ertesi gün aynı haberler yeniden listelenmez.
    clock.advance(hours=3)
    await pipeline.tick(ctx)
    assert len(channel_messages(sender)) == 4
    set_local_time(clock, 10, 9, 5)
    summary = await pipeline.tick(ctx)
    assert summary["digest"] == "empty" and len(channel_messages(sender)) == 4


async def test_flat_chat_sends_important_post_with_notification_and_no_headline(ctx, feeds, backend, sender, clock, conn):
    """Konusu olmayan sohbet (kanal): ayrı duyuru olmaz, önemli haberin gönderisi bildirimli gider."""
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 14)
    feeds.add("official", item("o1", FLAGSHIP, "https://lab.example/orion-5", clock))
    backend.triage_script = {FLAGSHIP: MAJOR}

    await pipeline.tick(ctx)
    clock.advance(minutes=1)
    await pipeline.tick(ctx)

    (post,) = channel_messages(sender)
    assert post["thread_id"] is None and post["silent"] is False
    assert (f"<b>TR {FLAGSHIP}</b>" in post["text"])
    assert keys(conn) == ["post:1"]


async def test_first_run_does_not_flood_or_notify_old_news(ctx, feeds, backend, sender, clock, conn):
    for index in range(60):
        feeds.add("official", RawItem(
            external_id=f"old{index}", url=f"https://lab.example/old{index}", title=f"Archive post {index}{index}9",
            published_at=clock.now() - timedelta(days=3 + index),
        ))
    feeds.add("official", item("fresh", FLAGSHIP, "https://lab.example/orion-5", clock))
    backend.triage_script = {FLAGSHIP: MAJOR}

    summary = await pipeline.tick(ctx)

    # 60 eski haber paylaşılmaz; taze haber tek bir sessiz gönderi olur, bildirimli duyuru yapılmaz.
    (post,) = channel_messages(sender)
    assert post["silent"] is True and (f"<b>TR {FLAGSHIP}</b>" in post["text"])
    assert conn.execute("SELECT COUNT(*) FROM items WHERE status = 'bootstrap'").fetchone()[0] == 60
    assert story(conn, FLAGSHIP)["headline_at"] is None
    # Özet, gönderinin mesaj kimliğini bekler ve bir sonraki döngüde ona link vererek çıkar.
    assert summary["digest"] == "waiting_posts"
    clock.advance(minutes=1)
    summary = await pipeline.tick(ctx)
    assert summary["digest"] == "ready"
    digest = channel_messages(sender)[-1]
    assert ("<b>Günün Özeti" in digest["text"])
    assert f'<a href="https://t.me/c/1234567890/1">TR {FLAGSHIP}</a>' in digest["text"]
    assert keys(conn) == ["post:1", "digest:2026-12-08:1"]


async def test_writer_quota_holds_post_then_degrades_after_wait(ctx, feeds, backend, sender, clock, conn):
    await pipeline.tick(ctx)  # 1. gün: boş özet
    set_local_time(clock, 8, 15)
    feeds.add("blog", item("b1", CACHING, "https://blog.example/caching", clock))
    backend.triage_script = {CACHING: {"event_type": "tutorial_or_analysis", "section": "ai_dev", "importance": 7}}
    backend.fail_with, backend.fail_only = BackendRateLimited(), "WrittenBatch"  # yazar kota hatası alıyor
    await pipeline.tick(ctx)
    clock.advance(minutes=50)
    summary = await pipeline.tick(ctx)

    # Haber seçildi ama Türkçe metni yazılamadı: gönderi bekler, hiçbir şey düşmez.
    assert summary["writer_error"] == "LLMUnavailable" and "posts_queued" not in summary
    assert story(conn, CACHING)["status"] == "post_pending" and channel_messages(sender) == []

    # Kota bloke iken sonraki döngüler istek atmadan beklemeyi sürdürür.
    calls = len(backend.calls)
    for _ in range(6):
        clock.advance(minutes=1)
        summary = await pipeline.tick(ctx)
        assert summary["writer_error"] == "blocked_after_errors"
    assert len(backend.calls) == calls and channel_messages(sender) == []
    assert story(conn, CACHING)["write_attempts"] == 0  # kota hatası içerik hatası sayılmaz

    # Bekleme süresi (3 saat) doldu: gönderi kaynak dilindeki başlık ve linkle gider.
    clock.advance(minutes=180)
    summary = await pipeline.tick(ctx)
    (post,) = channel_messages(sender)
    assert summary["posts_queued"] == 1 and story(conn, CACHING)["status"] == "posted"
    assert (f"<b>{CACHING}</b>" in post["text"]) and "Özet üretilemedi" in post["text"]
    assert "https://blog.example/caching" in post["text"] and "<blockquote" not in post["text"]


async def test_important_story_is_not_held_for_hours_by_writer_quota(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 14)
    feeds.add("official", item("o1", FLAGSHIP, "https://lab.example/orion-5", clock))
    backend.triage_script = {FLAGSHIP: MAJOR}
    backend.fail_with, backend.fail_only = BackendRateLimited(), "WrittenBatch"

    await pipeline.tick(ctx)
    assert channel_messages(sender) == []  # ilk döngüde yazara bir şans daha verilir
    clock.advance(minutes=1)
    await pipeline.tick(ctx)
    clock.advance(minutes=1)
    await pipeline.tick(ctx)

    post, headline = channel_messages(sender)
    assert post["thread_id"] == forum["ai_models"] and (f"<b>{FLAGSHIP}</b>" in post["text"])
    assert headline["thread_id"] == forum["front"] and f"<b>{FLAGSHIP}</b>" in headline["text"]
    assert "https://t.me/c/1234567890/11/1" in headline["text"]


async def test_release_feed_is_rolled_up_once_a_day_and_never_headline(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)  # kaynaklar "görüldü" olur
    set_local_time(clock, 8, 16)
    for version in ("v3.1.4", "v3.1.5", "v3.1.6"):
        feeds.add("releases", item(version, version, f"https://github.com/lab/cli/releases/tag/{version}", clock,
                                   body_text=f"Notes for {version}"))
    rollup_title = "Lab CLI releases: v3.1.4 – v3.1.6"
    backend.triage_script = {rollup_title: {"event_type": "major_release", "section": "ai_dev", "importance": 10}}
    await pipeline.tick(ctx)
    assert conn.execute("SELECT COUNT(*) FROM items WHERE status = 'held_rollup'").fetchone()[0] == 3
    assert backend.count("TriageBatch") == 0  # tek tek LLM'e gitmez
    assert channel_messages(sender) == []

    set_local_time(clock, 9, 8, 5)  # toplama saati
    await pipeline.tick(ctx)
    clock.advance(minutes=1)
    await pipeline.tick(ctx)

    rollup = story(conn, rollup_title)
    assert rollup["final_score"] == 7 and rollup["status"] == "posted"  # kaynak tavanı; duyuru olamaz
    assert rollup["headline_at"] is None and keys(conn, "headline") == []
    (post,) = channel_messages(sender)
    assert post["thread_id"] == forum["ai_dev"] and post["silent"] is True
    assert "https://github.com/lab/cli/releases" in post["text"]


async def test_headline_daily_cap_and_cooldown(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 13)
    script = {}
    for index in range(4):
        title = f"Flagship launch Vega {index + 1}0{index}"
        feeds.add("official", item(f"v{index}", title, f"https://lab.example/vega{index}", clock))
        script[title] = MAJOR
    backend.triage_script = script

    await pipeline.tick(ctx)
    posts = channel_messages(sender)
    assert len(posts) == 4 and all(message["silent"] and message["thread_id"] == forum["ai_models"] for message in posts)

    clock.advance(minutes=1)
    await pipeline.tick(ctx)
    assert len(channel_messages(sender)) == 5  # ilk duyuru hemen, diğerleri bekleme süresiyle
    clock.advance(hours=2)
    await pipeline.tick(ctx)

    rows = conn.execute("SELECT status, headline_at FROM stories ORDER BY id").fetchall()
    assert [row["status"] for row in rows] == ["posted"] * 4
    assert sum(row["headline_at"] is not None for row in rows) == 3  # günde en fazla üç duyuru
    headlines = [message for message in channel_messages(sender) if message["thread_id"] == forum["front"]]
    assert len(headlines) == 3 and len(channel_messages(sender)) == 7
    # Aralarında en az 30 dakika bekleme olur.
    times = [row["not_before"] for row in conn.execute("SELECT not_before FROM outbox WHERE kind = 'headline' ORDER BY id")]
    assert times == sorted(times) and len(set(times)) == 3


async def test_headline_at_night_is_silent(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)
    set_local_time(clock, 9, 2)  # gece 02:00
    feeds.add("official", item("o1", FLAGSHIP, "https://lab.example/orion-5", clock))
    backend.triage_script = {FLAGSHIP: MAJOR}

    await pipeline.tick(ctx)
    clock.advance(minutes=1)
    await pipeline.tick(ctx)

    post, headline = channel_messages(sender)
    assert headline["thread_id"] == forum["front"] and headline["silent"] is True and post["silent"] is True


async def test_late_corroboration_announces_an_already_posted_story_once(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 14)
    feeds.add("hn", item("900", FLAGSHIP, "https://lab.example/orion-5", clock, metrics={"points": 200}))
    backend.triage_script = {FLAGSHIP: {**MAJOR, "importance": 9}}
    await pipeline.tick(ctx)
    clock.advance(minutes=50)
    await pipeline.tick(ctx)

    # Tek ve resmi olmayan kaynak: gönderi çıkar, duyuru çıkmaz.
    assert len(channel_messages(sender)) == 1
    assert story(conn, FLAGSHIP)["status"] == "posted" and story(conn, FLAGSHIP)["headline_at"] is None

    # Bir saat sonra resmi kaynak aynı haberi yayınlar: paylaşılmış haber Manşet'e duyurulur.
    clock.advance(hours=1)
    feeds.add("official", item("o1", FLAGSHIP, "https://lab.example/orion-5", clock))
    await pipeline.tick(ctx)
    headline = channel_messages(sender)[-1]
    assert len(channel_messages(sender)) == 2 and headline["thread_id"] == forum["front"]
    assert "https://t.me/c/1234567890/11/1" in headline["text"]

    # Üçüncü bir kaynak daha gelse de gönderi ve duyuru yinelenmez.
    clock.advance(hours=1)
    feeds.add("blog", item("b9", FLAGSHIP, "https://lab.example/orion-5", clock))
    await pipeline.tick(ctx)
    clock.advance(minutes=1)
    await pipeline.tick(ctx)
    assert len(channel_messages(sender)) == 2 and keys(conn) == ["post:1", "headline:1"]


async def test_section_daily_cap_archives_overflow_but_lets_high_scores_through(ctx, feeds, backend, sender, clock, conn, forum):
    ctx.app.section("software").daily_cap = 2
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 14)
    script = {}
    for index, importance in enumerate([7, 7, 7, 8]):
        title = f"Framework Quasar {index + 1}{index}7 released"
        feeds.add("hn", item(f"q{index}", title, f"https://quasar.example/{index}", clock, metrics={"points": 200}))
        script[title] = {"event_type": "tool_or_repo", "section": "software", "importance": importance}
    backend.triage_script = script
    await pipeline.tick(ctx)
    clock.advance(minutes=50)
    await pipeline.tick(ctx)

    rows = conn.execute("SELECT status, final_score, score_breakdown FROM stories ORDER BY id").fetchall()
    assert [row["status"] for row in rows] == ["posted", "posted", "archived", "posted"]
    assert '"decision": "section_daily_cap"' in rows[2]["score_breakdown"]
    posts = channel_messages(sender)
    assert len(posts) == 3 and all(message["thread_id"] == forum["software"] for message in posts)


async def test_story_below_section_threshold_is_not_posted(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 14)
    title = "Minor advisory for Quasar 417"
    feeds.add("hn", item("s1", title, "https://quasar.example/advisory", clock, metrics={"points": 200}))
    backend.triage_script = {title: {"event_type": "tool_or_repo", "section": "security", "importance": 6}}
    await pipeline.tick(ctx)
    clock.advance(minutes=50)
    await pipeline.tick(ctx)

    assert story(conn, title)["status"] == "archived" and channel_messages(sender) == []  # Güvenlik eşiği 7


async def test_section_without_topic_falls_back_to_front_and_alerts_admin(ctx, feeds, backend, sender, clock, conn, forum):
    conn.execute("DELETE FROM topics WHERE key = 'ai_dev'")
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 15)
    feeds.add("blog", item("b1", CACHING, "https://blog.example/caching", clock))
    backend.triage_script = {CACHING: {"event_type": "tutorial_or_analysis", "section": "ai_dev", "importance": 7}}
    await pipeline.tick(ctx)
    clock.advance(minutes=50)
    await pipeline.tick(ctx)

    (post,) = channel_messages(sender)
    assert post["thread_id"] == forum["front"]  # haber kaybolmaz, Manşet'e düşer
    alerts = [message for message in sender.sent if message["chat_id"] == "42"]
    assert len(alerts) == 1 and "ai_dev" in alerts[0]["text"]


async def test_digest_does_not_wait_for_a_post_that_is_stuck(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 15)
    feeds.add("blog", item("b1", CACHING, "https://blog.example/caching", clock))
    backend.triage_script = {CACHING: {"event_type": "tutorial_or_analysis", "section": "ai_dev", "importance": 7}}
    ctx.sender = None  # gönderim çalışmıyor: gönderi kuyrukta kalır
    await pipeline.tick(ctx)
    clock.advance(minutes=50)
    await pipeline.tick(ctx)
    assert story(conn, CACHING)["status"] == "posted"

    set_local_time(clock, 9, 9, 5)
    summary = await pipeline.tick(ctx)

    assert summary["digest"] == "ready"  # saatlerdir bekleyen gönderi özeti bekletmez
    digest = conn.execute("SELECT text_html FROM outbox WHERE kind = 'digest'").fetchone()["text_html"]
    assert f'<a href="https://blog.example/caching">TR {CACHING}</a>' in digest and "t.me/c/" not in digest


async def test_crash_during_send_never_resends(ctx, feeds, backend, sender, clock, conn, forum):
    await pipeline.tick(ctx)
    set_local_time(clock, 8, 14)
    feeds.add("official", item("o1", FLAGSHIP, "https://lab.example/orion-5", clock))
    backend.triage_script = {FLAGSHIP: MAJOR}
    sender.errors = [SendAmbiguousError("TimeoutError")]

    await pipeline.tick(ctx)
    assert conn.execute("SELECT state FROM outbox WHERE kind = 'post'").fetchone()["state"] == "unknown"

    recover_interrupted(conn)  # yeniden başlatma
    clock.advance(minutes=5)
    await pipeline.tick(ctx)
    clock.advance(minutes=5)
    await pipeline.tick(ctx)

    # Belirsiz gönderim tekrarlanmadı; duyuru yine çıktı ama gönderiye değil kaynağa link veriyor.
    (headline,) = channel_messages(sender)
    assert headline["thread_id"] == forum["front"] and ("<b>ÖNEMLİ" in headline["text"])
    assert "t.me/c/" not in headline["text"] and "https://lab.example/orion-5" in headline["text"]
    assert conn.execute("SELECT state FROM outbox WHERE kind = 'post'").fetchone()["state"] == "unknown"
    assert any(message["chat_id"] == "42" for message in sender.sent)  # yöneticiye haber verildi


async def test_failing_source_backs_off_and_does_not_stop_others(ctx, feeds, backend, sender, clock, conn):
    feeds.failing = {"official"}
    feeds.add("blog", item("b1", CACHING, "https://blog.example/caching", clock))

    summary = await pipeline.tick(ctx)

    assert summary["sources_failed"] == 1 and summary["sources_polled"] == 4
    state = conn.execute("SELECT * FROM source_state WHERE source_id = 'official'").fetchone()
    assert state["consecutive_failures"] == 1 and state["last_error"] == "HTTP 503"
    assert conn.execute("SELECT COUNT(*) FROM items WHERE source_id = 'blog'").fetchone()[0] == 1
    clock.advance(minutes=31)  # normal aralık geçti ama geri çekilme süresi (60 dk) dolmadı
    assert "official" not in [source.id for source in pipeline.due_sources(ctx)]
