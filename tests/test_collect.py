"""Kaynak adaptörleri: CISA KEV, GitHub güvenlik duyuruları, HN ana sayfa kipi; toplu haber başlıkları."""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from newsbot.collect import FetchError, RawItem, SourceState, cisa_kev, github_advisories, hn_algolia
from newsbot.config import SourceConfig
from newsbot.db import tx
from newsbot.ingest import ingest_items
from newsbot.rollup import build_rollups


def mock_http(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def kev_source(**overrides) -> SourceConfig:
    return SourceConfig(**{
        "id": "kev", "name": "CISA KEV", "kind": "cisa_kev", "url": "https://cisa.example/kev.json",
        "group": "cisa", "tier": 1, "mode": "rollup", "rollup_style": "list",
        "rollup_url": "https://cisa.example/catalog", **overrides,
    })


def advisories_source(**overrides) -> SourceConfig:
    return SourceConfig(**{
        "id": "ghsa", "name": "GitHub Advisories", "kind": "github_advisories",
        "url": "https://api.github.example/advisories", "group": "github", "mode": "rollup",
        "rollup_style": "list", "rollup_url": "https://github.example/advisories",
        "ecosystems": ["npm", "pip", "maven"], **overrides,
    })


async def test_cisa_kev_returns_only_recently_added_entries(clock):
    recent = (clock.now() - timedelta(days=2)).strftime("%Y-%m-%d")
    payload = {"vulnerabilities": [
        {"cveID": "CVE-2026-1111", "vendorProject": "Acme", "product": "Gateway",
         "vulnerabilityName": "Acme Gateway Remote Code Execution Vulnerability", "dateAdded": recent,
         "shortDescription": "Acme Gateway contains an RCE.", "requiredAction": "Apply the vendor patch.",
         "knownRansomwareCampaignUse": "Known"},
        {"cveID": "CVE-2019-0001", "vendorProject": "Old", "product": "Router",
         "vulnerabilityName": "Old Router Bug", "dateAdded": "2021-11-03", "shortDescription": "Old."},
        {"cveID": "", "dateAdded": recent},
        "garbage",
    ]}

    async with mock_http(lambda _request: httpx.Response(200, json=payload, headers={"etag": "v2"})) as http:
        result = await cisa_kev.fetch(kev_source(), SourceState(), http, clock.now())

    (item,) = result.items
    assert item.external_id == "CVE-2026-1111" and item.url == "https://nvd.nist.gov/vuln/detail/CVE-2026-1111"
    assert item.title == "CVE-2026-1111: Acme Gateway Remote Code Execution Vulnerability"
    assert "Apply the vendor patch." in item.snippet and "ransomware" in item.snippet
    assert item.published_at.strftime("%Y-%m-%d") == recent and result.etag == "v2"


async def test_cisa_kev_not_modified_and_bad_payload(clock):
    async with mock_http(lambda _request: httpx.Response(304)) as http:
        result = await cisa_kev.fetch(kev_source(), SourceState(etag="v1"), http, clock.now())
    assert result.not_modified and result.etag == "v1"

    async with mock_http(lambda _request: httpx.Response(200, json={"unexpected": True})) as http:
        with pytest.raises(FetchError):
            await cisa_kev.fetch(kev_source(), SourceState(), http, clock.now())


async def test_github_advisories_filters_by_ecosystem_and_skips_withdrawn(clock):
    def advisory(ghsa, summary, ecosystem, name, **extra):
        return {
            "ghsa_id": ghsa, "cve_id": "CVE-2026-2222", "html_url": f"https://github.example/advisories/{ghsa}",
            "summary": summary, "description": "Details <b>here</b>.", "published_at": "2026-12-08T05:00:00Z",
            "vulnerabilities": [{"package": {"ecosystem": ecosystem, "name": name}}], **extra,
        }

    payload = [
        advisory("GHSA-aaaa", "Prototype pollution in fastjson-x", "npm", "fastjson-x"),
        advisory("GHSA-bbbb", "RCE in some Rust crate", "rust", "somecrate"),
        advisory("GHSA-cccc", "Withdrawn advisory", "pip", "pkg", withdrawn_at="2026-12-08T06:00:00Z"),
        {"ghsa_id": "GHSA-dddd"},
    ]

    async with mock_http(lambda _request: httpx.Response(200, json=payload)) as http:
        result = await github_advisories.fetch(advisories_source(), SourceState(), http, clock.now())

    (item,) = result.items
    assert item.external_id == "GHSA-aaaa" and item.url == "https://github.example/advisories/GHSA-aaaa"
    assert item.title == "Prototype pollution in fastjson-x (npm: fastjson-x)"
    assert "CVE-2026-2222" in item.snippet and "<b>" not in item.snippet
    assert item.published_at.isoformat() == "2026-12-08T05:00:00+00:00"


async def test_github_advisories_rejects_non_list_payload(clock):
    async with mock_http(lambda _request: httpx.Response(200, json={"message": "rate limited"})) as http:
        with pytest.raises(FetchError):
            await github_advisories.fetch(advisories_source(), SourceState(), http, clock.now())


async def test_hn_front_page_mode_sends_one_request_without_a_query(clock):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(parse_qs(urlsplit(str(request.url)).query))
        return httpx.Response(200, json={"hits": [
            {"objectID": "77", "title": "Show HN: A new build tool", "url": "https://tool.example/", "points": 640,
             "num_comments": 120, "created_at_i": int(clock.now().timestamp()) - 3600},
        ]})

    source = SourceConfig(id="hn_front", name="Hacker News", kind="hn_algolia", url="https://hn.example/api",
                          group="hacker_news", min_points=300)
    async with mock_http(handler) as http:
        result = await hn_algolia.fetch(source, SourceState(), http, clock.now())

    (params,) = requests
    assert "query" not in params and params["numericFilters"][0].startswith("points>300,created_at_i>")
    (item,) = result.items
    assert item.url == "https://tool.example/" and item.metrics["points"] == 640
    assert item.discussion_url == "https://news.ycombinator.com/item?id=77"


def test_source_config_guards_for_new_kinds():
    with pytest.raises(ValueError, match="min_points"):
        SourceConfig(id="hn", name="HN", kind="hn_algolia", url="https://hn.example", group="hn", min_points=10)
    with pytest.raises(ValueError, match="rollup"):
        kev_source(mode="normal")


def test_undated_items_are_not_treated_as_fresh_on_first_fetch(conn, app, clock):
    """Tarih vermeyen feed ilk çekimde eski haberlerini yeni diye göndermez; sonradan gelen yeni sayılır."""
    source = app.source("official")
    old = [RawItem(external_id=f"u{i}", url=f"https://lab.example/u{i}", title=f"Undated post {i}7{i}") for i in range(8)]
    with tx(conn):
        first = ingest_items(conn, source, old, app, clock.now())
    assert first.by_status == {"bootstrap": 8}

    clock.advance(hours=1)
    new = RawItem(external_id="u99", url="https://lab.example/u99", title="Brand new undated post 993")
    with tx(conn):
        second = ingest_items(conn, source, [*old, new], app, clock.now())
    assert second.by_status == {"pending_triage": 1}


def test_list_style_rollup_title_names_the_first_entry_and_count(conn, app, clock):
    source = kev_source()
    app.sources.append(source)
    items = [
        RawItem(external_id=f"CVE-2026-000{i}", url=f"https://nvd.nist.gov/vuln/detail/CVE-2026-000{i}",
                title=f"CVE-2026-000{i}: Product {i} flaw", snippet=f"Description {i}.",
                published_at=clock.now() - timedelta(hours=3 - i))
        for i in range(1, 3)
    ]
    with tx(conn):
        ingest_items(conn, source, [], app, clock.now())  # ilk çekim: kaynak görüldü
        ingest_items(conn, source, items, app, clock.now())
        assert build_rollups(conn, app, clock.now(), "2026-12-08") == 1

    rollup = conn.execute("SELECT * FROM items WHERE external_id = 'rollup:2026-12-08'").fetchone()
    assert rollup["title"] == "CISA KEV: 2 new entries, including CVE-2026-0001: Product 1 flaw"
    assert rollup["url"] == "https://cisa.example/catalog" and rollup["no_instant"] == 1
    assert "Description 1." in rollup["body_text"] and "Description 2." in rollup["body_text"]
