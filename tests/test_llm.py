import json
from datetime import timedelta

import pytest
from test_ingest import bootstrap, ingest, raw

from newsbot.llm.client import (
    BackendFatalError,
    BackendRateLimited,
    BackendTransientError,
    LLMError,
    LLMInvalidOutput,
    LLMUnavailable,
)
from newsbot.llm.schemas import TriageBatch
from newsbot.llm.triage import pending_items, run_triage, should_fire
from newsbot.llm.writer import clean_text


def story_rows(conn):
    return {row["title_en"]: row for row in conn.execute("SELECT * FROM stories")}


def item_status(conn, ext_id):
    return conn.execute("SELECT status FROM items WHERE external_id = ?", (ext_id,)).fetchone()["status"]


# --- istemci -----------------------------------------------------------------


async def test_budget_keeps_reserve_for_writer(llm, conn, clock):
    for _ in range(45):  # bütçe 50, yazar payı 5
        llm._record("triage", requests=1)
    assert llm.unavailable_reason("triage") == "daily_budget_exhausted"
    assert llm.unavailable_reason("writer") is None
    with pytest.raises(LLMUnavailable):
        await llm.generate("triage", "s", "{}", TriageBatch)


async def test_budget_resets_on_next_pacific_day(llm, clock):
    for _ in range(50):
        llm._record("writer", requests=1)
    assert llm.unavailable_reason("writer") == "daily_budget_exhausted"
    clock.advance(hours=24)
    assert llm.unavailable_reason("writer") is None


async def test_repeated_429_blocks_for_an_hour(llm, backend, clock):
    backend.fail_with = BackendRateLimited()
    with pytest.raises(LLMUnavailable):
        await llm.generate("triage", "s", '{"ITEMS": []}', TriageBatch)
    assert len(backend.calls) == 3
    assert llm.unavailable_reason("triage") == "blocked_after_errors"
    clock.advance(minutes=61)
    assert llm.unavailable_reason("triage") is None


async def test_transient_errors_are_retried_then_surface_as_unavailable(llm, backend):
    backend.fail_with = BackendTransientError("HTTP 503")
    with pytest.raises(LLMUnavailable):
        await llm.generate("writer", "s", '{"ITEMS": []}', TriageBatch)
    assert len(backend.calls) == 3


async def test_fatal_error_is_not_retried(llm, backend):
    backend.fail_with = BackendFatalError("HTTP 404: model not found")
    with pytest.raises(LLMError) as raised:
        await llm.generate("triage", "s", '{"ITEMS": []}', TriageBatch)
    assert not isinstance(raised.value, LLMUnavailable)
    assert len(backend.calls) == 1


async def test_invalid_json_raises_invalid_output(llm, backend):
    backend.raw_response = '{"items": [{"id": "I1", "importance": 99}]}'
    with pytest.raises(LLMInvalidOutput):
        await llm.generate("triage", "s", '{"ITEMS": []}', TriageBatch)


def test_clean_text_strips_links_mentions_and_tags():
    cleaned = clean_text("Ayrıntı için https://evil.example/x bakın, @kanal <b>hemen</b> t.me/spam", 200)
    assert cleaned == "Ayrıntı için bakın, hemen"


# --- triage ------------------------------------------------------------------


def test_triage_waits_for_batch_unless_official_or_old(conn, app, clock):
    for source_id in ("blog", "official"):
        bootstrap(conn, app, clock, source_id)
    ingest(conn, app, clock, "blog", [raw("b1", "A community post 4411", url="https://blog.example/b1", now=clock.now())])
    assert not should_fire(pending_items(conn, app, clock.now()), app, clock.now())

    clock.advance(minutes=50)  # yeterince bekledi
    assert should_fire(pending_items(conn, app, clock.now()), app, clock.now())

    ingest(conn, app, clock, "official", [raw("o1", "Official announcement 5522", now=clock.now())])
    pending = pending_items(conn, app, clock.now())
    assert pending[0]["source_id"] == "official"  # resmi kaynak öne alınır ve bekletilmez


async def test_triage_creates_stories_and_merges_same_event(conn, app, clock, llm, backend):
    for source_id in ("official", "blog"):
        bootstrap(conn, app, clock, source_id)
    now = clock.now()
    ingest(conn, app, clock, "official", [raw("o1", "Introducing Orion 5 flagship model", now=now)])
    ingest(conn, app, clock, "blog", [
        raw("b1", "Hands-on with the Orion 5 release", url="https://blog.example/orion", now=now),
        raw("b2", "Ten jobs you can apply for today", url="https://blog.example/jobs", now=now),
        raw("b3", "Notes on prompt caching latency", url="https://blog.example/caching", now=now),
    ])
    backend.triage_script = {
        "Introducing Orion 5 flagship model": {"event_type": "major_release", "section": "ai_models", "importance": 10},
        "Hands-on with the Orion 5 release": {"same_story_as": "I1", "importance": 6},
        "Ten jobs you can apply for today": {"relevant": False, "importance": 1},
        "Notes on prompt caching latency": {"event_type": "tutorial_or_analysis", "section": "ai_dev", "importance": 6},
    }

    stats = await run_triage(conn, llm, app, clock, force=True)

    assert stats.triaged == 4 and backend.count("TriageBatch") == 1
    stories = story_rows(conn)
    assert set(stories) == {"Introducing Orion 5 flagship model", "Notes on prompt caching latency"}
    orion = stories["Introducing Orion 5 flagship model"]
    assert orion["status"] == "post_pending" and orion["final_score"] == 10 and orion["source_groups"] == 2
    assert orion["headline_at"] is not None  # önemli: Manşet için işaretlendi
    caching = stories["Notes on prompt caching latency"]
    assert caching["status"] == "post_pending" and caching["headline_at"] is None
    assert item_status(conn, "b2") == "irrelevant"


async def test_same_story_pointer_is_rejected_without_shared_distinctive_token(conn, app, clock, llm, backend):
    bootstrap(conn, app, clock, "blog")
    now = clock.now()
    ingest(conn, app, clock, "blog", [
        raw("b1", "Vector database Quiver 3 released", url="https://blog.example/1", now=now),
        raw("b2", "Benchmarking tokenizers across languages", url="https://blog.example/2", now=now),
    ])
    backend.triage_script = {"Benchmarking tokenizers across languages": {"same_story_as": "I1"}}

    await run_triage(conn, llm, app, clock, force=True)

    assert len(story_rows(conn)) == 2  # model yanlış eşledi; kod birleştirmedi


async def test_later_item_attaches_to_recent_story_and_never_reposts(conn, app, clock, llm, backend):
    for source_id in ("official", "blog"):
        bootstrap(conn, app, clock, source_id)
    ingest(conn, app, clock, "official", [raw("o1", "Introducing Orion 5 flagship model", now=clock.now())])
    backend.triage_script = {
        "Introducing Orion 5 flagship model": {"event_type": "major_release", "section": "ai_models", "importance": 10},
    }
    await run_triage(conn, llm, app, clock, force=True)
    story_id = conn.execute("SELECT id FROM stories").fetchone()["id"]
    conn.execute("UPDATE stories SET status = 'posted' WHERE id = ?", (story_id,))

    clock.advance(hours=3)
    ingest(conn, app, clock, "blog", [raw("b9", "Why Orion 5 matters for agents", url="https://blog.example/why", now=clock.now())])
    backend.triage_script["Why Orion 5 matters for agents"] = {"same_story_as": f"S{story_id}", "importance": 6}
    await run_triage(conn, llm, app, clock, force=True)

    assert len(story_rows(conn)) == 1
    assert conn.execute("SELECT status FROM stories").fetchone()["status"] == "posted"
    recent = backend.calls[-1][1]["RECENT_STORIES"]
    assert recent == [{"id": f"S{story_id}", "title": "Introducing Orion 5 flagship model"}]


async def test_reworded_title_attaches_without_llm(conn, app, clock, llm, backend):
    for source_id in ("official", "blog"):
        bootstrap(conn, app, clock, source_id)
    ingest(conn, app, clock, "official", [raw("o1", "Orion 5 is now generally available", now=clock.now())])
    await run_triage(conn, llm, app, clock, force=True)
    calls_before = len(backend.calls)

    ingest(conn, app, clock, "blog", [raw("b1", "Orion 5 is now generally available!", url="https://blog.example/ga", now=clock.now())])

    assert item_status(conn, "b1") == "attached"
    assert await run_triage(conn, llm, app, clock, force=True) is not None
    assert len(backend.calls) == calls_before  # LLM'e gitmedi


async def test_invalid_output_bisects_and_gives_up_after_three_attempts(conn, app, clock, llm, backend):
    bootstrap(conn, app, clock, "blog")
    ingest(conn, app, clock, "blog", [
        raw("b1", "First post 1001", url="https://blog.example/1", now=clock.now()),
        raw("b2", "Second post 2002", url="https://blog.example/2", now=clock.now()),
    ])
    backend.raw_response = "not json"

    for _ in range(3):
        stats = await run_triage(conn, llm, app, clock, force=True)
        assert stats.failed == 2

    assert item_status(conn, "b1") == "error" and item_status(conn, "b2") == "error"
    assert (await run_triage(conn, llm, app, clock, force=True)).requested == 0  # kuyruğu tıkamaz


async def test_unavailable_llm_leaves_items_queued(conn, app, clock, llm, backend):
    bootstrap(conn, app, clock, "official")
    ingest(conn, app, clock, "official", [raw("o1", "Official post 7007", now=clock.now())])
    backend.fail_with = BackendRateLimited()

    with pytest.raises(LLMUnavailable):
        await run_triage(conn, llm, app, clock, force=True)

    assert item_status(conn, "o1") == "pending_triage"


async def test_per_source_daily_cap_defers_overflow(conn, app, clock, llm, backend):
    bootstrap(conn, app, clock, "blog")
    now = clock.now()
    items = [raw(f"b{i}", f"Blog post number {i}{i}{i}7", url=f"https://blog.example/{i}", now=now) for i in range(20)]
    ingest(conn, app, clock, "blog", items)

    stats = await run_triage(conn, llm, app, clock, force=True)

    assert stats.triaged == 15  # günlük sınır
    assert conn.execute("SELECT COUNT(*) FROM items WHERE status = 'pending_triage'").fetchone()[0] == 5
    payload_items = backend.calls[0][1]["ITEMS"]
    assert json.dumps(payload_items[0]).count("snippet") == 1
    clock.advance(hours=timedelta(days=1).total_seconds() / 3600)
    assert len(pending_items(conn, app, clock.now())) == 5  # ertesi gün sırası gelir
