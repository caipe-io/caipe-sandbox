"""A profile update must not discard owner policy edits or stop a running VM."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from portal import restarts, scheduled_updates
from portal.app import ProfileChange
from portal.integrations.errors import IntegrationRejected
from portal.profiles import Profiles
from test_openshell import runtime_class, setup_store  # noqa: F401
from test_openshell_policy import panel, update
from test_openshell_resize_preflight import stopped  # noqa: F401
from test_portal import OWNER
from test_restarts import target, tick


def endpoints(policy):
    return policy["network_policies"]["github"]["endpoints"]


def publish(store, *, static=False):
    profiles = json.loads(store.settings.profiles)
    spec = profiles[0]["openShell"]["spec"]
    for host in ("example.org", "**.example.org"):
        endpoints(spec["policy"]).append({"host": host, "ports": [80, 443], "protocol": "tcp"})
    if static:
        spec["command"] = ["other-command"]
    store.settings = replace(store.settings, reconcile_interval_seconds=30)
    store.profiles = Profiles(replace(store.settings, profiles=json.dumps(profiles)))


def change(store, vm):
    return ProfileChange(uid=vm.uid, revision=vm.record.revision, profile_revision=store.profiles.get().revision)


def test_live_profile_sync_retains_edits_and_waits_for_activation():
    _, store, _, native = setup_store()
    vm = update(store, store.create(OWNER))
    publish(store)
    summary = scheduled_updates.review(store, vm, owner=True)
    assert summary["can_schedule"], summary
    assert "Network" in summary["summary"][0] and "No restart" in summary["impact"]
    native.auto_load = False
    native.calls.clear()
    body = change(store, vm)
    store.save_profile(vm, body, sync=True)
    pending = store.metadata.get_sandbox(vm.record.id)
    assert pending.operation and pending.profile_snapshot == vm.profile_snapshot
    store.reconcile_resources()
    native.load_policy((vm.scope, vm.name))
    store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.uid == vm.uid and final.state == "Running"
    assert final.record.operation is None and not final.configuration_drift
    assert final.profile_snapshot["revision"] == body.profile_revision
    assert not store.configuration(final)["profile_changes"]["updated"]
    assert [ep["host"] for ep in endpoints(panel(store, final)["saved_policy"])] == [
        "example.com", "example.org", "**.example.org"
    ]
    assert [k for k, _ in native.calls if k in ("policy", "stop", "start")] == ["policy"]


@pytest.mark.parametrize("reason", ["suspended", "mixed", "global", "overlap", "tls"])
def test_profile_blockers_leave_existing_settings_alone(reason):
    _, store, _, native = setup_store()
    vm = store.create(OWNER)
    if reason == "suspended":
        vm = store.mode(vm.name, OWNER, "Suspended")
    if reason in ("overlap", "tls"):
        settings = panel(store, vm)["base_policy"]
        ep = {"host": "example.org", "port": 443, "protocol": "tcp"}
        if reason == "tls":
            ep.update(host="api.example.org", tls="NETWORK_TLS_MODE_SKIP")
        endpoints(settings).append(ep)
        vm = update(store, vm, settings)
    native.global_policy = reason == "global"
    publish(store, static=reason == "mixed")
    before = store.metadata.get_sandbox(vm.record.id)
    native.calls.clear()
    changes = store.configuration(vm)["profile_changes"]
    expected = {"suspended": "Resume", "mixed": "portal-managed workspace", "global": "global policy",
                "overlap": "overlap", "tls": "TLS passthrough"}
    assert expected[reason] in changes["blocked"]
    with pytest.raises(HTTPException):
        store.save_profile(vm, change(store, vm), sync=True)
    assert store.metadata.get_sandbox(vm.record.id) == before
    assert not any(k in ("policy", "stop", "start") for k, _ in native.calls)


def test_rejection_restores_policy_and_keeps_update_available(monkeypatch):
    _, store, _, native = setup_store()
    vm = store.create(OWNER)
    publish(store)

    def reject(*args, **kwargs):
        raise IntegrationRejected(422, "Policy rejected")

    monkeypatch.setattr(native, "UpdateConfig", reject)
    with pytest.raises(IntegrationRejected):
        store.save_profile(vm, change(store, vm), sync=True)
    result = store.metadata.get_sandbox(vm.record.id)
    assert result.operation is None
    assert result.profile_snapshot == vm.profile_snapshot
    assert result.manifest == vm.record.manifest


def test_scheduled_policy_sync_without_restart(monkeypatch):
    _, store, _, native = setup_store()
    vm = store.create(OWNER)
    publish(store)
    review = scheduled_updates.review(store, vm, owner=True)
    due = datetime.now(UTC) + timedelta(hours=1)
    request = scheduled_updates.Request(**review["review"], scheduled_for=due)
    scheduled_updates.schedule(store, vm.record.id, OWNER, request)
    monkeypatch.setattr(scheduled_updates, "time", SimpleNamespace(time=due.timestamp))
    store.reconcile_resources()
    claimed = store.metadata.get_sandbox(vm.record.id)
    assert claimed.operation and not claimed.scheduled_update
    store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.profile_snapshot["revision"] == request.profile_revision
    assert final.uid == vm.uid and not final.record.operation
    assert not any(k == "stop" for k, _ in native.calls)


def test_explicit_update_restart_waits_for_policy(stopped):
    store, original, _, native, _, _ = stopped
    vm = store.mode(original.name, OWNER, "Running")
    publish(store)
    body = restarts.Review(targets=[target(vm)], action="update")
    reviewed = restarts.review(store, body, OWNER, True)
    request = restarts.Confirm(**body.model_dump(), proofs=[reviewed[0]["proof"]],
                              request_id=uuid4(), deadline=int(restarts.time.time()) + 600)
    native.calls.clear()
    native.auto_load = False
    restarts.submit(store, request, OWNER, True)
    tick(store, 3)
    assert not any(k == "stop" for k, _ in native.calls)
    native.load_policy((vm.scope, vm.name))
    tick(store, 7)
    result = store.metadata.get_sandbox(vm.record.id)
    assert result.operation is None and result.binding == vm.record.binding
    assert result.profile_snapshot["revision"] == store.profiles.get().revision
    assert [k for k, _ in native.calls if k in ("policy", "stop", "start")] == ["policy", "stop", "start"]


def test_stale_review_and_native_change_require_a_new_review():
    _, store, _, native = setup_store()
    vm = store.create(OWNER)
    publish(store)
    old = change(store, vm)
    edited = update(store, vm)
    with pytest.raises(HTTPException, match="Sandbox changed"):
        store.save_profile(edited, old, sync=True)
    key = vm.scope, vm.name
    native.policies[key].policy.network_policies["github"].endpoints[0].host = "another.example.net"
    native.load_policy(key)
    assert store.configuration(edited)["profile_changes"]["blocked"]
    with pytest.raises(HTTPException):
        store.save_profile(edited, change(store, edited), sync=True)
    assert store.metadata.get_sandbox(vm.record.id).profile_snapshot == vm.profile_snapshot


def test_removing_a_destination_preserves_owner_additions():
    _, store, _, native = setup_store()
    vm = store.create(OWNER)
    publish(store)
    store.save_profile(vm, change(store, vm), sync=True)
    vm = store.get(vm.name, OWNER)
    saved = panel(store, vm)["base_policy"]
    endpoints(saved).append({"host": "personal.example.net", "port": 443})
    vm = update(store, vm, saved)
    store.profiles = Profiles(store.settings)
    store.save_profile(vm, change(store, vm), sync=True)
    final = store.get(vm.name, OWNER)
    assert [ep["host"] for ep in endpoints(panel(store, final)["saved_policy"])] == [
        "api.github.com", "personal.example.net"
    ]
    assert not any(k == "stop" for k, _ in native.calls)
