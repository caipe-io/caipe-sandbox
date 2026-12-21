"""Restart approvals, failover and provider observations."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from kubernetes.client import ApiException

from portal import restarts
from test_admin import admin_setup  # noqa: F401
from test_openshell import runtime_class  # noqa: F401
from test_openshell_resize_preflight import stopped  # noqa: F401
from test_portal import BASE, HEADERS, OWNER, OTHER


def target(vm):
    return {"id": str(vm.record.id), "revision": vm.record.revision, "uid": vm.uid}


def tick(store, n=1):
    for _ in range(n):
        restarts.reconcile(store, admins={OWNER})


@pytest.fixture
def agents(admin_setup, monkeypatch):
    browser, store, kube = admin_setup
    read = kube.read_namespaced_pod
    volumes = {}

    def pod(name, namespace):
        if kube.items[namespace, name]["spec"].get("operatingMode") == "Suspended":
            raise ApiException(404)
        return read(name, namespace)

    def claims(namespace, field_selector="", **kwargs):
        if not field_selector:
            return SimpleNamespace(items=[])
        name = field_selector.split("=")[1]
        return SimpleNamespace(items=[SimpleNamespace(
            metadata=SimpleNamespace(name=name, uid="uid-" + name, deletion_timestamp=None),
            spec=SimpleNamespace(volume_name=volumes.get(namespace, "pv-" + name)),
            status=SimpleNamespace(phase="Bound"),
        )])

    monkeypatch.setattr(kube, "read_namespaced_pod", pod)
    monkeypatch.setattr(kube, "list_namespaced_persistent_volume_claim", claims)
    vms = [store.create(OWNER), store.create(OTHER)]
    for cr in kube.items.values():
        cr["status"] = {"conditions": [{"type": "Ready", "observedGeneration": 1, "status": "True"}]}
    return browser, store, kube, vms, volumes


def approve(browser, vms, *, admin=True):
    query = "?admin=true" if admin else ""
    payload = {"targets": [target(vm) for vm in vms]}
    review = browser.post(BASE + "/restarts/review" + query, json=payload, headers=HEADERS)
    assert review.status_code == 200, review.text
    approval = review.json()
    approval.pop("active_terminals")
    return {**payload, **approval, "request_id": str(uuid4())}


def test_restart_review_owner_and_admin(agents):
    browser, store, kube, vms, volumes = agents
    own, other = vms
    path = BASE + "/restarts/review"
    body = {"targets": [target(other)]}
    assert browser.post(path, headers=HEADERS, json=body).status_code == 404
    assert browser.post(path + "?admin=true", headers={**HEADERS, "Cookie": "session=bob"}, json=body).status_code == 403
    assert browser.post(path, headers={**HEADERS, "Origin": "https://other.invalid"}, json=body).status_code == 403
    request = approve(browser, [own], admin=False)
    assert not store.metadata.get_sandbox(own.record.id).operation
    volumes[own.scope] = "different-volume"
    assert browser.post(BASE + "/restarts", headers=HEADERS, json=request).status_code == 409
    volumes.clear()
    response = browser.post(BASE + "/restarts", headers=HEADERS, json=request)
    assert response.status_code == 202, response.text
    assert browser.post(BASE + "/restarts", headers=HEADERS, json=request).json() == response.json()
    assert store.status_view(store.get(own.name, OWNER))["message"] == "Restart queued"
    assert not store.metadata.get_sandbox(other.record.id).operation


def test_serial_restart_and_cancellation(agents):
    browser, store, kube, vms, _ = agents
    first, second = vms
    request = approve(browser, vms)
    response = browser.post(BASE + "/restarts?admin=true", headers=HEADERS, json=request)
    assert response.status_code == 202, response.text
    tick(store, 2)
    cr = kube.items[first.scope, first.name]
    assert cr["spec"]["operatingMode"] == "Suspended"
    assert store.metadata.get_sandbox(second.record.id).operation.parameters["phase"] == "queued"
    path = BASE + "/admin/restarts/" + request["request_id"] + "/cancel"
    assert browser.post(path, headers=HEADERS).json()["state"] == "stopping"
    assert not store.metadata.get_sandbox(second.record.id).operation
    cr["status"]["conditions"] = [{"type":"Suspended","status":"True","observedGeneration":2}]
    tick(store, 2)
    assert cr["spec"]["operatingMode"] == "Running"
    cr["status"]["conditions"] = [{"type":"Ready","status":"True","observedGeneration":3}]
    tick(store)
    assert not store.metadata.get_sandbox(first.record.id).operation
    assert store.metadata.restarts.get(request["request_id"])["state"] == "cancelled"


def test_openshell_keeps_workspace(stopped):
    store, original, _, native, cr, pvc = stopped
    vm = store.mode(original.name, OWNER, "Running")
    native.calls.clear()
    body = restarts.Review(targets=[target(vm)])
    reviewed = restarts.review(store, body, OWNER, False)
    request = restarts.Confirm(targets=body.targets, proofs=[reviewed[0]["proof"]],
                              request_id=uuid4(), deadline=int(restarts.time.time()) + 600)
    restarts.submit(store, request, OWNER, False)
    tick(store, 6)
    result = store.metadata.get_sandbox(vm.record.id)
    assert result.operation is None
    assert result.binding == vm.record.binding
    assert result.manifest == vm.record.manifest
    assert [a for a, _ in native.calls if a in ("stop", "start")] == ["stop", "start"]


def test_pauses_on_workspace_change_and_recovers_without_second_stop(agents):
    browser, store, kube, vms, volumes = agents
    own, other = vms
    body = approve(browser, vms)
    assert browser.post(BASE + "/restarts?admin=true", headers=HEADERS, json=body).status_code == 202
    tick(store, 2)
    cr = kube.items[own.scope, own.name]
    cr["status"]["conditions"] = [{"type":"Suspended","status":"True","observedGeneration":2}]
    volumes[own.scope] = "replacement"
    tick(store)
    assert store.metadata.restarts.get(body["request_id"])["state"] == "failed"
    assert store.metadata.get_sandbox(own.record.id).operation.state == "needs_attention"
    assert not store.metadata.get_sandbox(other.record.id).operation
    volumes.clear()
    store.retry(own.name, OWNER)
    tick(store)
    assert cr["spec"]["operatingMode"] == "Running"
    cr["status"]["conditions"] = [{"type":"Ready","status":"True","observedGeneration":3}]
    tick(store)
    assert not store.metadata.get_sandbox(own.record.id).operation
    assert cr["metadata"]["generation"] == 3
    assert kube.items[other.scope, other.name]["metadata"]["generation"] == 1


def test_admin_revocation_and_stale_selection_never_start(agents):
    browser, store, kube, vms, _ = agents
    own, other = vms
    body = approve(browser, vms)
    store.metadata.save_sandbox_control(other.record.id, {}, expected_revision=other.record.revision)
    assert browser.post(BASE + "/restarts?admin=true", headers=HEADERS, json=body).status_code == 409
    assert not store.metadata.get_sandbox(own.record.id).operation
    body = approve(browser, [own])
    assert browser.post(BASE + "/restarts?admin=true", headers=HEADERS, json=body).status_code == 202
    restarts.reconcile(store, admins=set())
    assert store.metadata.restarts.get(body["request_id"])["state"] == "failed"
    assert not store.metadata.get_sandbox(own.record.id).operation
    assert kube.items[own.scope, own.name]["metadata"]["generation"] == 1


def test_second_replica_recovers_lost_response_and_defers_due_schedule(stopped, monkeypatch):
    from copy import copy
    from portal.storage import ScheduledUpdate

    store, original, _, native, cr, pvc = stopped
    vm = store.mode(original.name, OWNER, "Running")
    now = restarts.time.time()
    approval = ScheduledUpdate(
        version=uuid4(), owner=OWNER, scheduled_for=now-1, latest_start=now+1000, running=True,
        profile_revision="next", target_image="image", source="review",
    )
    store.metadata.save_schedule(vm.record.id, approval, expected_revision=vm.record.revision)
    vm = store.get(vm.name, OWNER)
    body = restarts.Review(targets=[target(vm)])
    reviewed = restarts.review(store, body, OWNER, False)
    request = restarts.Confirm(targets=body.targets, proofs=[reviewed[0]["proof"]],
                              request_id=uuid4(), deadline=int(now)+600)
    native.calls.clear()
    restarts.submit(store, request, OWNER, False)
    backend = store._backend(vm.record)
    mode = backend.restart_mode

    def lost(*args, **kwargs):
        mode(*args, **kwargs)
        raise SystemExit

    tick(store)
    with monkeypatch.context() as scoped:
        scoped.setattr(backend, "restart_mode", lost)
        with pytest.raises(SystemExit):
            tick(store)
    other = copy(store)
    other.metadata = copy(store.metadata)
    other.metadata.restarts = type(store.metadata.restarts)(other.metadata)
    tick(other, 5)
    result = store.metadata.get_sandbox(vm.record.id)
    assert not result.operation
    assert result.scheduled_update.review_required
    assert result.scheduled_update.version == approval.version
    assert [a for a, _ in native.calls if a in ("stop", "start")] == ["stop", "start"]
    assert restarts.submit(store, request, OWNER, False)["state"] == "completed"
