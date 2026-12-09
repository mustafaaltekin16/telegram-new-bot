"""Anlık akış ve gönderinin görünümü: beklemeden yayın, bütçe payı, kapak görseli, düğmeler."""

from datetime import datetime, timedelta, timezone

import pytest

from newsbot import pipeline, publish
from newsbot.clock import pacific_date
from newsbot.collect import FetchResult, RawItem
from newsbot.extract import cover_image
from newsbot.telegram.format import StoryView, post_buttons, render_post
from newsbot.telegram.keyboard import action_button, to_markup
from newsbot.telegram.topics import save_topic

CHAT = "-1001234567890"
TITLE = "Orion 5 released"
MAJOR = {"event_type": "major_release", "section": "ai_models", "importance": 10}


@pytest.fixture
def feed(monkeypatch, clock):
    items: list[RawItem] = []

    async def fetch(source, state, http, now):
        return FetchResult(items=list(items) if source.id == "blog" else [])

    async def no_article(_http, _url):
        return None

    monkeypatch.setattr(pipeline, "fetch_source", fetch)
    monkeypatch.setattr("newsbot.llm.writer.fetch_article_text", no_article)
    return items


def news(clock, ext_id="b1", title=TITLE, url="https://blog.example/orion"):
    return RawItem(external_id=ext_id, url=url, title=title, snippet="snippet", published_at=clock.now() - timedelta(minutes=5))


def posts(sender):
    return [message for message in sender.sent if message["chat_id"] == CHAT]


async def test_without_flow_budget_a_single_story_waits_to_be_batched(ctx, feed, backend, sender, clock):
    await pipeline.tick(ctx)  # ilk çekim: kaynak tanınır
    clock.advance(minutes=31)
    feed.append(news(clock))

    await pipeline.tick(ctx)

    assert backend.count("TriageBatch") == 0 and posts(sender) == []


async def test_with_flow_budget_a_story_is_posted_in_the_same_tick(ctx, feed, backend, sender, clock):
    ctx.app.scoring.flow_burst = 20
    backend.triage_script = {TITLE: {"event_type": "tool_or_repo", "section": "ai_dev", "importance": 7}}
    await pipeline.tick(ctx)
    clock.advance(minutes=31)
    feed.append(news(clock))

    summary = await pipeline.tick(ctx)

    assert summary["items_triaged"] == 1 and summary["stories_written"] == 1 and summary["posts_queued"] == 1
    assert (f"<b>TR {TITLE}</b>" in posts(sender)[0]["text"])


def test_flow_budget_follows_the_day_and_never_touches_the_writer_reserve(llm, conn, clock):
    def spend(total):
        conn.execute("DELETE FROM llm_usage")
        conn.execute(
            "INSERT INTO llm_usage (pacific_date, model, purpose, requests) VALUES (?, 'test-model', 'triage', ?)",
            (pacific_date(clock.now()), total),
        )

    # Pasifik saatiyle gün ortası: 50 isteklik bütçenin yarısı (25) + pay (10) = 35'e kadar anlık.
    clock.set(datetime(2026, 12, 8, 20, 0, tzinfo=timezone.utc))  # 12:00 PST
    spend(34)
    assert llm.has_headroom(10) is True
    spend(35)
    assert llm.has_headroom(10) is False and llm.has_headroom(0) is False
    # Gün sonuna doğru bile yazar için ayrılan son 5 isteğe girilmez (50 - 5 = 45).
    clock.set(datetime(2026, 12, 9, 7, 30, tzinfo=timezone.utc))  # 23:30 PST
    spend(44)
    assert llm.has_headroom(40) is True
    spend(45)
    assert llm.has_headroom(40) is False


async def test_post_gets_cover_image_and_link_buttons(ctx, feed, backend, sender, clock, conn, monkeypatch):
    ctx.app.scoring.flow_burst, ctx.app.scoring.post_images, ctx.app.scoring.post_buttons = 20, True, True
    backend.triage_script = {TITLE: {"event_type": "tool_or_repo", "section": "ai_dev", "importance": 7}}
    lookups = []

    async def cover(_http, url):
        lookups.append(url)
        return "https://blog.example/cover.png"

    monkeypatch.setattr(publish, "fetch_cover_image", cover)
    await pipeline.tick(ctx)
    clock.advance(minutes=31)
    feed.append(news(clock))
    await pipeline.tick(ctx)

    (post,) = posts(sender)
    assert post["preview_url"] == "https://blog.example/cover.png" and post["large_preview"] is True
    assert post["buttons"] == [[{"text": "📖 Kaynağı aç", "url": "https://blog.example/orion"}]]
    assert lookups == ["https://blog.example/orion"]
    assert conn.execute("SELECT image_url FROM stories").fetchone()[0] == "https://blog.example/cover.png"


async def test_failing_image_lookup_never_blocks_the_post(ctx, feed, backend, sender, clock, monkeypatch):
    ctx.app.scoring.flow_burst, ctx.app.scoring.post_images = 20, True
    backend.triage_script = {TITLE: {"event_type": "tool_or_repo", "section": "ai_dev", "importance": 7}}

    async def broken(_http, _url):
        raise RuntimeError("boom")

    monkeypatch.setattr(publish, "fetch_cover_image", broken)
    await pipeline.tick(ctx)
    clock.advance(minutes=31)
    feed.append(news(clock))
    summary = await pipeline.tick(ctx)

    (post,) = posts(sender)
    assert post["preview_url"] is None and post["large_preview"] is False and "failed_stages" not in summary


async def test_headline_announcement_links_to_the_post_with_a_button(ctx, feed, backend, sender, clock, conn, monkeypatch):
    ctx.app.scoring.flow_burst, ctx.app.scoring.post_buttons = 20, True
    for key, thread in {"front": 10, "ai_models": 11}.items():
        save_topic(conn, CHAT, key, thread, key, clock.now())
    backend.triage_script = {TITLE: MAJOR}

    async def official(source, state, http, now):
        return FetchResult(items=list(feed) if source.id == "official" else [])

    monkeypatch.setattr(pipeline, "fetch_source", official)
    await pipeline.tick(ctx)
    clock.advance(minutes=31)
    feed.append(news(clock, url="https://lab.example/orion"))
    await pipeline.tick(ctx)
    clock.advance(minutes=1)
    await pipeline.tick(ctx)

    headline = posts(sender)[-1]
    assert headline["thread_id"] == 10 and "ÖNEMLİ" in headline["text"]
    assert headline["buttons"] == [[{"text": "📰 Habere git", "url": "https://t.me/c/1234567890/11/1"}]]


def test_buttons_replace_the_links_in_the_footer():
    story = StoryView(
        title="Başlık", url="https://site.example/a", section="software", score=8, summary="Özet.",
        discussion_url="https://news.ycombinator.com/item?id=1", discussion_points=640,
        longread_url="https://telegra.ph/x", tags=["python"],
    )

    with_links, with_buttons = render_post(story), render_post(story, links=False)

    assert "HN tartışması (640)" in with_links and "⚡ Uzun okuma" in with_links
    assert "HN tartışması" not in with_buttons and "Uzun okuma" not in with_buttons
    assert '<a href="https://site.example/a">site.example</a>' in with_buttons and "#python" in with_buttons
    assert [button["text"] for button in post_buttons(story)[0]] == ["📖 Kaynağı aç", "⚡ Uzun okuma", "💬 Tartışma (640)"]


def test_cover_image_is_taken_from_share_metadata():
    page = """<html><head>
      <meta name="twitter:image" content="/img/tw.png">
      <meta content='https://cdn.example/a.png?x=1&amp;y=2' property='og:image'>
    </head></html>"""

    assert cover_image(page, "https://site.example/post") == "https://cdn.example/a.png?x=1&y=2"
    assert cover_image('<meta name="twitter:image" content="/img/tw.png">', "https://site.example/p") == "https://site.example/img/tw.png"
    assert cover_image('<meta property="og:image" content="data:image/png;base64,AAAA">', "https://site.example/p") is None
    assert cover_image("<html></html>", "https://site.example/p") is None


def test_keyboard_markup_and_callback_data_limit():
    markup = to_markup([[{"text": "Aç", "url": "https://a.example"}, action_button("Sil", "x:1", "danger")], [{"text": "Kopyala", "copy": "abc"}]])

    first, second = markup.inline_keyboard[0]
    assert first.url == "https://a.example" and second.callback_data == "x:1" and second.style == "danger"
    assert markup.inline_keyboard[1][0].copy_text.text == "abc" and to_markup(None) is None
    with pytest.raises(ValueError):
        action_button("Uzun", "x" * 65)
