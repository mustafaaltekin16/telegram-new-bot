from datetime import timedelta

from newsbot.collect import RawItem
from newsbot.db import tx
from newsbot.ingest import ingest_items


def raw(ext_id, title, *, url=None, age_hours=1.0, now=None, **kwargs):
    return RawItem(
        external_id=ext_id,
        url=url or f"https://lab.example/{ext_id}",
        title=title,
        published_at=now - timedelta(hours=age_hours),
        **kwargs,
    )


def ingest(conn, app, clock, source_id, items):
    with tx(conn):
        return ingest_items(conn, app.source(source_id), items, app, clock.now())


def statuses(conn, source_id=None):
    query = "SELECT external_id, status, no_instant FROM items"
    rows = conn.execute(query + (" WHERE source_id = ?" if source_id else ""), (source_id,) if source_id else ())
    return {row["external_id"]: (row["status"], row["no_instant"]) for row in rows}


def bootstrap(conn, app, clock, source_id):
    """Kaynağı boş bir ilk çekimle 'görülmüş' yapar."""
    ingest(conn, app, clock, source_id, [])


def test_first_fetch_only_processes_few_recent_items_without_instant(conn, app, clock):
    now = clock.now()
    items = [raw(f"new{i}", f"Fresh story number {i}00", age_hours=i + 1, now=now) for i in range(8)]
    items += [raw(f"old{i}", f"Old story number {i}99", age_hours=100 + i, now=now) for i in range(40)]

    stats = ingest(conn, app, clock, "official", items)

    result = statuses(conn)
    pending = [key for key, (status, _) in result.items() if status == "pending_triage"]
    assert sorted(pending) == ["new0", "new1", "new2", "new3", "new4"]  # en yeni 5
    assert all(result[key] == ("pending_triage", 1) for key in pending)  # anlık bildirim olamaz
    assert stats.by_status["bootstrap"] == 43
    assert not stats.flood


def test_second_fetch_treats_new_items_normally(conn, app, clock):
    bootstrap(conn, app, clock, "official")
    ingest(conn, app, clock, "official", [raw("a", "Brand new announcement 77", now=clock.now())])
    assert statuses(conn)["a"] == ("pending_triage", 0)


def test_known_item_is_not_inserted_twice_and_metrics_update(conn, app, clock):
    bootstrap(conn, app, clock, "hn")
    item = raw("1", "Some HN story 5000", now=clock.now(), metrics={"points": 160})
    ingest(conn, app, clock, "hn", [item])
    item.metrics = {"points": 700}
    stats = ingest(conn, app, clock, "hn", [item])

    assert stats.new == 0
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert '"points": 700' in conn.execute("SELECT metrics FROM items").fetchone()[0]


def test_same_url_from_second_source_becomes_url_dup(conn, app, clock):
    bootstrap(conn, app, clock, "official")
    bootstrap(conn, app, clock, "hn")
    now = clock.now()
    ingest(conn, app, clock, "official", [raw("post", "Lab ships Model 9", url="https://lab.example/model-9", now=now)])
    ingest(conn, app, clock, "hn", [raw("555", "Model 9 is out", url="https://www.lab.example/model-9/?utm_source=hn", now=now)])

    assert statuses(conn, "hn")["555"][0] == "url_dup"
    original_id = conn.execute("SELECT id FROM items WHERE external_id = 'post'").fetchone()[0]
    assert conn.execute("SELECT dup_of FROM items WHERE external_id = '555'").fetchone()[0] == original_id


def test_flood_guard_marks_everything_seen(conn, app, clock):
    bootstrap(conn, app, clock, "official")
    now = clock.now()
    items = [raw(f"x{i}", f"Reappearing story {i}000", now=now) for i in range(30)]

    stats = ingest(conn, app, clock, "official", items)

    assert stats.flood
    assert {status for status, _ in statuses(conn).values()} == {"bootstrap"}


def test_old_filtered_and_rollup_items(conn, app, clock):
    for source_id in ("official", "releases"):
        bootstrap(conn, app, clock, source_id)
    now = clock.now()
    ingest(conn, app, clock, "official", [raw("old", "Very old post 12", age_hours=200, now=now)])
    ingest(conn, app, clock, "releases", [raw("v1", "v1.2.3", url="https://github.com/lab/cli/releases/v1.2.3", now=now)])

    assert statuses(conn)["old"][0] == "expired"
    assert statuses(conn)["v1"][0] == "held_rollup"


def test_link_outside_allowed_hosts_is_filtered(conn, app, clock):
    source = app.source("official").model_copy(update={"allowed_link_hosts": ["lab.example"]})
    with tx(conn):
        ingest_items(conn, source, [], app, clock.now())
        ingest_items(
            conn, source, [raw("evil", "Lab announcement 42", url="https://evil.example/phish", now=clock.now())],
            app, clock.now(),
        )
    assert statuses(conn)["evil"][0] == "filtered"


def test_future_or_missing_date_counts_as_now(conn, app, clock):
    bootstrap(conn, app, clock, "official")
    item = RawItem(external_id="nodate", url="https://lab.example/nodate", title="Undated post 31", published_at=None)
    future = raw("future", "Post from the future 32", age_hours=-48, now=clock.now())
    ingest(conn, app, clock, "official", [item, future])
    assert statuses(conn)["nodate"][0] == "pending_triage"
    assert statuses(conn)["future"][0] == "pending_triage"
