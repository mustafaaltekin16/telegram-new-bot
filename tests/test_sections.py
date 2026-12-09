"""Bölümler, etiketler ve yapılandırmadan üretilen sınıflandırma şeması."""

from pathlib import Path

import pytest
from conftest import make_app
from pydantic import ValidationError
from test_ingest import bootstrap, ingest, raw

from newsbot.config import AppConfig, ScoringConfig, SourceConfig, load_config
from newsbot.llm.prompts import build_triage_system
from newsbot.llm.schemas import TriageBatch, triage_schema
from newsbot.llm.triage import MAX_REQUESTS_PER_BATCH, pending_items, run_triage, should_fire
from newsbot.stories import recent_stories, valid_tags

CONFIG_DIR = Path(__file__).parent.parent / "config"


# --- yapılandırma ------------------------------------------------------------


def test_shipped_config_loads_and_is_consistent():
    app = load_config(CONFIG_DIR)
    assert {"ai_models", "ai_dev", "software", "cloud_devops", "security", "industry"} == set(app.section_ids)
    assert app.audience and "\n" not in app.audience
    assert len(app.tags) == len(set(app.tags))
    assert all(source.section_hint is None or app.section(source.section_hint) for source in app.sources)


def test_unknown_section_hint_is_rejected():
    app = make_app()
    bad = SourceConfig(id="x", name="X", kind="feed", url="https://x.example/feed", group="x", section_hint="sports")
    with pytest.raises(ValidationError, match="section_hint"):
        AppConfig(sources=[bad], scoring=ScoringConfig(), sections=app.sections)


@pytest.mark.parametrize("tag", ["c++", "node.js", "Python", "#python", "x"])
def test_tags_that_cannot_be_hashtags_are_rejected(tag):
    app = make_app()
    with pytest.raises(ValidationError, match="etiket"):
        AppConfig(sources=[], scoring=ScoringConfig(), sections=app.sections, tags=[tag])


def test_misspelled_scoring_key_fails_at_startup():
    with pytest.raises(ValidationError):
        ScoringConfig(digest_treshold=7)


# --- şema ve prompt ----------------------------------------------------------


def test_triage_schema_limits_section_to_configured_ids(app):
    schema = triage_schema(app.section_ids)
    assert issubclass(schema, TriageBatch) and schema.__name__ == "TriageBatch"
    item_schema = schema.model_json_schema()["$defs"]["TriageItem"]
    assert item_schema["properties"]["section"]["enum"] == list(app.section_ids)
    # Alan sırası korunur: gerekçe puandan önce gelir.
    names = list(item_schema["properties"])
    assert names.index("reason") < names.index("importance") and names.index("event_type") < names.index("section")

    answer = '{"items": [{"id": "I1", "relevant": true, "event_type": "other", "section": "%s", "reason": "r", "importance": 5}]}'
    assert schema.model_validate_json(answer % "security").items[0].section == "security"
    with pytest.raises(ValidationError):
        schema.model_validate_json(answer % "sports")


def test_triage_prompt_lists_every_section_and_tag(app):
    prompt = build_triage_system(app)
    for section in app.sections:
        assert f"- {section.id}: {section.description}" in prompt
    assert "python, kubernetes, claude" in prompt and "Test audience." in prompt


def test_valid_tags_keeps_only_known_tags_and_at_most_two(app):
    assert valid_tags(["#Python", "rust", "kubernetes", "python", "claude"], app) == ["python", "kubernetes"]
    assert valid_tags([], app) == []


# --- triage ------------------------------------------------------------------


async def test_story_gets_section_and_cleaned_tags_and_hint_reaches_model(conn, app, clock, llm, backend):
    app.source("blog").section_hint = "software"
    bootstrap(conn, app, clock, "blog")
    ingest(conn, app, clock, "blog", [raw("b1", "Zephyr runtime 9 ships", url="https://blog.example/z", now=clock.now())])
    backend.triage_script = {
        "Zephyr runtime 9 ships": {"section": "software", "tags": ["python", "made_up", "claude", "kubernetes"]},
    }

    await run_triage(conn, llm, app, clock, force=True)

    story = conn.execute("SELECT section, tags FROM stories").fetchone()
    assert story["section"] == "software" and story["tags"] == '["python", "claude"]'
    assert backend.calls[0][1]["ITEMS"][0]["section_hint"] == "software"


async def test_unknown_section_from_model_is_invalid_output_not_a_story(conn, app, clock, llm, backend):
    bootstrap(conn, app, clock, "blog")
    ingest(conn, app, clock, "blog", [raw("b1", "Zephyr runtime 9 ships", url="https://blog.example/z", now=clock.now())])
    backend.triage_script = {"Zephyr runtime 9 ships": {"section": "sports"}}

    stats = await run_triage(conn, llm, app, clock, force=True)

    assert stats.failed == 1 and conn.execute("SELECT COUNT(*) FROM stories").fetchone()[0] == 0


async def test_invalid_output_costs_a_bounded_number_of_requests(conn, app, clock, llm, backend):
    bootstrap(conn, app, clock, "blog")
    app.source("blog").daily_cap = 50
    items = [raw(f"b{i}", f"Unique post {i}{i}{i}3", url=f"https://blog.example/{i}", now=clock.now()) for i in range(20)]
    ingest(conn, app, clock, "blog", items)
    backend.raw_response = "not json"

    stats = await run_triage(conn, llm, app, clock, force=True)

    assert stats.failed == 20
    assert len(backend.calls) == MAX_REQUESTS_PER_BATCH  # sınır olmasa 39 istek giderdi


def test_official_item_waits_for_configured_minutes(conn, app, clock):
    app.scoring.triage_tier1_wait_minutes = 10
    bootstrap(conn, app, clock, "official")
    ingest(conn, app, clock, "official", [raw("o1", "Official announcement 5522", now=clock.now())])
    assert not should_fire(pending_items(conn, app, clock.now()), app, clock.now())
    clock.advance(minutes=11)
    assert should_fire(pending_items(conn, app, clock.now()), app, clock.now())


def _story(conn, title, status, seen):
    from newsbot.normalize import normalize_title

    conn.execute(
        "INSERT INTO stories (title_en, title_norm, status, first_seen_at, last_seen_at) VALUES (?, ?, ?, ?, ?)",
        (title, normalize_title(title), status, seen, seen),
    )


def test_recent_stories_are_prefiltered_by_shared_distinctive_token(conn, app, clock):
    from newsbot.clock import to_iso
    from newsbot.normalize import normalize_title

    now = to_iso(clock.now())
    _story(conn, "Orion 5 flagship model", "archived", now)
    _story(conn, "Orion 5 pricing explained", "posted", now)
    _story(conn, "Kestrel database 2.0 released", "posted", now)
    app.scoring.recent_stories_in_prompt = 5

    batch = [normalize_title("Why Orion 5 matters for agents")]
    titles = [row["title_en"] for row in recent_stories(conn, clock.now(), app.scoring, batch)]

    # Yalnızca ortak ayırt edici kelimesi olanlar; paylaşılmış hikâye önce.
    assert titles == ["Orion 5 pricing explained", "Orion 5 flagship model"]
    assert len(recent_stories(conn, clock.now(), app.scoring)) == 3  # filtre verilmezse hepsi
