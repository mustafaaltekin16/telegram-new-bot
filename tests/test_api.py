"""Web API: girişsiz okuma, yetki sınırları, sayfalama, ajan akışı. fastapi kurulu değilse atlanır."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from newsbot.api.app import create_app  # noqa: E402
from newsbot.db import connect, migrate, tx  # noqa: E402
from newsbot.product import jobs  # noqa: E402
from newsbot.product.settings import ProductSettings  # noqa: E402

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
WEB = "http://localhost:3000"


@pytest.fixture
def db_path(tmp_path) -> Path:
    path = tmp_path / "web.db"
    conn = connect(path)
    migrate(conn)
    conn.close()
    return path


@pytest.fixture
def settings(tmp_path) -> ProductSettings:
    return ProductSettings(
        _env_file=None, web_data_dir=tmp_path, config_dir=CONFIG_DIR, environment="local",
        admin_emails="yonetici@example.com", web_base_url=WEB,
    )


@pytest.fixture
def client(settings, db_path, clock) -> TestClient:
    app = create_app(settings, connect_fn=lambda: connect(db_path), clock=clock)
    return TestClient(app, base_url="http://testserver")


@pytest.fixture
def db(db_path):
    conn = connect(db_path)
    yield conn
    conn.close()


def login(client: TestClient, email: str) -> None:
    response = client.post("/api/v1/auth/dev-login", json={"email": email})
    assert response.status_code == 200, response.text


def add_channel(conn, slug, *, account_id=None, visibility="public") -> int:
    return conn.execute(
        "INSERT INTO channels (slug, account_id, title, criteria_text, visibility, created_at, updated_at) "
        "VALUES (?, ?, ?, 'kalıp', ?, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        (slug, account_id, slug.title(), visibility),
    ).lastrowid


def add_story(conn, channel_id: int, title: str, decided_at: str) -> int:
    story_id = conn.execute(
        "INSERT INTO stories (title_en, title_norm, first_seen_at, last_seen_at, status) "
        "VALUES (?, ?, ?, ?, 'tracked')",
        (title, title.lower(), decided_at, decided_at),
    ).lastrowid
    conn.execute(
        "INSERT INTO channel_stories (channel_id, story_id, matched, matched_by, score, decided_at) "
        "VALUES (?, ?, 1, 'llm', 7, ?)",
        (channel_id, story_id, decided_at),
    )
    return story_id


def test_anonymous_can_read_public_channels(client, db):
    channel_id = add_channel(db, "yapay-zeka")
    add_story(db, channel_id, "Model released", "2026-01-01T10:00:00Z")
    assert client.get("/api/v1/health").json() == {"ok": True}
    listing = client.get("/api/v1/channels")
    assert listing.status_code == 200
    assert [c["slug"] for c in listing.json()["items"]] == ["yapay-zeka"]
    stories = client.get("/api/v1/channels/yapay-zeka/stories")
    assert stories.status_code == 200
    assert len(stories.json()["items"]) == 1


def test_anonymous_cannot_subscribe(client, db):
    add_channel(db, "yapay-zeka")
    response = client.put("/api/v1/channels/yapay-zeka/subscription")
    assert response.status_code == 401
    assert response.json() == {"code": "auth_required", "detail": "Bu işlem için giriş yapın."}


def test_subscription_fills_personal_feed(client, db):
    channel_id = add_channel(db, "yapay-zeka")
    add_story(db, channel_id, "Model released", "2026-01-01T10:00:00Z")
    login(client, "okur@example.com")
    assert client.put("/api/v1/channels/yapay-zeka/subscription").json() == {"subscribed": True}
    feed = client.get("/api/v1/me/feed").json()
    assert [item["title"] for item in feed["items"]] == ["Model released"]
    assert feed["items"][0]["channels"] == [{"slug": "yapay-zeka", "title": "Yapay-Zeka"}]
    assert client.delete("/api/v1/channels/yapay-zeka/subscription").json() == {"subscribed": False}


def test_private_agent_of_another_user_is_not_found(client, db):
    login(client, "sahip@example.com")
    owner_account = db.execute("SELECT account_id FROM account_members").fetchone()[0]
    channel_id = add_channel(db, "gizli-ajan", account_id=owner_account, visibility="private")
    story_id = add_story(db, channel_id, "Secret match", "2026-01-01T10:00:00Z")
    assert client.get("/api/v1/channels/gizli-ajan").status_code == 200

    client.cookies.clear()
    login(client, "baskasi@example.com")
    hidden = client.get("/api/v1/channels/gizli-ajan")
    assert hidden.status_code == 404 and hidden.json()["code"] == "not_found"
    assert client.get(f"/api/v1/stories/{story_id}").status_code == 404
    assert client.patch("/api/v1/agents/gizli-ajan", json={"status": "paused"}).status_code == 404
    assert client.delete("/api/v1/agents/gizli-ajan").status_code == 404
    client.cookies.clear()
    assert client.get("/api/v1/channels/gizli-ajan").status_code == 404


def test_cursor_pagination_has_no_duplicates(client, db):
    channel_id = add_channel(db, "yapay-zeka")
    for n in range(45):
        # Aynı saniyede karar verilmiş hikâyeler de sayfalar arasında tekrar etmemeli.
        add_story(db, channel_id, f"Story {n}", f"2026-01-01T10:{n // 3:02d}:00Z")
    seen: list[int] = []
    cursor = None
    for _ in range(10):
        params = {"limit": 10} | ({"cursor": cursor} if cursor else {})
        page = client.get("/api/v1/channels/yapay-zeka/stories", params=params).json()
        seen += [item["id"] for item in page["items"]]
        cursor = page.get("next_cursor")
        if not cursor:
            break
    assert len(seen) == 45
    assert len(set(seen)) == 45


def test_cross_site_mutation_is_rejected(client, db):
    add_channel(db, "yapay-zeka")
    login(client, "okur@example.com")
    response = client.put("/api/v1/channels/yapay-zeka/subscription", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    ok = client.put("/api/v1/channels/yapay-zeka/subscription", headers={"Origin": WEB})
    assert ok.status_code == 200


def test_admin_routes_need_admin_role(client):
    login(client, "okur@example.com")
    assert client.get("/api/v1/admin/overview").status_code == 403
    client.cookies.clear()
    login(client, "yonetici@example.com")
    overview = client.get("/api/v1/admin/overview")
    assert overview.status_code == 200
    assert "llm_usage" in overview.json()


def test_agent_flow_with_quota(client, db, clock):
    login(client, "okur@example.com")
    first = client.post("/api/v1/agents/discover", json={"url": "https://site.example"})
    assert first.status_code == 202
    job_id = first.json()["job_id"]
    # Önceki adım bitmeden önizleme istenemez.
    early = client.post("/api/v1/agents/preview", json={"discover_job_id": job_id, "criteria": "yatırım haberleri"})
    assert early.status_code == 409

    discovery = {
        "feed": {"url": "https://site.example/rss", "kind": "feed", "title": "Site"},
        "site": "site.example", "lang": "tr", "entries": [],
    }
    with tx(db):
        jobs.finish(db, job_id, discovery, clock.now())
    preview = client.post("/api/v1/agents/preview", json={"discover_job_id": job_id, "criteria": "yatırım haberleri"})
    assert preview.status_code == 202
    preview_id = preview.json()["job_id"]
    result = {
        "criteria_text": "yatırım haberleri", "criteria_norm": "yatırım haberleri", "keywords": ["yatirim"],
        "gate_mode": "keywords", "entries": [], "matched": 0,
        "discovery": {key: discovery[key] for key in ("feed", "site", "lang")},
    }
    with tx(db):
        jobs.finish(db, preview_id, result, clock.now())

    created = client.post("/api/v1/agents", json={"preview_job_id": preview_id, "title": "Yatırımlar"})
    assert created.status_code == 201, created.text
    agents = client.get("/api/v1/agents").json()["items"]
    assert [a["title"] for a in agents] == ["Yatırımlar"]
    # Ajan sahibinin akışına abone olarak eklenir.
    assert client.get("/api/v1/me/subscriptions").json()["items"][0]["title"] == "Yatırımlar"

    # Başkası bu işlerin sonucunu göremez.
    client.cookies.clear()
    login(client, "baskasi@example.com")
    assert client.get(f"/api/v1/jobs/{preview_id}").status_code == 404


def test_discover_quota_is_enforced(client, db, clock):
    login(client, "okur@example.com")
    account_id = db.execute("SELECT account_id FROM account_members").fetchone()[0]
    with tx(db):
        db.execute(
            "INSERT INTO account_usage (account_id, day, metric, count) VALUES (?, ?, 'discover', 999)",
            (account_id, clock.now().date().isoformat()),
        )
    response = client.post("/api/v1/agents/discover", json={"url": "https://site.example"})
    assert response.status_code == 429
    assert response.json()["code"] == "quota_exceeded"


def test_validation_errors_are_friendly(client):
    login(client, "okur@example.com")
    response = client.post("/api/v1/agents/discover", json={})
    assert response.status_code == 422
    body = response.json()
    assert body["detail"] == "Gönderilen bilgiler eksik ya da hatalı."
    assert json.dumps(body).find("Traceback") == -1


def test_dev_login_is_closed_outside_local(settings, db_path, clock):
    prod = settings.model_copy(update={"environment": "production"})
    app = create_app(prod, connect_fn=lambda: connect(db_path), clock=clock)
    client = TestClient(app)
    assert client.post("/api/v1/auth/dev-login", json={"email": "a@example.com"}).status_code == 404
