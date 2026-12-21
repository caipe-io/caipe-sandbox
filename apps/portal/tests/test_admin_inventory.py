import asyncio
import time
from unittest.mock import Mock
from uuid import UUID, uuid4

import sqlalchemy as sa

import test_admin
import test_storage
from test_portal import BASE, HEADERS, OTHER, OWNER
from test_storage import create

from portal.activity import Activity
from portal.storage import ScheduledUpdate
from portal.storage.inventory import Page
from portal.storage.schema import sandboxes

admin_setup = test_admin.admin_setup
database = test_storage.database
store = test_storage.store


def test_inventory_and_activity_access(admin_setup, monkeypatch):
    browser, service, _ = admin_setup
    service.create(OWNER)
    service.create(OTHER)
    bob = {**HEADERS, "Cookie": "session=bob"}
    path = BASE + "/admin/sandboxes"
    observe = Mock(wraps=service._observe)
    monkeypatch.setattr(service, "_observe", observe)
    page = browser.get(path, params={"limit": 1, "q": OTHER}, headers=HEADERS).json()
    assert observe.call_count == 1
    assert page["fleet"]["total"] == 2 and page["page"]["matching"] == 1
    (row,) = page["sandboxes"]
    assert row["owner"] == OTHER and row["activity"]["last"] is None
    (own,) = browser.get(BASE + "/sandboxes", headers=HEADERS).json()["sandboxes"]
    assert own["can_view_activity"]
    service.metadata.save_sandbox_control(
        UUID(row["portal_id"]), {"disabled": True}, expected_revision=row["revision"]
    )
    stale = browser.delete(
        path + "/" + row["portal_id"],
        headers=HEADERS,
        params={
            "namespace": row["namespace"],
            "uid": row["uid"],
            "revision": row["resource_version"],
        },
    )
    assert stale.status_code == 409
    activity = BASE + "/sandboxes/{}/activity"
    assert (
        browser.get(activity.format(own["portal_id"]), headers=bob).status_code == 404
    )
    for headers in (bob, HEADERS):
        detail = browser.get(activity.format(row["portal_id"]), headers=headers)
        assert (
            detail.status_code == 200 and detail.headers["Cache-Control"] == "no-store"
        )
        assert detail.json()["ports"] == []
    ids = [row["portal_id"], str(uuid4()), own["portal_id"]]
    selected = path + "/selection"
    assert browser.post(selected, headers=bob, json={"ids": ids}).status_code == 403
    result = browser.post(selected, headers=HEADERS, json={"ids": ids}).json()
    assert [r["portal_id"] for r in result["sandboxes"]] == ids
    assert result["sandboxes"][1]["missing"]
    for invalid in ([], ids * 2, [str(uuid4()) for _ in range(51)]):
        assert (
            browser.post(selected, headers=HEADERS, json={"ids": invalid}).status_code
            == 422
        )
    for invalid in ({"after": "broken"}, {"limit": 51}):
        assert browser.get(path, headers=HEADERS, params=invalid).status_code == 422


def test_pages_metrics_and_filters(store):
    ports = [
        {"port": 8000},
        {"port": 8080, "sharing": {"mode": "link"}},
        {"port": 8888, "sharing": {"mode": "link"}},
    ]
    first = create(
        store,
        manifest={"integrations": {"exposedPorts": {"ports": ports}}},
        profile_snapshot={"id": "engineering", "revision": "old"},
    )
    second = create(
        store,
        name="next-example",
        profile_snapshot={"id": "engineering", "revision": "new"},
    )
    first_id = str(first.id)
    writers = [Activity(store), Activity(store)]
    for writer in writers:
        writer.record(first_id, "terminal", actor="user")
        writer.record(first_id, "mcp", actor="agent")
        rows = list(writer.rows.values())
        store.save_activity(rows)
        store.save_activity(rows)
    summary = writers[0].summaries([first])[first_id]
    assert summary["opens"] == summary["calls"] == 2
    assert summary["terminal"]["actor"] == "user"
    assert summary["mcp"]["actor"] == "agent"
    assert (
        store.activity_summaries([first_id], int(time.time()) + 90000)[first_id][
            "calls"
        ]
        == 0
    )

    def read(**opts):
        return store.admin_records(
            page=Page(limit=1, **opts),
            revisions={"engineering": "new"},
            mcp=True,
            max_delay=48,
        )

    for opts in ({"ports": "private"}, {"ports": "link"}, {"update": ["available"]}):
        records, result = read(**opts)
        assert result["fleet"] == {"total": 2, "link_ports": 2}
        assert result["page"]["matching"] == 1
        assert records[0].id == first.id
    assert not read(ports="people")[0]
    for sort in (
        "created",
        "owner",
        "profile",
        "name",
        "ports",
        "update",
        "last",
        "mcp",
        "terminal",
        "opens",
        "calls",
        "traffic",
    ):
        for direction in ("asc", "desc"):
            page, data = read(sort=sort, direction=direction)
            other, end = read(
                sort=sort, direction=direction, after=data["page"]["next_after"]
            )
            assert {page[0].id, other[0].id} == {first.id, second.id}
            assert not end["page"]["next_after"]
            if sort in {"last", "terminal", "mcp"}:
                assert page[0].id == first.id


def test_scheduled_filters_and_retired_exposures(store):
    record = create(store, profile_snapshot={"id": "engineering", "revision": "old"})

    def current():
        return store.get_sandbox(record.id)

    now = time.time()
    plan = ScheduledUpdate(
        version=uuid4(),
        owner=record.owner,
        scheduled_for=now + 1000,
        latest_start=now + 2000,
        profile_revision="new",
        target_image=None,
        source="source",
        running=record.requested_mode == "running",
    )

    def matches(*states):
        rows, _ = store.admin_records(
            page=Page(update=list(states)),
            revisions={"engineering": "new"},
            max_delay=48,
            mcp=True,
        )
        return bool(rows)

    store.save_schedule(record.id, plan, expected_revision=current().revision)
    assert matches("scheduled") and not matches("available")
    assert matches("available", "scheduled")
    store.save_schedule(
        record.id,
        plan.model_copy(update={"review_required": True}),
        expected_revision=current().revision,
    )
    assert matches("available") and not matches("scheduled")

    def change(revision, enabled):
        store.save_exposed_port(
            record.id, 8080, revision, {"enabled": enabled}, current().revision
        )
        return store.exposed_port_entries(record.id)["8080"]["revision"]

    old = change("none", True)
    source = Activity(store)
    source.record(record.id, "app", exposure=old, error=True)
    source.record(record.id, "app", exposure=old)
    asyncio.run(source.flush())

    def summary():
        return source.summaries([record])[str(record.id)]

    assert summary()["ports"]["8080"] == {"requests": 2, "errors": 1}
    change(change(old, False), True)
    source.record(record.id, "app", exposure=old)
    asyncio.run(source.flush())
    assert summary()["requests"] == 0


def test_failed_activity_publish_replays_absolute_totals(store, monkeypatch):
    record = create(store)
    writer = Activity(store)
    writer.record(record.id, "terminal", actor="alice")
    original = store.save_activity

    def ambiguous_commit(rows):
        original(rows)
        raise RuntimeError()

    monkeypatch.setattr(store, "save_activity", ambiguous_commit)
    asyncio.run(writer.flush())
    assert writer.dirty and writer.incomplete_until > time.time()
    monkeypatch.setattr(store, "save_activity", original)
    asyncio.run(writer.flush())
    assert not writer.dirty
    assert writer.summaries([record])[str(record.id)]["opens"] == 1


def test_observation_cost_is_bounded_by_page_size(request, monkeypatch):
    # Seed without the portal lifespan's concurrent heartbeat and reconciliation writers.
    service, _ = test_admin.admin_store()
    request.addfinalizer(service.close)
    service.create(OWNER)
    with service.metadata._transaction(write=True) as conn:
        seed = conn.execute(sa.select(sandboxes)).mappings().one()
        conn.execute(
            sandboxes.insert(),
            [
                {
                    **seed,
                    "id": str(uuid4()),
                    "name": f"lab-{i}",
                    "native_key": None,
                    "native_reference": None,
                    "provider": "agentSandbox" if i % 2 else "openShell",
                }
                for i in range(999)
            ],
        )
    observe = Mock(wraps=service._observe)
    monkeypatch.setattr(service, "_observe", observe)
    page, summary = service.admin_page(Page(), True)
    assert summary["page"]["matching"] == 1000
    assert len(page) == observe.call_count == 25
    cursor = summary["page"]["next_after"]
    more, _ = service.admin_page(Page(after=cursor), True)
    assert observe.call_count == 50
    assert not {s.record.id for s in page}.intersection(s.record.id for s in more)
