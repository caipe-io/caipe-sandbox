"""Exercise the resource API's stopped replacement and retried external writes."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from kubernetes import client
from kubernetes.client import ApiException
from openshell._proto import openshell_pb2 as pb
from portal.integrations.openshell.workspace_handoff import HANDOFF
from portal.storage import Conflict
from test_openshell import runtime_class  # noqa: F401
from test_openshell_image_update import TARGET, catalog
from test_openshell_resize_preflight import stopped  # noqa: F401
from test_portal import OWNER


@pytest.fixture
def resize(stopped, monkeypatch):  # noqa: F811 (shared pytest fixture)
    store, vm, kube, native, _, pvc = stopped
    store.settings = replace(store.settings, reconcile_interval_seconds=0)
    backend = store._backend(vm.record)
    create = kube.create_namespaced_custom_object

    def create_object(group, version, ns, plural, body, **kwargs):
        assert plural == "sandboxes"
        result = create(group, version, ns, plural, body, **kwargs)
        result["metadata"]["uid"] = str(uuid4())
        kube.items[ns, body["metadata"]["name"]] = deepcopy(result)
        return result

    monkeypatch.setattr(kube, "create_namespaced_custom_object", create_object)
    read_pvc, patch_pvc = (
        kube.read_namespaced_persistent_volume_claim,
        kube.patch_namespaced_persistent_volume_claim,
    )

    def typed(*args, **kwargs):
        with client.ApiClient() as api:
            return api.deserialize(
                SimpleNamespace(data=json.dumps(read_pvc(*args, **kwargs))),
                "V1PersistentVolumeClaim",
            )

    def patch(name, ns, body, **kwargs):
        if not isinstance(body, list):
            return patch_pvc(name, ns, body, **kwargs)
        metadata = kube.pvcs[ns, name]["metadata"]
        for item in body:
            key = item["path"].split("/")[-1]
            if item["op"] == "test":
                if metadata[key] != item["value"]:
                    raise ApiException(409)
            else:
                metadata[key] = deepcopy(item["value"])
        metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)

    def unexpected_claim_change(*args, **kwargs):
        pytest.fail("Resize must reuse the bound workspace claim")

    monkeypatch.setattr(
        kube, "create_namespaced_persistent_volume_claim", unexpected_claim_change
    )
    monkeypatch.setattr(
        kube, "delete_namespaced_persistent_volume_claim", unexpected_claim_change
    )
    monkeypatch.setattr(kube, "read_namespaced_persistent_volume_claim", typed)
    monkeypatch.setattr(kube, "patch_namespaced_persistent_volume_claim", patch)
    target = backend.allocation(vm.record.manifest).model_copy(
        update={"cpu_limit_millicores": 3000}
    )
    return store, vm, kube, native, pvc, target


def begin(resize):
    store, vm, _, _, _, size = resize
    with patch.object(
        store, "settings", replace(store.settings, reconcile_interval_seconds=30)
    ):
        result = store.configure(vm.name, OWNER, size)
    assert result.state == "Resizing" and result.message == "Resize requested"
    assert result.record.binding == vm.record.binding


def update_image(resize, **overrides):
    store, vm, *_ = resize
    catalog(store, TARGET)
    current = store.get(str(vm.record.id), OWNER)
    request = {
        "uid": current.uid,
        "revision": current.record.revision,
        "profile_revision": store.profiles.get().revision,
        "target_image": TARGET,
    }
    return store.replace_profile_workload(vm.record.id, OWNER, **{**request, **overrides})


def queue(resize, kind):
    if kind == "resize":
        return begin(resize)
    store = resize[0]
    with patch.object(
        store, "settings", replace(store.settings, reconcile_interval_seconds=30)
    ):
        result = update_image(resize)
    assert result.state == "Updating" and result.message == "Sandbox update requested"


@pytest.mark.parametrize(
    "crash", ["before-delete", "delete", "create", "cutover", "none"]
)
def test_resume_preserves_disk_and_logical_identity(resize, crash, monkeypatch):
    store, vm, _, native, pvc, size = resize
    disk_uid = pvc["metadata"]["uid"]
    before = store.metadata.get_sandbox(vm.record.id)
    if crash != "none":
        obj, method = {
            "before-delete": (native, "DeleteSandbox"),
            "delete": (native, "DeleteSandbox"),
            "create": (native, "CreateSandbox"),
            "cutover": (store.metadata, "finish_replacement"),
        }[crash]
        original = getattr(obj, method)

        def lost(*a, **kw):
            if crash in {"create", "delete"}:
                original(*a, **kw)
            raise HTTPException(504, "Simulated interruption")

        with monkeypatch.context() as m:
            m.setattr(obj, method, lost)
            with pytest.raises(HTTPException, match="interruption"):
                store.configure(vm.name, OWNER, size)
        pending = store.metadata.get_sandbox(vm.record.id)
        assert pending.operation.parameters["source"]["workspace_uid"] == disk_uid
        assert pending.binding == vm.record.binding
        assert pvc["metadata"]["uid"] == disk_uid
        result = store.retry(vm.name, OWNER)
    else:
        result = store.configure(vm.name, OWNER, size)
    assert result.record.operation is None and result.record.id == vm.record.id
    assert result.record.binding.key != vm.uid and native.create_calls == 2
    assert result.record.mcp == before.mcp and result.record.grants == before.grants
    assert result.requested_mode == "Suspended"
    assert result.allocation == size.model_dump()
    assert pvc["metadata"]["uid"] == disk_uid
    assert pvc["metadata"]["ownerReferences"][0]["uid"] == result.uid
    assert HANDOFF not in pvc["metadata"]["annotations"]


def test_reconciler_completes_pending_resize(resize):
    store, vm, _, _, _, _ = resize
    begin(resize)
    assert not store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.record.operation is None and final.uid != vm.uid


def test_hidden_second_disk_requires_manual_migration(resize):
    store, vm, kube, _, pvc, size = resize
    second = deepcopy(pvc)
    second["metadata"].update(name="other-disk", uid=str(uuid4()))
    kube.pvcs[vm.scope, "other-disk"] = second
    with pytest.raises(HTTPException, match="Additional owned disks"):
        store.configure(vm.name, OWNER, size)
    assert store.metadata.get_sandbox(vm.record.id).operation is None


def test_namespace_revocation_preserves_source_and_workspace(resize, monkeypatch):
    store, vm, _, native, pvc, _ = resize
    begin(resize)
    monkeypatch.setattr(store.namespace_access, "allowed", lambda *a, **k: False)
    with pytest.raises(HTTPException) as error:
        store.retry(vm.name, OWNER)
    assert error.value.status_code == 403
    assert (
        native.create_calls == 1
        and pvc["metadata"]["ownerReferences"][0]["uid"] == vm.uid
    )


@pytest.mark.parametrize(
    "interrupt", ["queued", "retained", "deleted", "created", "transferred", "committed"]
)
@pytest.mark.parametrize("kind", ["resize", "image"])
def test_separate_replica_resumes_with_existing_route(resize, monkeypatch, interrupt, kind):
    from portal.sandboxes import Store
    from portal.storage import open_store
    from portal.storage.database import DatabaseSettings

    store, vm, kube, native, pvc, _ = resize
    key = vm.record.id
    route = {
        "enabled": True,
        "port": 8080,
        "sharing": {"mode": "people", "people": ["viewer@example.com"]},
        "ingressClass": "external",
    }
    store.metadata.save_exposed_port(
        key,
        "8080",
        "none",
        route,
        store.metadata.get_sandbox(key).revision,
    )
    disk_uid = pvc["metadata"]["uid"]
    queue(resize, kind)
    if interrupt != "queued":
        obj, method = {
            "retained": (native, "DeleteSandbox"),
            "deleted": (native, "DeleteSandbox"),
            "created": (native, "CreateSandbox"),
            "transferred": (store.metadata, "finish_replacement"),
            "committed": (store.metadata, "finish_replacement"),
        }[interrupt]
        original = getattr(obj, method)

        def lost(*args, **kwargs):
            if interrupt not in {"retained", "transferred"}:
                original(*args, **kwargs)
            raise SystemExit("Lost controller")

        with monkeypatch.context() as m:
            m.setattr(obj, method, lost)
            with pytest.raises(SystemExit, match="Lost controller"):
                store.retry(str(key), OWNER)
    pending = store.metadata.get_sandbox(key)
    if kind == "image" and interrupt != "committed":
        assert pending.binding == vm.record.binding
        assert pending.provider_manifest == vm.record.provider_manifest
        assert pending.profile_snapshot == vm.record.profile_snapshot
        assert pending.operation.parameters["target_profile"]["spec"]["template"]["image"] == TARGET
    settings = store._backend(vm.record).settings
    replica = Store(
        settings,
        custom=kube,
        core=kube,
        namespaces=store._backend(vm.record).catalog.namespaces,
        metadata=open_store(
            DatabaseSettings(
                url=f"sqlite:///{kube.metadata_directory.name}/metadata.db"
            )
        ),
    )
    replica.integrations.items["openShell"].gateway = store._backend(vm.record).gateway
    if interrupt == "queued":
        replica.profiles = store.profiles
    try:
        final = replica.retry(str(key), OWNER)
        assert not final.record.operation and final.uid != vm.uid
        assert final.record.id == key and final.requested_mode == "Suspended"
        if kind == "image":
            snapshot = final.record.profile_snapshot
            assert snapshot["revision"] == store.profiles.get().revision
            assert snapshot["creation_revision"] == vm.record.profile_snapshot["revision"]
            assert snapshot["spec"] == final.record.provider_manifest["spec"]
            assert snapshot["spec"]["template"]["image"] == TARGET
            assert final.allocation == vm.allocation
        else:
            assert final.record.profile_snapshot == vm.record.profile_snapshot
        assert pvc["metadata"]["uid"] == disk_uid
        assert pvc["spec"]["volumeName"] == "bound-test-volume"
        assert HANDOFF not in pvc["metadata"]["annotations"]
        assert (
            replica.metadata.exposed_port_entries(key, 8080)["8080"]["desired"]
            == route
        )
        assert (
            native.create_calls == 2
            and pvc["metadata"]["ownerReferences"][0]["uid"] == final.uid
        )
    finally:
        replica.close()
        replica.metadata.close()


def test_legacy_mount_mismatch_blocks_before_retention(resize):
    store, vm, kube, native, pvc, size = resize
    cr = kube.items[vm.scope, vm.name]
    containers = cr["spec"]["podTemplate"]["spec"]["containers"]
    agent = next(c for c in containers if c["name"] == "agent")
    agent["volumeMounts"][0]["mountPath"] = "/sandbox"
    before = deepcopy(pvc)
    with pytest.raises(HTTPException, match="mount"):
        store.configure(vm.name, OWNER, size)
    assert pvc == before and native.create_calls == 1
    assert kube.items[vm.scope, vm.name]["metadata"]["uid"] == vm.uid
    assert store.metadata.get_sandbox(vm.record.id).operation is None


@pytest.mark.parametrize("change", ["missing", "same-name-new-disk", "rebound"])
@pytest.mark.parametrize("kind", ["resize", "image"])
def test_missing_original_disk_never_provisions_an_empty_replacement(
    resize, monkeypatch, change, kind
):
    store, vm, kube, native, pvc, _ = resize
    queue(resize, kind)
    original_uid = pvc["metadata"]["uid"]
    original_delete = native.DeleteSandbox

    def interrupt(*args, **kwargs):
        original_delete(*args, **kwargs)
        raise HTTPException(504, "simulated interruption")

    with monkeypatch.context() as m:
        m.setattr(native, "DeleteSandbox", interrupt)
        with pytest.raises(HTTPException, match="simulated interruption"):
            store.retry(vm.name, OWNER)
    if change == "missing":
        kube.pvcs.pop((vm.scope, pvc["metadata"]["name"]))
    elif change == "rebound":
        pvc["spec"]["volumeName"] = "different-volume"
    else:
        pvc["metadata"]["uid"] = str(uuid4())
    with pytest.raises(HTTPException, match="disk"):
        store.retry(vm.name, OWNER)
    pending = store.metadata.get_sandbox(vm.record.id)
    assert pending.binding == vm.record.binding
    assert pending.operation.parameters["source"]["workspace_uid"] == original_uid
    assert native.create_calls == 1


def test_retry_returns_to_background_reconciliation(resize, monkeypatch):
    store, vm, _, native, pvc, _ = resize
    begin(resize)
    create = native.CreateSandbox
    with monkeypatch.context() as m:

        def unavailable(*a, **k):
            raise HTTPException(503, "Gateway unavailable")

        m.setattr(native, "CreateSandbox", unavailable)
        with pytest.raises(HTTPException, match="Gateway unavailable"):
            store.retry(vm.name, OWNER)

    def provisioning(*a, **k):
        create(*a, **k)
        target = native.sandboxes[vm.scope, vm.name]
        target.status.phase = pb.SANDBOX_PHASE_PROVISIONING
        return pb.SandboxResponse(sandbox=target)

    monkeypatch.setattr(native, "CreateSandbox", provisioning)
    waiting = store.retry(vm.name, OWNER).record.operation
    assert waiting.state == "pending" and waiting.error is None
    assert waiting.parameters["source"]["workspace_uid"] == pvc["metadata"]["uid"]
    native.sandboxes[vm.scope, vm.name].status.phase = pb.SANDBOX_PHASE_READY
    assert not store.reconcile_resources()
    assert store.get(vm.name, OWNER).record.operation is None
    assert native.create_calls == 2


@pytest.mark.parametrize(
    ("exit_code", "pod_phase", "foreign", "allowed"),
    [
        (0, None, False, True),
        (0, "Succeeded", False, True),
        (7, "Failed", False, True),
        (0, "Running", False, False),
        (7, "Unknown", False, False),
        (0, "Succeeded", True, False),
    ],
)
def test_command_exits_during_resize(
    resize, monkeypatch, exit_code, pod_phase, foreign, allowed
):
    store, vm, kube, native, pvc, _ = resize
    begin(resize)
    create = native.CreateSandbox

    def completed(*a, **k):
        create(*a, **k)
        target = native.sandboxes[vm.scope, vm.name]
        target.status.phase = (
            pb.SANDBOX_PHASE_ERROR if exit_code else pb.SANDBOX_PHASE_COMPLETED
        )
        target.status.exit_code = exit_code
        if exit_code:
            target.status.conditions.add(
                type="Ready", status="False", reason="MainProcessFailed"
            )
        if pod_phase:
            cr = kube.items[vm.scope, vm.name]
            pod = {
                "metadata": {
                    "name": vm.name,
                    "ownerReferences": [
                        {
                            "apiVersion": cr["apiVersion"],
                            "kind": "Sandbox",
                            "controller": True,
                            "uid": str(uuid4()) if foreign else cr["metadata"]["uid"],
                        }
                    ],
                },
                "spec": cr["spec"]["podTemplate"]["spec"],
                "status": {"phase": pod_phase},
            }
            monkeypatch.setattr(
                kube,
                "list_namespaced_pod",
                lambda *a, **k: SimpleNamespace(items=[pod]),
            )
        return pb.SandboxResponse(sandbox=target)

    monkeypatch.setattr(native, "CreateSandbox", completed)
    monkeypatch.setattr(
        native,
        "StopSandbox",
        lambda *a, **k: pb.SandboxResponse(sandbox=native.sandboxes[vm.scope, vm.name]),
    )
    if not allowed:
        with pytest.raises(HTTPException, match="still references the workspace"):
            store.retry(vm.name, OWNER)
        assert store.get(vm.name, OWNER).record.operation.state == "needs_attention"
        assert pvc["metadata"]["annotations"][HANDOFF]
        return
    final = store.retry(vm.name, OWNER)
    assert final.record.operation is None and final.uid != vm.uid
    assert pvc["metadata"]["ownerReferences"][0]["uid"] == final.uid
    row = store.status_view(final)
    assert row["state"] == ("Error" if exit_code else "Completed")
    assert row["capabilities"]["start"]
    assert native.sandboxes[vm.scope, vm.name].status.exit_code == exit_code
    store.mode(vm.name, OWNER, "Running")
    assert native.sandboxes[vm.scope, vm.name].status.phase == pb.SANDBOX_PHASE_READY


@pytest.mark.parametrize("stale", ["uid", "revision", "profile_revision", "target_image"])
def test_image_replacement_requires_exact_approval(resize, stale):
    store, vm, _, native, pvc, _ = resize
    before = deepcopy(pvc)
    with pytest.raises(HTTPException, match="Review"):
        update_image(resize, **{stale: "stale"})
    assert not store.metadata.get_sandbox(vm.record.id).operation
    assert native.create_calls == 1 and pvc == before


def test_catalog_changed_before_handoff_leaves_source_owned(resize):
    store, vm, _, native, pvc, _ = resize
    queue(resize, "image")
    catalog(store, TARGET[:-1] + "b")
    with pytest.raises(Conflict, match="Profile revision changed"):
        store.retry(vm.name, OWNER)
    assert not store.metadata.get_sandbox(vm.record.id).operation
    assert pvc["metadata"]["ownerReferences"][0]["uid"] == vm.uid
    assert native.create_calls == 1


def test_cutover_preserves_late_integration_edits_and_fences_old_request(resize, monkeypatch):
    store, vm, _, native, _, _ = resize
    queue(resize, "image")
    old = store.metadata.get_sandbox(vm.record.id)
    finish = store.metadata.finish_replacement

    def concurrent_edit(key, *args, **kwargs):
        store.metadata.save_mcp(
            key, {"enabled": True}, expected_revision=store.metadata.get_sandbox(key).revision
        )
        return finish(key, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(store.metadata, "finish_replacement", concurrent_edit)
        assert not store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.record.mcp.enabled and not final.record.operation
    begin((store, final, *resize[2:]))
    with pytest.raises(Conflict, match="operation changed"):
        store._perform_attempt(old)
    assert native.create_calls == 2


def test_image_verification_requires_original_workspace_and_live_digest(resize, monkeypatch):
    store, vm, kube, native, pvc, _ = resize
    stopped = update_image(resize)
    assert store.configuration(stopped)["image_verification"] == "pending"
    assert not store.configuration(stopped)["profile_changes"]["updated"]
    running = store.mode(vm.name, OWNER, "Running")
    pod = kube.read_namespaced_pod(vm.name, vm.scope)
    agent = SimpleNamespace(name="agent", ready=True, image_id="unconfirmed")
    pod.status.container_statuses = [agent]
    monkeypatch.setattr(kube, "read_namespaced_pod", lambda *a, **k: pod)
    assert store.configuration(running)["image_verification"] == "unverified"
    agent.image_id = "docker-pullable://" + TARGET
    assert store.configuration(running)["image_verification"] == "verified"
    pvc["spec"]["volumeName"] = "different-volume"
    assert store.configuration(running)["image_verification"] == "unverified"
    store.mode(vm.name, OWNER, "Suspended")
    with pytest.raises(HTTPException, match="disk identity"):
        store.mode(vm.name, OWNER, "Running")
    assert native.create_calls == 2
    assert sum(call[0] == "start" for call in native.calls) == 1


def test_failed_image_boot_cannot_allocate_another_target(resize, monkeypatch):
    store, vm, _, native, pvc, _ = resize
    create = native.CreateSandbox

    def failed(*args, **kwargs):
        create(*args, **kwargs)
        target = native.sandboxes[vm.scope, vm.name]
        target.status.phase = pb.SANDBOX_PHASE_ERROR
        return pb.SandboxResponse(sandbox=target)

    monkeypatch.setattr(native, "CreateSandbox", failed)
    with pytest.raises(HTTPException, match="startup failed"):
        update_image(resize)
    pending = store.get(vm.name, OWNER)
    assert "startup failed" in pending.message
    assert pending.record.operation.state == "needs_attention"
    assert pending.record.operation.parameters["phase"] == "verify"
    assert pending.record.provider_manifest == vm.record.provider_manifest
    with pytest.raises(HTTPException, match="startup failed"):
        store.retry(vm.name, OWNER)
    del native.sandboxes[vm.scope, vm.name]
    with pytest.raises(HTTPException, match="missing or changed"):
        store.retry(vm.name, OWNER)
    assert native.create_calls == 2 and pvc["metadata"]["annotations"][HANDOFF]


def owner_update(resize, *, running=True):
    store, vm, *_ = resize
    if running:
        store.mode(vm.name, OWNER, "Running")
    store.settings = replace(store.settings, reconcile_interval_seconds=30)
    return update_image(resize, owner_update=True)


def test_update_now_api_requires_owner_and_current_review(resize):
    from fastapi.testclient import TestClient
    from portal.app import create_app
    from test_portal import BASE, HEADERS, Omnigent

    store, vm, _, native, pvc, _ = resize
    store.settings = replace(store.settings, reconcile_interval_seconds=30)
    catalog(store, TARGET)
    path = f"{BASE}/sandboxes/{vm.record.id}"
    with TestClient(create_app(store.settings, store, Omnigent())) as browser:
        data = browser.get(path + "/configuration", headers=HEADERS).json()
        body = dict(
            uid=data["uid"], revision=data["revision"], target_image=TARGET,
            profile_revision=data["profile_changes"]["latest_revision"], confirm=True,
        )
        def submit(headers=HEADERS, **changes):
            return browser.post(path + "/update", json={**body, **changes}, headers=headers)

        assert submit({**HEADERS, "Cookie": "session=bob"}).status_code == 404
        assert submit(confirm=False).status_code == 422
        assert submit(target_image=TARGET[:-1] + "b").status_code == 409
        assert submit(revision=1).status_code == 409
        assert native.create_calls == 1
        assert submit().status_code == 202
        assert submit().status_code == 409
        assert not store.reconcile_resources()
        final = store.get(vm.name, OWNER)
        assert not final.record.operation and final.requested_mode == "Suspended"
        assert pvc["metadata"]["ownerReferences"][0]["uid"] == final.uid
        assert native.create_calls == 2


def test_running_update_persists_power_across_cutover_and_loss(resize, monkeypatch):
    from portal.integrations.openshell import update
    from portal.sandboxes import Store
    from portal.storage import open_store
    from portal.storage.database import DatabaseSettings

    store, vm, kube, native, pvc, _ = resize
    disk = pvc["metadata"]["uid"]
    store.metadata.save_mcp(vm.record.id, {"enabled": True},
                            expected_revision=store.get(vm.name, OWNER).record.revision)
    first = owner_update(resize)
    assert first.state == "Updating" and not store.status_view(first)["profile_update"]
    assert first.record.operation.parameters["phase"] == "stop"

    def timeout(*args):
        raise HTTPException(504, "No supervisor")

    monkeypatch.setattr(update, "stop_services", timeout)
    assert not store.reconcile_resources()
    stopped = store.get(vm.name, OWNER)
    assert stopped.record.operation.parameters["phase"] == "replace"
    assert stopped.record.requested_mode == "running"
    finish = store.metadata.finish_replacement
    def lost(*args, **kwargs):
        finish(*args, **kwargs)
        raise SystemExit("lost after commit")
    monkeypatch.setattr(store.metadata, "finish_replacement", lost)
    with pytest.raises(SystemExit):
        store.reconcile_resources()
    saved = store.metadata.get_sandbox(vm.record.id)
    assert saved.operation.parameters["phase"] == "restore"
    assert saved.binding.key != vm.uid
    assert saved.mcp.enabled and saved.profile_snapshot["revision"] == store.profiles.get().revision

    replica = Store(
        store.settings, custom=kube, core=kube, namespaces=store._backend(vm.record).catalog.namespaces,
        metadata=open_store(DatabaseSettings(url=f"sqlite:///{kube.metadata_directory.name}/metadata.db")),
    )
    replica.integrations.items["openShell"].gateway = store._backend(vm.record).gateway
    agent = SimpleNamespace(name="agent", ready=True, image_id="unconfirmed")
    read = kube.read_namespaced_pod

    def live(*args, **kwargs):
        pod = read(*args, **kwargs)
        pod.status.container_statuses = [agent]
        return pod

    monkeypatch.setattr(kube, "read_namespaced_pod", live)
    try:
        assert not replica.reconcile_resources()
        assert replica.get(vm.name, OWNER).state == "Updating"
        agent.image_id = "docker-pullable://" + TARGET
        assert not replica.reconcile_resources()
        final = replica.get(vm.name, OWNER)
        assert final.record.operation is None and final.requested_mode == "Running"
        assert replica.configuration(final)["image_verification"] == "verified"
        assert final.allocation == vm.allocation
        assert pvc["metadata"]["uid"] == disk and native.create_calls == 2
        assert sum(name == "start" for name, *_ in native.calls) == 2
    finally:
        replica.close()


def test_stale_review_cannot_stop_running_source(resize):
    store, vm, _, native, _, _ = resize
    owner_update(resize)
    catalog(store, TARGET[:-1] + "c")
    native.calls.clear()
    assert not store.reconcile_resources()
    assert not store.get(vm.name, OWNER).record.operation
    assert not any(call[0] in {"stop", "delete"} for call in native.calls)


def test_unsafe_workspace_pauses_without_owner_retry(resize):
    store, vm, _, native, pvc, _ = resize
    current = owner_update(resize)
    pvc["spec"]["volumeName"] = "unexpected"
    native.calls.clear()
    assert not store.reconcile_resources()
    status = store.status_view(store.get(vm.name, OWNER))
    assert status["operation"]["retryable"] is False
    assert status["operation"]["state"] == "needs_attention"
    with pytest.raises(HTTPException, match="administrator"):
        store.retry(vm.name, OWNER, current.record.operation.request_id)
    assert not any(call[0] in {"stop", "delete"} for call in native.calls)


def test_transient_update_failures_offer_only_fenced_retry(resize, monkeypatch):
    from portal.integrations.openshell import update
    store, vm, _, native, _, _ = resize
    queued = owner_update(resize, running=False)
    op_id = queued.record.operation.request_id
    clock = [update.time.time()]
    monkeypatch.setattr(update, "time", SimpleNamespace(time=lambda: clock[0]))
    def unavailable(*a, **kw):
        raise HTTPException(503, "internal gateway error")
    with monkeypatch.context() as m:
        m.setattr(native, "CreateSandbox", unavailable)
        for delay in update.RETRY_DELAYS:
            assert not store.reconcile_resources()
            current = store.get(vm.name, OWNER)
            assert current.record.operation.parameters["retry_at"] == clock[0] + delay
            assert not store.reconcile_resources()
            assert store.get(vm.name, OWNER).record.revision == current.record.revision
            clock[0] += delay
        assert not store.reconcile_resources()
    row = store.status_view(store.get(vm.name, OWNER))
    assert row["operation"]["retryable"] and "internal" not in row["message"]
    with pytest.raises(Conflict):
        store.retry(vm.name, OWNER, uuid4())
    store.retry(vm.name, OWNER, op_id)
    with pytest.raises(Conflict):
        store.retry(vm.name, OWNER, op_id)
    assert not store.reconcile_resources()
    assert not store.get(vm.name, OWNER).record.operation
    assert native.create_calls == 2


def test_service_stop_only_targets_running_supervisor_programs(resize, monkeypatch):
    from portal.integrations.openshell import update

    store, vm, kube, native, _, _ = resize
    owner_update(resize)
    calls = []
    replies = iter([
        {"services": [
            {"name": "app", "statename": "RUNNING"},
            {"name": "manual", "statename": "STOPPED"},
            {"name": "bad name", "statename": "RUNNING"},
        ]},
        {},
        {"services": [{"name": "app", "statename": "STOPPED"}]},
    ])

    def run(self, target, request, *, deadline):
        calls.append(request)
        return next(replies)

    monkeypatch.setattr(update.Workspace, "run", run)
    monkeypatch.setattr(store._backend(vm.record), "execution", lambda cr: object())
    assert not store.reconcile_resources()
    assert calls == [{"action": "inspect"}, {"action": "stop", "service": "app"}, {"action": "inspect"}]
    assert native.sandboxes[vm.scope, vm.name].status.phase == pb.SANDBOX_PHASE_STOPPED


def test_lost_stop_response_rechecks_original_claim_before_delete(resize, monkeypatch):
    store, vm, _, native, pvc, _ = resize
    owner_update(resize)
    stop = native.StopSandbox

    def lost(*args, **kwargs):
        stop(*args, **kwargs)
        raise SystemExit("lost after stop")

    with monkeypatch.context() as m:
        m.setattr(native, "StopSandbox", lost)
        m.setattr("portal.integrations.openshell.update.stop_services", lambda *args: None)
        with pytest.raises(SystemExit):
            store.reconcile_resources()
    assert store.get(vm.name, OWNER).record.operation.parameters["shutdown_started"]
    pvc["spec"]["volumeName"] = "unexpected"
    assert not store.reconcile_resources()
    assert store.get(vm.name, OWNER).record.operation.state == "needs_attention"
    assert native.create_calls == 1
    assert pvc["metadata"]["ownerReferences"][0]["uid"] == vm.uid
