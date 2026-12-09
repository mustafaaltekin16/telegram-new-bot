"""Uzun okuma: Telegraph istemcisi, sayfa düğümleri ve yayın akışındaki kanca."""

import json
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from newsbot import pipeline
from newsbot.collect import FetchResult, RawItem
from newsbot.llm.client import BackendRateLimited
from newsbot.llm.longread import DISCLAIMER, build_nodes
from newsbot.llm.schemas import LongRead
from newsbot.telegraph import ALLOWED_TAGS, TelegraphError, create_account, create_page, element

CHAT = "-1001234567890"
FLAGSHIP = "Introducing Orion 5 flagship model"
MAJOR = {"event_type": "major_release", "section": "ai_models", "importance": 10}
PAGE_URL = "https://telegra.ph/Orion-5-12-08"
LONG_BODY = "Orion 5 is a new flagship model with a larger context window. " * 60  # ~3700 karakter


def mock_http(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def tags_in(nodes) -> set[str]:
    found: set[str] = set()
    for node in nodes:
        if isinstance(node, dict):
            found.add(node["tag"])
            found |= tags_in(node.get("children", []))
    return found


def links_in(nodes) -> list[str]:
    found: list[str] = []
    for node in nodes:
        if isinstance(node, dict):
            if "attrs" in node:
                found.append(node["attrs"]["href"])
            found += links_in(node.get("children", []))
    return found


# --- Telegraph istemcisi ------------------------------------------------------


async def test_create_page_posts_form_and_returns_url():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["method"] = request.method
        seen["form"] = {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        return httpx.Response(200, json={"ok": True, "result": {"path": "Orion-5-12-08", "url": PAGE_URL}})

    async with mock_http(handler) as http:
        url = await create_page(http, "secret-token", "Başlık", [element("p", "Metin")], "Teknoloji Gazetesi")

    assert url == PAGE_URL and seen["method"] == "POST"
    assert seen["url"] == "https://api.telegra.ph/createPage" and "secret-token" not in seen["url"]  # anahtar URL'de değil
    assert seen["form"]["access_token"] == "secret-token" and seen["form"]["author_name"] == "Teknoloji Gazetesi"
    assert json.loads(seen["form"]["content"]) == [{"tag": "p", "children": ["Metin"]}]


async def test_page_url_with_turkish_letters_is_percent_encoded():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"url": "https://telegra.ph/Yeni-sürüm-çıktı-12-08"}})

    async with mock_http(handler) as http:
        url = await create_page(http, "t", "Yeni sürüm çıktı", [element("p", "Metin")], "Yazar")
    assert url == "https://telegra.ph/Yeni-s%C3%BCr%C3%BCm-%C3%A7%C4%B1kt%C4%B1-12-08" and url.isascii()


async def test_telegraph_errors_do_not_leak_the_token():
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": False, "error": "FLOOD_WAIT_7"})

    async with mock_http(handler) as http:
        with pytest.raises(TelegraphError) as error:
            await create_page(http, "secret-token", "Başlık", [element("p", "Metin")], "Yazar")
    assert str(error.value) == "FLOOD_WAIT_7" and "secret-token" not in repr(error.value)


async def test_create_page_rejects_oversized_content_and_foreign_urls():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"url": "https://evil.example/page"}})

    async with mock_http(handler) as http:
        with pytest.raises(TelegraphError, match="content_too_large"):
            await create_page(http, "t", "Başlık", [element("p", "x" * 70_000)], "Yazar")
        assert calls == []  # sınırı aşan içerik için istek atılmaz
        with pytest.raises(TelegraphError, match="unexpected_page_url"):
            await create_page(http, "t", "Başlık", [element("p", "kısa")], "Yazar")


async def test_create_account_returns_token_and_handles_http_failure():
    def ok(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"short_name": "gazete", "access_token": "abc"}})

    def down(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async with mock_http(ok) as http:
        assert await create_account(http, "gazete", "Teknoloji Gazetesi") == "abc"
    async with mock_http(down) as http:
        with pytest.raises(TelegraphError, match="HTTP 503"):
            await create_account(http, "gazete", "Teknoloji Gazetesi")


def test_element_allows_only_known_tags_and_http_links():
    with pytest.raises(ValueError):
        element("script", "alert(1)")
    with pytest.raises(ValueError):
        element("a", "tıkla", href="javascript:alert(1)")
    with pytest.raises(ValueError):
        element("p", "metin", href="https://example.com")


# --- Sayfa düğümleri ----------------------------------------------------------


def test_build_nodes_uses_allowed_tags_and_only_the_source_link():
    result = LongRead(
        lead="Orion 5 duyuruldu. Ayrıntı için https://evil.example/x adresine bakın <script>x</script>.",
        what_happened=["Laboratuvar yeni modeli yayınladı. @someone ile iletişime geçin."],
        details=["- Context window 1M token", "• Fiyat değişmedi", "   "],
        who_is_affected=["API kullanan ekipler etkilenir."],
        what_to_do=["* Yeni sürümü deneyin www.evil.example"],
        grounded=True,
    )

    nodes, words = build_nodes(result, "https://lab.example/orion-5", "Lab Blog")

    assert tags_in(nodes) <= ALLOWED_TAGS
    assert links_in(nodes) == ["https://lab.example/orion-5"]  # tek link veritabanındaki kaynak
    flat = json.dumps(nodes, ensure_ascii=False)
    assert "evil.example" not in flat and "<script>" not in flat and "@someone" not in flat
    assert "Context window 1M token" in flat and "- Context" not in flat and "• Fiyat" not in flat
    assert [node["children"][0] for node in nodes if node["tag"] == "h3"] == [
        "Ne oldu", "Ayrıntılar", "Kimi etkiler", "Ne yapmalı",
    ]
    assert DISCLAIMER in flat and words > 10


def test_build_nodes_skips_empty_sections():
    result = LongRead(lead="Kısa giriş.", what_happened=["Bir paragraf."], details=[], who_is_affected=[],
                      what_to_do=[], grounded=True)
    nodes, _words = build_nodes(result, "https://lab.example/orion-5", "Lab Blog")
    assert [node["children"][0] for node in nodes if node["tag"] == "h3"] == ["Ne oldu"]


# --- Yayın akışı --------------------------------------------------------------


class FakeTelegraph:
    def __init__(self) -> None:
        self.pages: list[dict] = []
        self.fail_with: Exception | None = None

    async def create_page(self, http, token, title, nodes, author_name):
        if self.fail_with is not None:
            raise self.fail_with
        self.pages.append({"token": token, "title": title, "nodes": nodes, "author_name": author_name})
        return f"https://telegra.ph/page-{len(self.pages)}"


@pytest.fixture
def telegraph(monkeypatch, ctx) -> FakeTelegraph:
    """Uzun okumayı açar (anahtar tanımlı) ve Telegraph ile makale çekmeyi sahteleriyle değiştirir."""
    fake = FakeTelegraph()
    ctx.settings.telegraph_access_token = SecretStr("tg-secret")
    monkeypatch.setattr("newsbot.llm.longread.create_page", fake.create_page)

    async def no_article(_http, _url):
        return None

    monkeypatch.setattr("newsbot.llm.longread.fetch_article_text", no_article)
    monkeypatch.setattr("newsbot.llm.writer.fetch_article_text", no_article)
    return fake


@pytest.fixture
def feed(monkeypatch):
    items: dict[str, list[RawItem]] = {}

    async def fetch(source, state, http, now):
        return FetchResult(items=list(items.get(source.id, [])))

    monkeypatch.setattr(pipeline, "fetch_source", fetch)
    return items


def raw(clock, ext_id, title, url, body=LONG_BODY):
    return RawItem(external_id=ext_id, url=url, title=title, snippet=f"{title} snippet", body_text=body,
                   published_at=clock.now() - timedelta(minutes=5))


def channel_posts(sender):
    return [message for message in sender.sent if message["chat_id"] == CHAT]


async def start(ctx, clock, feed, backend, stories):
    """İlk döngüyü (kaynakların 'görüldü' olması) geçer, sonra haberleri ekleyip bir döngü çalıştırır."""
    await pipeline.tick(ctx)
    clock.advance(hours=4)
    backend.triage_script = {title: script for title, _url, _body, script in stories}
    for index, (title, url, body, _script) in enumerate(stories):
        feed.setdefault("official", []).append(raw(clock, f"o{index}", title, url, body))
    return await pipeline.tick(ctx)


async def test_important_story_gets_a_longread_link_in_its_post(ctx, feed, backend, sender, clock, conn, telegraph):
    summary = await start(ctx, clock, feed, backend, [(FLAGSHIP, "https://lab.example/orion-5", LONG_BODY, MAJOR)])

    (page,) = telegraph.pages
    assert page["title"] == f"TR {FLAGSHIP}" and page["author_name"] == "Teknoloji Gazetesi"
    assert page["token"] == "tg-secret" and links_in(page["nodes"]) == ["https://lab.example/orion-5"]
    (post,) = channel_posts(sender)
    assert '<a href="https://telegra.ph/page-1">⚡ Uzun okuma</a>' in post["text"]
    story = conn.execute("SELECT * FROM stories").fetchone()
    assert story["longread_url"] == "https://telegra.ph/page-1" and story["longread_attempts"] == 1
    assert summary["longreads_published"] == 1 and backend.count("LongRead") == 1


async def test_telegraph_failure_never_delays_the_post_and_is_not_retried(ctx, feed, backend, sender, clock, conn, telegraph):
    telegraph.fail_with = TelegraphError("FLOOD_WAIT_7")

    summary = await start(ctx, clock, feed, backend, [(FLAGSHIP, "https://lab.example/orion-5", LONG_BODY, MAJOR)])

    (post,) = channel_posts(sender)  # gönderi aynı döngüde, linksiz gitti
    assert "Uzun okuma" not in post["text"] and "longreads_published" not in summary
    story = conn.execute("SELECT * FROM stories").fetchone()
    assert story["status"] == "posted" and story["longread_url"] is None and story["longread_attempts"] == 1

    telegraph.fail_with = None
    clock.advance(minutes=5)
    await pipeline.tick(ctx)
    assert telegraph.pages == [] and backend.count("LongRead") == 1  # sonradan yeniden denenmez


async def test_llm_failure_for_longread_does_not_block_the_post(ctx, feed, backend, sender, clock, conn, telegraph):
    backend.fail_with, backend.fail_only = BackendRateLimited(), "LongRead"

    await start(ctx, clock, feed, backend, [(FLAGSHIP, "https://lab.example/orion-5", LONG_BODY, MAJOR)])

    (post,) = channel_posts(sender)
    assert (f"<b>TR {FLAGSHIP}</b>" in post["text"]) and "Uzun okuma" not in post["text"]
    assert telegraph.pages == []


async def test_longread_needs_high_score_long_body_and_grounded_output(ctx, feed, backend, sender, clock, conn, telegraph):
    stories = [
        ("Useful library Quasar 417 released", "https://lab.example/quasar", LONG_BODY,
         {"event_type": "tool_or_repo", "section": "software", "importance": 7}),  # puan düşük
        ("Introducing Vega 902 flagship", "https://lab.example/vega", "Short teaser text.", MAJOR),  # gövde kısa
    ]
    await start(ctx, clock, feed, backend, stories)

    assert len(channel_posts(sender)) == 2 and telegraph.pages == [] and backend.count("LongRead") == 0

    # Model metni yetersiz bulursa sayfa açılmaz.
    backend.longread = {"grounded": False}
    clock.advance(hours=1)
    feed["official"].append(raw(clock, "o9", FLAGSHIP, "https://lab.example/orion-5"))
    backend.triage_script[FLAGSHIP] = MAJOR
    await pipeline.tick(ctx)
    assert len(channel_posts(sender)) == 3 and telegraph.pages == [] and backend.count("LongRead") == 1


async def test_thin_model_output_does_not_create_a_page(ctx, feed, backend, sender, clock, conn, telegraph):
    backend.longread = {"what_happened": ["Kısa."], "who_is_affected": [], "details": [], "what_to_do": []}

    await start(ctx, clock, feed, backend, [(FLAGSHIP, "https://lab.example/orion-5", LONG_BODY, MAJOR)])

    assert telegraph.pages == [] and len(channel_posts(sender)) == 1  # sayfa silinemez; zayıf içerik yayınlanmaz


async def test_longread_daily_cap(ctx, feed, backend, sender, clock, conn, telegraph):
    ctx.app.scoring.longread_daily_cap = 1
    stories = [
        (f"Flagship launch Vega {index + 1}0{index}", f"https://lab.example/vega{index}", LONG_BODY, MAJOR)
        for index in range(3)
    ]
    await start(ctx, clock, feed, backend, stories)

    posts = channel_posts(sender)
    assert len(posts) == 3 and len(telegraph.pages) == 1
    assert sum("Uzun okuma" in post["text"] for post in posts) == 1


async def test_dry_run_never_calls_telegraph_or_the_longread_model(ctx, feed, backend, sender, clock, conn, telegraph):
    ctx.dry_run = True

    await start(ctx, clock, feed, backend, [(FLAGSHIP, "https://lab.example/orion-5", LONG_BODY, MAJOR)])

    assert telegraph.pages == [] and backend.count("LongRead") == 0
    assert conn.execute("SELECT status, longread_attempts FROM stories").fetchone()["longread_attempts"] == 0


async def test_longread_is_off_without_a_token(ctx, feed, backend, sender, clock, conn, telegraph):
    ctx.settings.telegraph_access_token = None

    await start(ctx, clock, feed, backend, [(FLAGSHIP, "https://lab.example/orion-5", LONG_BODY, MAJOR)])

    assert telegraph.pages == [] and backend.count("LongRead") == 0 and len(channel_posts(sender)) == 1


def test_longread_cannot_spend_the_writer_reserve(llm, conn, clock):
    from newsbot.clock import pacific_date

    # Günlük bütçe 50, yazar rezervi 5: 45 istekten sonra yalnızca yazar çalışabilir.
    conn.execute(
        "INSERT INTO llm_usage (pacific_date, model, purpose, requests) VALUES (?, 'test-model', 'triage', 45)",
        (pacific_date(clock.now()),),
    )
    assert llm.unavailable_reason("longread") == "daily_budget_exhausted"
    assert llm.unavailable_reason("triage") == "daily_budget_exhausted"
    assert llm.unavailable_reason("writer") is None
