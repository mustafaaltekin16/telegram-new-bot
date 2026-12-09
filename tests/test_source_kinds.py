"""Telegram'dan eklenebilen kaynak türleri: herkese açık Telegram kanalı, GitHub deposu, haber sayfası."""

from datetime import datetime, timezone

import httpx
import pytest

from newsbot import managed_sources
from newsbot.collect import SourceState, fetch_source
from newsbot.collect.base import FetchError
from newsbot.collect.page import parse_links
from newsbot.collect.telegram_channel import channel_name, parse_channel
from newsbot.config import SourceConfig
from newsbot.managed_sources import SourceError, add_source, discover_feed

LONG = "Yeni sürümde context window iki katına çıktı ve fiyat yarıya indi. " * 8
CHANNEL = f"""<html><head><meta property="og:title" content="AI Haber"></head><body>
<div class="tgme_channel_info"></div>
<div class="tgme_widget_message js-widget_message" data-post="aihaber/10">
  <div class="tgme_widget_message_text js-message_text" dir="auto">Orion 5 duyuruldu: yeni model bugün yayında<br>Ayrıntılar
  <a href="https://lab.example/orion-5?utm_source=tg">blog yazısında</a> ve <a href="https://t.me/aihaber/9">önceki gönderide</a>.</div>
  <a class="tgme_widget_message_date" href="https://t.me/aihaber/10"><time datetime="2026-12-08T09:30:00+00:00">09:30</time></a>
</div>
<div class="tgme_widget_message js-widget_message" data-post="aihaber/11">
  <div class="tgme_widget_message_text js-message_text">kısa not</div>
</div>
<div class="tgme_widget_message js-widget_message" data-post="aihaber/12">
  <div class="tgme_widget_message_metatext js-message_reply_text">yanıtlanan mesajın metni buraya gelir ve uzundur</div>
  <div class="tgme_widget_message_text js-message_text">{LONG}</div>
  <a class="tgme_widget_message_date" href="https://t.me/aihaber/12"><time datetime="2026-12-08T10:00:00+00:00">10:00</time></a>
</div>
<div class="tgme_widget_message js-widget_message" data-post="aihaber/13"><i class="photo"></i></div>
</body></html>""".encode()

PAGE = b"""<html><head><title>Newsroom | Lab</title></head><body>
<nav><a href="/">Home</a><a href="/about">About the company and its mission today</a></nav>
<a href="/news/orion-5"><h3>Introducing Orion 5, our most capable model</h3><p>Today we are releasing a long description text.</p></a>
<a href="/news/orion-5#comments">Read more</a>
<a href="/news/safety-report-2026">Our 2026 safety report is now available</a>
<a href="https://other.example/post">A long headline that lives on another site entirely</a>
<a href="/tag/research">All research posts from the last several years</a>
<a href="/news">News</a>
<a href="mailto:press@lab.example">Contact the press team with your questions</a>
</body></html>"""

RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Release notes</title>
<item><title>v2.0.0</title><link>https://github.com/acme/tool/releases/tag/v2.0.0</link></item></channel></rss>"""


def source(kind, url):
    return SourceConfig(id="s1", name="S", kind=kind, url=url, group="g")


def test_channel_name_is_read_from_common_spellings():
    assert channel_name("@aihaber") == channel_name("t.me/aihaber") == channel_name("https://t.me/s/aihaber/") == "aihaber"
    assert channel_name("https://telegram.me/aihaber?before=10") == "aihaber"
    assert channel_name("https://example.com/feed") is None and channel_name("@ab") is None
    assert channel_name("https://t.me/aihaber/10") is None  # tek bir gönderinin linki kanal değildir


def test_channel_posts_become_items_with_the_linked_article_as_url():
    title, items = parse_channel(CHANNEL)

    assert title == "AI Haber" and [item.external_id for item in items] == ["aihaber/10", "aihaber/12"]
    first, second = items
    assert first.title == "Orion 5 duyuruldu: yeni model bugün yayında"
    assert first.url == "https://lab.example/orion-5?utm_source=tg"  # t.me linki değil, haberin kendisi
    assert first.published_at == datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc) and first.body_text is None
    assert second.url == "https://t.me/aihaber/12" and second.body_text.startswith("Yeni sürümde")
    assert len(second.title) <= 140 and "yanıtlanan" not in second.snippet


def test_page_links_keep_headlines_on_the_same_site():
    title, links = parse_links(PAGE, "https://lab.example/news")

    assert title == "Newsroom | Lab"
    assert links == [
        ("https://lab.example/news/orion-5", "Introducing Orion 5, our most capable model"),
        ("https://lab.example/news/safety-report-2026", "Our 2026 safety report is now available"),
    ]


def transport(routes):
    def handler(request: httpx.Request) -> httpx.Response:
        body = routes.get(str(request.url).split("?")[0])
        return httpx.Response(200, content=body) if body is not None else httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def public(monkeypatch):
    async def is_public(_url):
        return True

    monkeypatch.setattr(managed_sources, "is_public_http_url", is_public)


async def test_adapters_fetch_channel_and_page(clock):
    routes = {"https://t.me/s/aihaber": CHANNEL, "https://lab.example/news": PAGE, "https://lab.example/empty": b"<html><body>x</body></html>"}
    async with httpx.AsyncClient(transport=transport(routes)) as http:
        channel = await fetch_source(source("telegram_channel", "https://t.me/s/aihaber"), SourceState(), http, clock.now())
        page = await fetch_source(source("page", "https://lab.example/news"), SourceState(), http, clock.now())
        with pytest.raises(FetchError, match="haber linki bulunamadı"):
            await fetch_source(source("page", "https://lab.example/empty"), SourceState(), http, clock.now())
        with pytest.raises(FetchError):
            await fetch_source(source("telegram_channel", "https://t.me/s/yok"), SourceState(), http, clock.now())

    assert len(channel.items) == 2 and [item.title for item in page.items][0].startswith("Introducing Orion 5")
    assert page.items[0].published_at is None and page.items[0].external_id == "https://lab.example/news/orion-5"


async def test_discovery_picks_the_right_kind_for_each_address(public, conn, app, clock):
    routes = {
        "https://t.me/s/aihaber": CHANNEL,
        "https://t.me/s/ozelkanal": b"<html><body>Telegram: Contact @ozelkanal</body></html>",
        "https://github.com/acme/tool/releases.atom": RSS,
        "https://lab.example/news": PAGE + b"".join(
            f'<a href="/news/post-{n}">Another long enough headline number {n} here</a>'.encode() for n in range(4)
        ),
        "https://thin.example/": b"<html><body><a href='/x'>short</a></body></html>",
    }
    async with httpx.AsyncClient(transport=transport(routes)) as http:
        channel = await discover_feed(http, "@aihaber")
        repo = await discover_feed(http, "github.com/acme/tool")
        page = await discover_feed(http, "lab.example/news")
        with pytest.raises(SourceError, match="herkese açık kanallar"):
            await discover_feed(http, "t.me/ozelkanal")
        with pytest.raises(SourceError, match="sürüm bulamadım"):
            await discover_feed(http, "https://github.com/acme/none")
        with pytest.raises(SourceError, match="izlenebilecek bir şey bulamadım"):
            await discover_feed(http, "https://thin.example/")

    assert (channel.kind, channel.url, channel.title) == ("telegram_channel", "https://t.me/s/aihaber", "AI Haber")
    assert channel.recent_titles[0].startswith("Yeni sürümde")  # en yeni gönderi önce
    assert (repo.kind, repo.url, repo.title) == ("feed", "https://github.com/acme/tool/releases.atom", "acme/tool sürümleri")
    assert (page.kind, page.url, page.title) == ("page", "https://lab.example/news", "Newsroom | Lab")

    added = [add_source(conn, app.sources, info, None, 42, clock.now()) for info in (channel, repo, page)]
    assert [(item.id, item.kind) for item in added] == [
        ("tg_t_aihaber", "telegram_channel"), ("tg_github_acme_tool", "feed"), ("tg_lab_example", "page"),
    ]
    assert all(item.tier == 2 and item.max_score == 7 for item in added)
