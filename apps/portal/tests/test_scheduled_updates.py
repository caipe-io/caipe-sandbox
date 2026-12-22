"""Schedule from one client and reconcile without a browser or an OAuth session."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from portal import scheduled_updates as updates
from portal.app import create_app
from portal.mcp import updates as hints
from portal.storage import Conflict
from test_mcp import ISSUER, PUBLIC, URL, access, call_client
from test_openshell import runtime_class  # noqa: F401
from test_openshell_image_update import TARGET, catalog
from test_openshell_replacement import resize  # noqa: F401
from test_openshell_resize_preflight import stopped  # noqa: F401
from test_portal import BASE, HEADERS, OWNER, Omnigent


@pytest.fixture
def ready(resize, monkeypatch):
    store, vm, *_ = resize
    store.settings = replace(store.settings, reconcile_interval_seconds=30)
    catalog(store, TARGET)
    clock = [datetime.now(UTC).replace(microsecond=0)]
    monkeypatch.setattr(updates, "time", SimpleNamespace(time=lambda: clock[0].timestamp()))
    return store, vm, clock


def request(store, vm, due):
    current = store.get(vm.name, OWNER)
    data = updates.review(store, current, owner=True)
    assert data["can_schedule"], data.get("blocked")
    return updates.Request(**data["review"], scheduled_for=due)


def test_portal_schedule_survives_signout_and_claims_once(ready, resize):
    store, vm, clock = ready
    _, _, _, native, pvc, _ = resize
    uid = pvc["metadata"]["uid"]
    due = clock[0] + timedelta(hours=48)
    body = request(store, vm, due).model_dump(mode="json")
    path = f"{BASE}/sandboxes/{vm.record.id}/scheduled-update"
    with TestClient(create_app(store.settings, store, Omnigent())) as browser:
        assert browser.put(path, headers={**HEADERS, "Cookie": "session=bob"}, json=body).status_code == 404
        assert browser.put(path, headers=HEADERS, json={**body, "scheduled_for": "2027-01-01T10:00"}).status_code == 422
        result = browser.put(path, headers=HEADERS, json=body)
        assert result.status_code == 200, result.text
        assert datetime.fromisoformat(result.json()["latest_start"]) == due + timedelta(hours=48)
        assert browser.put(path, headers=HEADERS, json=body).status_code == 409
    record = store.metadata.get_sandbox(vm.record.id)
    assert not record.operation and record.scheduled_update
    assert not store.reconcile_resources()
    assert native.create_calls == 1
    clock[0] = due
    assert not store.reconcile_resources()
    claimed = store.metadata.get_sandbox(record.id)
    assert claimed.operation and not claimed.scheduled_update
    with pytest.raises(Conflict):
        updates.reconcile(store, record)
    with pytest.raises(HTTPException, match="Schedule changed"):
        updates.cancel(store, record.id, OWNER, updates.Cancel(schedule_version=record.scheduled_update.version))
    assert not store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert not final.record.operation and final.requested_mode == "Suspended"
    assert final.record.profile_snapshot["revision"] == body["profile_revision"]
    assert native.create_calls == 2 and uid == pvc["metadata"]["uid"]


@pytest.mark.parametrize("reason", ["expired", "shorter", "profile", "disk", "disabled", "mcp"])
def test_new_review_required_before_disruption(ready, resize, reason):
    store, vm, clock = ready
    _, _, _, native, pvc, _ = resize
    if reason == "mcp":
        store.settings = replace(store.settings, mcp_policy='{"enabled":true}')
        record = store.get(vm.name, OWNER).record
        store.metadata.save_mcp(record.id, {"enabled": True}, expected_revision=record.revision)
    due = clock[0] + timedelta(hours=2)
    updates.schedule(store, vm.record.id, OWNER, request(store, vm, due), via_mcp=reason == "mcp")
    record = store.metadata.get_sandbox(vm.record.id)
    clock[0] = due
    if reason == "expired":
        store.settings = replace(store.settings, scheduled_updates_max_delay_hours=72)
        clock[0] += timedelta(hours=48)
    elif reason == "shorter":
        store.settings = replace(store.settings, scheduled_updates_max_delay_hours=1)
        clock[0] += timedelta(hours=2)
    elif reason == "profile":
        catalog(store, TARGET[:-1] + "b")
    elif reason == "disk":
        pvc["metadata"]["uid"] = "different-volume"
    elif reason == "disabled":
        store.metadata.save_sandbox_control(record.id, {"disabled": True, "reason": "maintenance"},
                                            expected_revision=record.revision)
    elif reason == "mcp":
        revoked = store.metadata.save_mcp(record.id, {"enabled": False}, expected_revision=record.revision)
        store.metadata.save_mcp(record.id, {"enabled": True}, expected_revision=revoked.revision)
    assert not store.reconcile_resources()
    after = store.metadata.get_sandbox(record.id)
    assert not after.operation and after.scheduled_update.review_required
    assert native.create_calls == 1
    assert updates.status(store, after)["status"] == "review_required"


def test_reschedule_conflict_and_cancellation(ready):
    store, vm, clock = ready
    due = clock[0] + timedelta(hours=1)
    for invalid in [clock[0], clock[0] + timedelta(hours=48, seconds=1)]:
        with pytest.raises(HTTPException, match="window"):
            updates.schedule(store, vm.record.id, OWNER, request(store, vm, invalid))
    first = updates.schedule(store, vm.record.id, OWNER, request(store, vm, due))
    stale = store.metadata.get_sandbox(vm.record.id)
    second = updates.schedule(store, vm.record.id, OWNER, request(store, vm, due + timedelta(hours=1)))
    assert first["schedule_version"] != second["schedule_version"]
    with pytest.raises(HTTPException, match="Schedule changed"):
        updates.cancel(store, vm.record.id, OWNER, updates.Cancel(schedule_version=first["schedule_version"]))
    updates.cancel(store, vm.record.id, OWNER, updates.Cancel(schedule_version=second["schedule_version"]))
    clock[0] = due
    with pytest.raises(Conflict):
        updates.reconcile(store, stale)
    assert not store.reconcile_resources()
    assert not store.metadata.get_sandbox(vm.record.id).operation


@pytest.mark.parametrize("change", ["image", "profile", "command"])
def test_mcp_schedule_and_portal_cancel(ready, resize, change):
    store, vm, clock = ready
    profile_only = change == "profile"
    if change == "command":
        store.mode(vm.name, OWNER, "Running")
        catalog(store, vm.record.provider_manifest["spec"]["template"]["image"], extra=True)
    if profile_only:
        store.mode(vm.name, OWNER, "Running")
        vm = profile_change(store, vm, resize[2])
    record = store.get(vm.name, OWNER).record
    store.metadata.save_mcp(record.id, {"enabled": True}, expected_revision=record.revision)
    policy = {"enabled": True, "resource_url": URL, "issuer": ISSUER, "jwks_url": "http://localhost/jwks"}
    settings = replace(store.settings, mcp_policy=json.dumps(policy), origin="http://localhost",
                       session_secret="test-session-secret-" * 3)
    store.settings = settings
    app = create_app(settings, store, Omnigent())
    app.state.mcp.verifier.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"keys": [PUBLIC]}))
    )
    target = {"sandbox_id": str(record.id)}

    async def workflow(client):
        await client.initialize()
        tools = {t.name for t in (await client.list_tools()).tools}
        assert {hints.READ, *hints.WRITE} <= tools
        for name in ("get_sandbox", "get_sandbox_update"):
            result = await client.call_tool(name, target)
            data = result.structured_content
            assert not result.is_error, data
            assert data["metadata"]["notices"][0]["tool"] == "get_sandbox_update"
            assert json.loads(result.content[0].text) == data
            assert ("review" in data) == (name == hints.READ)
        if profile_only:
            assert data["can_schedule"] and "keeps running" in data["impact"]
            assert not data["review"]["requires_replacement"]
        if change == "command":
            assert data["review"]["requires_replacement"]
            assert data["summary"] == ["Startup command changed"]
            assert "Restarts" in data["impact"]
        args = {**target, "review": data["review"], "scheduled_for": (clock[0]+timedelta(hours=1)).isoformat()}
        saved = await client.call_tool("schedule_sandbox_update", args)
        assert not saved.is_error, saved.structured_content
        if change == "command":
            assert saved.structured_content["restart"]
            assert saved.structured_content["metadata"]["notices"][0]["kind"] == "restart"
        if profile_only:
            assert not saved.structured_content["restart"]
            assert saved.structured_content["metadata"]["notices"][0]["kind"] == "update"
        duplicate = await client.call_tool("schedule_sandbox_update", args)
        assert duplicate.is_error and duplicate.structured_content["metadata"] == {"notices": []}
        assert saved.structured_content["status"] == "scheduled"
        version = saved.structured_content["schedule_version"]
        cancelled = await client.call_tool("cancel_sandbox_update", {**target, "schedule_version": version})
        assert cancelled.structured_content["status"] == "cancelled"
        fresh = await client.call_tool(hints.READ, target)
        args["review"] = fresh.structured_content["review"]
        again = await client.call_tool("schedule_sandbox_update", args)
        return again.structured_content["schedule_version"]

    async def scenario():
        from test_portal import OTHER

        async def shared(client):
            await client.initialize()
            result = await client.call_tool(hints.READ, target)
            assert result.structured_content["available"] and "review" not in result.structured_content
            version = result.structured_content["scheduled_update"]["schedule_version"]
            denied = await client.call_tool("cancel_sandbox_update", {**target, "schedule_version": version})
            assert denied.is_error and denied.structured_content["metadata"] == {"notices": []}

        async with app.router.lifespan_context(app):
            version = await call_client(app, access(), workflow)
            current = store.metadata.get_sandbox(record.id)
            store.metadata.set_scope_grants(record.id, {OTHER: "shell"}, expected_revision=current.revision)
            await call_client(app, access(OTHER), shared)
            return version

    version = asyncio.run(scenario())
    with TestClient(create_app(store.settings, store, Omnigent())) as browser:
        response = browser.request("DELETE", f"{BASE}/sandboxes/{record.id}/scheduled-update",
                                   headers={**HEADERS, "Origin": settings.origin}, json={"schedule_version": version})
        assert response.status_code == 200, response.text
    assert not store.metadata.get_sandbox(record.id).scheduled_update


def profile_change(store, vm, kube):
    from portal.profiles import Profiles

    if vm.record.provider == "agentSandbox":
        cr = kube.items[vm.scope, vm.name]
        cr["status"] = {"conditions": [
            {"type": "Ready", "status": "True", "observedGeneration": cr["metadata"]["generation"]}
        ]}
    store.settings = replace(store.settings, reconcile_interval_seconds=30)
    raw = json.loads(store.settings.profiles)
    next(p for p in raw if p["id"] == vm.profile_snapshot["id"])["title"] = "New profile title"
    store.profiles = Profiles(replace(store.settings, profiles=json.dumps(raw)))
    current = store.get(vm.name, OWNER)
    assert store.status_view(current)["state"] == "Running"
    return current


@pytest.mark.parametrize("provider", ["agentSandbox", "openShell"])
def test_running_profile_update_keeps_native_workload(provider):
    from copy import deepcopy

    from test_openshell_volumes import storage_store
    from test_profiles import store_for

    if provider == "openShell":
        _, store, kube, _ = storage_store()
    else:
        store, kube = store_for()
    vm = profile_change(store, store.create(OWNER), kube)
    before = deepcopy(kube.items)
    changes = store.configuration(vm)["profile_changes"]
    body = {"uid": vm.uid, "revision": vm.record.revision, "profile_revision": changes["latest_revision"]}
    path = f"{BASE}/sandboxes/{vm.record.id}/profile-sync"
    with TestClient(create_app(store.settings, store, Omnigent())) as browser:
        assert browser.post(path, headers=HEADERS, json={**body, "uid":"stale"}).status_code == 409
        result = browser.post(path, headers=HEADERS, json=body)
        assert result.status_code == 200, result.text
        assert browser.post(path, headers=HEADERS, json=body).status_code == 409
    final = store.get(vm.name, OWNER)
    assert store.status_view(final)["state"] == "Running"
    assert final.profile_snapshot["revision"] == body["profile_revision"]
    assert final.record.manifest == vm.record.manifest and final.uid == vm.uid
    assert kube.items == before


@pytest.mark.parametrize("running", [False, True])
def test_agent_sandbox_scheduled_profile_sync_preserves_allocation(monkeypatch, running):
    from test_portal import suspended
    from test_profiles import store_for

    store, kube = store_for()
    vm = profile_change(store, store.create(OWNER), kube)
    if not running:
        store.mode(vm.name, OWNER, "Suspended")
        suspended(kube, vm.reference)
    due = datetime.now(UTC) + timedelta(minutes=15)
    approved = request(store, vm, due)
    saved = updates.schedule(store, vm.record.id, OWNER, approved)
    assert saved["restart"] is False
    current = store.get(vm.name, OWNER)
    review = updates.review(store, current, owner=True)
    assert ("keeps running" if running else "stays suspended") in review["impact"]
    assert hints.notice(store, current.record)["kind"] == "update"
    monkeypatch.setattr(updates, "time", SimpleNamespace(time=lambda: due.timestamp()))
    assert "Save work" not in hints.notice(store, current.record)["message"]
    assert not store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.profile_snapshot["revision"] == approved.profile_revision
    assert final.record.scheduled_update is None and final.uid == vm.uid
    assert final.state == current.state and final.record.manifest == current.record.manifest
    assert final.allocation == vm.allocation
    assert hints.notice(store, final.record) is None


def test_running_profile_update_requires_stable_state_and_renewed_approval():
    from test_profiles import store_for

    store, kube = store_for()
    vm = profile_change(store, store.create(OWNER), kube)
    due = datetime.now(UTC) + timedelta(hours=1)
    approved = request(store, vm, due)
    for unstable in (replace(vm, state="Provisioning"), replace(vm, configuration_drift=True),
                     replace(vm, deleting=True), replace(vm, reference=None)):
        assert not updates.review(store, unstable, owner=True)["can_schedule"]
        with pytest.raises(HTTPException, match="stable"):
            store.save_profile(unstable, approved, sync=True, scheduled=True)
    updates.schedule(store, vm.record.id, OWNER, approved)
    store.mode(vm.name, OWNER, "Suspended")
    record = store.metadata.get_sandbox(vm.record.id)
    assert updates.status(store, record)["status"] == "review_required"


def test_running_profile_sync_cannot_bypass_image_replacement(ready):
    from portal.app import ProfileChange

    store, vm, _ = ready
    store.mode(vm.name, OWNER, "Running")
    current = store.get(vm.name, OWNER)
    changes = store.configuration(current)["profile_changes"]
    assert changes["image_update"]
    body = ProfileChange(uid=current.uid, revision=current.record.revision, profile_revision=changes["latest_revision"])
    with pytest.raises(HTTPException, match="it will restart"):
        store.save_profile(current, body, sync=True)
    assert store.metadata.get_sandbox(vm.record.id) == current.record


def test_running_update_reconciles_on_second_replica(ready, resize):
    from portal.sandboxes import Store
    from portal.storage import open_store
    from portal.storage.database import DatabaseSettings

    store, vm, clock = ready
    _, _, kube, native, pvc, _ = resize
    store.mode(vm.name, OWNER, "Running")
    due = clock[0] + timedelta(minutes=15)
    updates.schedule(store, vm.record.id, OWNER, request(store, vm, due))
    record = store.metadata.get_sandbox(vm.record.id)
    assert not record.operation and hints.notice(store, record)["kind"] == "restart"
    peer = Store(
        store.settings, custom=kube, core=kube, namespaces=store._backend(vm.record).catalog.namespaces,
        metadata=open_store(DatabaseSettings(url=f"sqlite:///{kube.metadata_directory.name}/metadata.db")),
    )
    peer.integrations.items["openShell"].gateway = store._backend(vm.record).gateway
    catalog(peer, TARGET)
    try:
        assert hints.notice(peer, peer.metadata.get_sandbox(record.id)) == hints.notice(store, record)
        clock[0] = due
        assert not peer.reconcile_resources()
        assert not store.reconcile_resources()
        claimed = peer.metadata.get_sandbox(record.id)
        assert not claimed.scheduled_update and claimed.operation.parameters["phase"] == "replace"
        assert not peer.reconcile_resources()
        assert peer.metadata.get_sandbox(record.id).operation.parameters["phase"] == "restore"
        assert native.create_calls == 2 and pvc["metadata"]["uid"] == claimed.operation.parameters["source"]["workspace_uid"]
    finally:
        peer.metadata.close()
        peer.close()


def test_notices_bounded_and_revocation_during_wait(ready):
    from portal.mcp import notices

    items = [{"priority": p, "message": "m" * 200} for p in ["P4", "P1", "P0", "P2"]]
    result = notices.summarize(items)
    assert result["more"] == 1
    assert [n["priority"] for n in result["notices"]] == ["P0","P1","P2"]
    assert all(len(n["message"]) == 100 for n in result["notices"])
    store, vm, _ = ready
    record = store.get(vm.name, OWNER).record
    enabled = store.metadata.save_mcp(record.id, {"enabled": True}, expected_revision=record.revision)
    assert notices.metadata(store, enabled, OWNER, refresh=True)["notices"]
    store.metadata.save_mcp(record.id, {"enabled": False}, expected_revision=enabled.revision)
    assert notices.metadata(store, enabled, OWNER, refresh=True) == {"notices": []}
    with patch.object(store, "mcp_record", side_effect=OSError):
        assert notices.metadata(store, enabled, OWNER, refresh=True) == {"notices": []}
