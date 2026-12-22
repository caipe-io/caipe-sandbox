"""One approval and one workspace handoff for a complete OpenShell profile."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from portal import restarts, scheduled_updates
from portal.app import create_app
from portal.profiles import Profiles
from test_openshell import runtime_class  # noqa: F401
from test_openshell_image_update import TARGET
from test_openshell_policy import update
from test_openshell_profile_policy import endpoints
from test_openshell_replacement import resize  # noqa: F401
from test_openshell_resize_preflight import stopped  # noqa: F401
from test_portal import BASE, HEADERS, OWNER, Omnigent
from test_restarts import target, tick


def publish(store, *, image=False, extra=None):
    raw = json.loads(store.settings.profiles)
    spec = raw[0]["openShell"]["spec"]
    if image:
        spec["template"]["image"] = TARGET
    spec["command"] = ["sandbox-start", "--updated"]
    spec["environment"]["NEW_VARIABLE"] = "value"
    spec["policy"]["filesystem"]["read_write"].append("/opt/work")
    spec["policy"]["landlock"]["compatibility"] = "best_effort"
    endpoints(spec["policy"]).append({"host": "docs.example.org", "port": 443})
    if extra:
        extra(spec)
    store.settings = replace(store.settings, reconcile_interval_seconds=30)
    store.profiles = Profiles(replace(store.settings, profiles=json.dumps(raw)))
    return spec["template"]["image"]


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("action", ["now", "schedule", "admin"])
def test_profile_handoff(resize, monkeypatch, image, action):
    store, original, kube, native, pvc, _ = resize
    disk = pvc["metadata"]["uid"], pvc["spec"]["volumeName"]
    vm = update(store, store.mode(original.name, OWNER, "Running"))
    store.metadata.save_mcp(vm.record.id, {"enabled": True}, expected_revision=vm.record.revision)
    vm = store.get(vm.name, OWNER)
    store.metadata.save_exposed_port(vm.record.id, "8080", "none", {
        "enabled": True, "port": 8080, "sharing": {"mode": "private"}, "ingressClass": "external",
    }, vm.record.revision)
    vm = store.get(vm.name, OWNER)
    expected_image = publish(store, image=image)
    changes = store.configuration(vm)["profile_changes"]
    assert changes["requires_replacement"], changes["blocked"]
    assert bool(changes.get("image_update")) == image
    review = scheduled_updates.review(store, vm, owner=True)
    assert review["review"]["requires_replacement"] and "Restarts" in review["impact"]
    assert ("Container image update" in review["summary"]) == image
    assert "Startup command changed" in review["summary"]
    monkeypatch.setattr("portal.integrations.openshell.update.stop_services", lambda *args: None)
    read = kube.read_namespaced_pod

    def live(*args, **kwargs):
        pod = read(*args, **kwargs)
        pod.status.container_statuses = [SimpleNamespace(
            name="agent", ready=True, image_id="docker-pullable://" + expected_image, state=None
        )]
        return pod

    monkeypatch.setattr(kube, "read_namespaced_pod", live)
    native.calls.clear()
    if action == "now":
        path = f"{BASE}/sandboxes/{vm.record.id}/update"
        body = dict(uid=vm.uid, revision=vm.record.revision, profile_revision=changes["latest_revision"],
                    requires_replacement=True, confirm=True)
        with TestClient(create_app(store.settings, store, Omnigent())) as browser:
            assert browser.post(path, headers=HEADERS, json={**body, "requires_replacement": False}).status_code == 409
            assert browser.post(path, headers=HEADERS, json=body).status_code == 202
    elif action == "schedule":
        due = datetime.now(UTC) + timedelta(hours=1)
        request = scheduled_updates.Request(**review["review"], scheduled_for=due)
        saved = scheduled_updates.schedule(store, vm.record.id, OWNER, request)
        assert saved["restart"]
        monkeypatch.setattr(scheduled_updates, "time", SimpleNamespace(time=due.timestamp))
    else:
        body = restarts.Review(targets=[target(vm)], action="update")
        reviewed = restarts.review(store, body, OWNER, True)
        request = restarts.Confirm(**body.model_dump(), proofs=[reviewed[0]["proof"]],
                                  request_id=uuid4(), deadline=int(restarts.time.time()) + 600)
        restarts.submit(store, request, OWNER, True)
    for _ in range(6):
        tick(store)
        assert not store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.record.operation is None and final.state == "Running"
    assert final.uid != vm.uid and native.create_calls == 2
    assert final.record.id == vm.record.id and final.allocation == vm.allocation
    assert (pvc["metadata"]["uid"], pvc["spec"]["volumeName"]) == disk
    assert final.record.manifest["integrations"] == vm.record.manifest["integrations"]
    assert final.profile_snapshot["revision"] == changes["latest_revision"]
    spec = final.record.provider_manifest["spec"]
    assert spec["template"]["image"] == expected_image
    assert spec["command"] == ["sandbox-start", "--updated"]
    assert spec["environment"]["NEW_VARIABLE"] == "value"
    assert spec["policy"]["landlock"]["compatibility"] == "best_effort"
    assert "/opt/work" in spec["policy"]["filesystem"]["read_write"]
    assert [ep["host"] for ep in endpoints(spec["policy"])] == ["example.com", "docs.example.org"]
    assert not any(name == "policy" for name, _ in native.calls)
    if action == "admin":
        assert store.metadata.restarts.get(request.request_id)["state"] == "completed"


@pytest.mark.parametrize("change, message", [
    (lambda spec: spec["environment"].update(HOME="/sandbox/moved"), "moves your workspace"),
    (lambda spec: spec["policy"].update(process={"run_as_user": "1234"}), "file ownership"),
    (lambda spec: spec["policy"]["filesystem"].update(read_write=["/tmp"]), "workspace access"),
    (lambda spec: spec["policy"]["filesystem"].update(read_write=["/"]), "cannot include /"),
])
def test_unsafe_changes_stop_before_shutdown(resize, change, message):
    store, original, _, native, pvc, _ = resize
    vm = store.mode(original.name, OWNER, "Running")
    publish(store, image=True, extra=change)
    native.calls.clear()
    changes = store.configuration(vm)["profile_changes"]
    assert not changes["requires_replacement"] and message in changes["blocked"]
    with pytest.raises(HTTPException):
        store.replace_profile_workload(vm.record.id, OWNER, uid=vm.uid, revision=vm.record.revision,
            profile_revision=changes["latest_revision"], target_image=TARGET, owner_update=True)
    assert not any(k in {"delete", "stop", "policy"} for k, _ in native.calls)
    assert pvc["metadata"]["ownerReferences"][0]["uid"] == vm.uid


def test_command_only_update_stays_suspended(resize):
    store, original, _, native, pvc, _ = resize
    vm = store.get(original.name, OWNER)
    disk = pvc["metadata"]["uid"]
    raw = json.loads(store.settings.profiles)
    raw[0]["openShell"]["spec"]["command"] = ["new-start"]
    store.settings = replace(store.settings, reconcile_interval_seconds=30)
    store.profiles = Profiles(replace(store.settings, profiles=json.dumps(raw)))
    review = scheduled_updates.review(store, vm, owner=True)
    assert review["summary"] == ["Startup command changed"]
    assert review["review"]["requires_replacement"] and "stays suspended" in review["impact"]
    store.replace_profile_workload(vm.record.id, OWNER, uid=vm.uid, revision=vm.record.revision,
        profile_revision=store.profiles.get().revision, target_image=None, owner_update=True)
    for _ in range(3):
        assert not store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.record.operation is None and final.requested_mode == "Suspended"
    store.require_stopped(final)
    assert final.record.provider_manifest["spec"]["command"] == ["new-start"]
    assert final.uid != vm.uid and native.create_calls == 2
    assert pvc["metadata"]["uid"] == disk


def test_global_policy_blocks_mixed_update_before_shutdown(resize):
    store, original, _, native, _, _ = resize
    vm = store.mode(original.name, OWNER, "Running")
    publish(store)
    native.global_policy = True
    native.calls.clear()
    with pytest.raises(HTTPException, match="global policy"):
        store.replace_profile_workload(vm.record.id, OWNER, uid=vm.uid, revision=vm.record.revision,
            profile_revision=store.profiles.get().revision, target_image=None, owner_update=True)
    assert not any(k in {"delete", "stop", "policy"} for k, _ in native.calls)
    assert not store.metadata.get_sandbox(vm.record.id).operation


def test_changed_target_cannot_stop_reviewed_sandbox(resize):
    from portal.integrations.openshell import replacement, update as provider_update

    store, original, _, native, _, _ = resize
    vm = store.mode(original.name, OWNER, "Running")
    publish(store)
    store.replace_profile_workload(vm.record.id, OWNER, uid=vm.uid, revision=vm.record.revision,
        profile_revision=store.profiles.get().revision, owner_update=True)
    record = store.metadata.get_sandbox(vm.record.id)
    replacement.verify_review(record)
    record.operation.parameters["target_profile"]["spec"]["command"] = ["unreviewed-command"]
    native.calls.clear()
    with pytest.raises(HTTPException, match="reviewed settings changed"):
        provider_update.source_stopped(store._backend(record), record, lambda: None, pytest.fail)
    assert not native.calls


def test_filesystem_update_tolerates_only_supervisor_baseline_paths(resize):
    from copy import deepcopy
    from portal.integrations.openshell import profile_policy

    _, original, *_ = resize
    current = original.record.provider_manifest["spec"]["policy"]
    target, saved = deepcopy(current), deepcopy(current)
    target["filesystem"]["read_write"].append("/opt/work")
    saved["filesystem"]["read_only"].append("/var/log")
    assert "/opt/work" in profile_policy.merge(current, target, saved)["filesystem"]["read_write"]
    saved["filesystem"]["read_only"].append("/owner-edit")
    with pytest.raises(ValueError, match="file access settings"):
        profile_policy.merge(current, target, saved)
