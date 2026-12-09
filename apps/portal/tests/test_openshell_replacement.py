"""Exercise the resource API's stopped replacement and retried external writes."""

import json
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from kubernetes import client
from kubernetes.client import ApiException
from portal.integrations.openshell import volumes
from portal.integrations.openshell.workspace_handoff import HANDOFF
from test_openshell import runtime_class  # noqa: F401
from test_openshell_resize_preflight import stopped  # noqa: F401
from test_portal import OWNER


@pytest.fixture
def resize(stopped, monkeypatch):  # noqa: F811 (shared pytest fixture)
    store, vm, kube, native, _, pvc = stopped
    backend = store._backend(vm.record)
    backend.settings = replace(backend.settings, openshell_resize_snapshot_class="keep")
    snapshots = {}
    read, create = (
        kube.get_namespaced_custom_object,
        kube.create_namespaced_custom_object,
    )

    def read_object(group, version, ns, plural, name, **kwargs):
        if plural != "volumesnapshots":
            return read(group, version, ns, plural, name, **kwargs)
        if name not in snapshots:
            raise ApiException(404)
        return deepcopy(snapshots[name])

    def create_object(group, version, ns, plural, body, **kwargs):
        if plural != "volumesnapshots":
            result = create(group, version, ns, plural, body, **kwargs)
            result["metadata"]["uid"] = str(uuid4())
            kube.items[ns, body["metadata"]["name"]] = deepcopy(result)
            return result
        assert not snapshots
        snap = deepcopy(body)
        snap["metadata"]["uid"] = str(uuid4())
        snapshots[snap["metadata"]["name"]] = snap
        return deepcopy(snap)

    monkeypatch.setattr(kube, "get_namespaced_custom_object", read_object)
    monkeypatch.setattr(kube, "create_namespaced_custom_object", create_object)
    monkeypatch.setattr(
        kube,
        "get_cluster_custom_object",
        lambda *a, **k: {"metadata": {}, "deletionPolicy": "Retain"},
        raising=False,
    )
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

    monkeypatch.setattr(kube, "read_namespaced_persistent_volume_claim", typed)
    monkeypatch.setattr(kube, "patch_namespaced_persistent_volume_claim", patch)
    target = backend.allocation(vm.record.manifest).model_copy(
        update={"cpu_limit_millicores": 3000}
    )
    return store, vm, kube, native, pvc, snapshots, target


def begin(resize):
    store, vm, _, native, pvc, snapshots, size = resize
    result = store.configure(vm.name, OWNER, size)
    assert result.state == "Resizing"
    assert result.record.binding == vm.record.binding
    assert native.create_calls == 1
    assert pvc["metadata"]["ownerReferences"][0]["uid"] == vm.uid
    (snap,) = snapshots.values()
    snap["status"] = {"readyToUse": True, "boundVolumeSnapshotContentName": "content-1"}
    return snap


@pytest.mark.parametrize("crash", ["delete", "create", "cutover", "none"])
def test_resume_preserves_disk_and_logical_identity(resize, crash, monkeypatch):
    store, vm, _, native, pvc, _, size = resize
    disk_uid = pvc["metadata"]["uid"]
    begin(resize)
    before = store.metadata.get_sandbox(vm.record.id)
    if crash != "none":
        obj, method = {
            "delete": (native, "DeleteSandbox"),
            "create": (native, "CreateSandbox"),
            "cutover": (store.metadata, "finish_replacement"),
        }[crash]
        original = getattr(obj, method)

        def lost(*a, **kw):
            if crash != "cutover":
                original(*a, **kw)
            raise HTTPException(504, "Simulated interruption")

        with monkeypatch.context() as m:
            m.setattr(obj, method, lost)
            with pytest.raises(HTTPException, match="interruption"):
                store.retry(vm.name, OWNER)
        pending = store.metadata.get_sandbox(vm.record.id)
        assert pending.operation.parameters["backup"]["content"] == "content-1"
        assert pending.binding == vm.record.binding
        assert pvc["metadata"]["uid"] == disk_uid
    result = store.retry(vm.name, OWNER)
    assert result.record.operation is None and result.record.id == vm.record.id
    assert result.record.binding.key != vm.uid and native.create_calls == 2
    assert result.record.mcp == before.mcp and result.record.grants == before.grants
    assert result.requested_mode == "Suspended"
    assert result.allocation == size.model_dump()
    assert pvc["metadata"]["uid"] == disk_uid
    assert pvc["metadata"]["ownerReferences"][0]["uid"] == result.uid
    assert HANDOFF not in pvc["metadata"]["annotations"]


def test_snapshot_error_preserves_original(resize):
    store, vm, kube, native, pvc, _, _ = resize
    snap = begin(resize)
    snap["status"]["error"] = {"message": "CSI failed"}
    with pytest.raises(HTTPException, match="snapshot"):
        store.retry(vm.name, OWNER)
    assert (vm.scope, vm.name) in kube.items and native.create_calls == 1
    assert pvc["metadata"]["ownerReferences"] == [volumes.sandbox_owner(vm.reference)]


def test_changed_snapshot_after_source_removal_never_creates_target(
    resize, monkeypatch
):
    store, vm, _, native, pvc, _, _ = resize
    snap = begin(resize)
    delete = native.DeleteSandbox

    def lost(*a, **kw):
        delete(*a, **kw)
        raise HTTPException(504, "response lost")

    with monkeypatch.context() as m:
        m.setattr(native, "DeleteSandbox", lost)
        with pytest.raises(HTTPException, match="response lost"):
            store.retry(vm.name, OWNER)
    snap["metadata"]["uid"] = str(uuid4())
    with pytest.raises(HTTPException, match="snapshot identity changed"):
        store.retry(vm.name, OWNER)
    assert native.create_calls == 1 and not pvc["metadata"]["ownerReferences"]
    assert pvc["metadata"]["annotations"][HANDOFF]


def test_snapshot_class_must_retain_data_before_operation(resize, monkeypatch):
    store, vm, kube, native, pvc, snapshots, size = resize
    monkeypatch.setattr(
        kube,
        "get_cluster_custom_object",
        lambda *a, **k: {"metadata": {}, "deletionPolicy": "Delete"},
    )
    with pytest.raises(HTTPException, match="retained CSI"):
        store.configure(vm.name, OWNER, size)
    assert not snapshots and not store.metadata.get_sandbox(vm.record.id).operation
    assert native.create_calls == 1 and pvc["metadata"]["ownerReferences"]


def test_reconciler_completes_pending_snapshot(resize):
    store, vm, _, _, _, _, _ = resize
    begin(resize)
    assert not store.reconcile_resources()
    final = store.get(vm.name, OWNER)
    assert final.record.operation is None and final.uid != vm.uid


def test_hidden_second_disk_requires_manual_migration(resize):
    store, vm, kube, _, pvc, _, size = resize
    second = deepcopy(pvc)
    second["metadata"].update(name="other-disk", uid=str(uuid4()))
    kube.pvcs[vm.scope, "other-disk"] = second
    with pytest.raises(HTTPException, match="Additional owned disks"):
        store.configure(vm.name, OWNER, size)
    assert store.metadata.get_sandbox(vm.record.id).operation is None


def test_namespace_revocation_preserves_source_and_snapshot(resize, monkeypatch):
    store, vm, _, native, pvc, _, _ = resize
    begin(resize)
    monkeypatch.setattr(store.namespace_access, "allowed", lambda *a, **k: False)
    with pytest.raises(HTTPException) as error:
        store.retry(vm.name, OWNER)
    assert error.value.status_code == 403
    assert (
        native.create_calls == 1
        and pvc["metadata"]["ownerReferences"][0]["uid"] == vm.uid
    )


def test_separate_replica_resumes_with_existing_route(resize):
    from portal.sandboxes import Store
    from portal.storage import open_store
    from portal.storage.database import DatabaseSettings

    store, vm, kube, native, pvc, _, _ = resize
    key = vm.record.id
    route = {
        "enabled": True,
        "port": 8080,
        "sharing": {"mode": "specific", "members": ["viewer@example.com"]},
    }
    store.metadata.save_attachment(
        key,
        "exposedPorts",
        "8080",
        "none",
        route,
        store.metadata.get_sandbox(key).revision,
    )
    begin(resize)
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
    try:
        final = replica.retry(str(key), OWNER)
        assert not final.record.operation and final.uid != vm.uid
        assert (
            replica.metadata.attachments(key, "exposedPorts", 8080)["8080"]["desired"]
            == route
        )
        assert (
            native.create_calls == 2
            and pvc["metadata"]["ownerReferences"][0]["uid"] == final.uid
        )
    finally:
        replica.close()
        replica.metadata.close()


@pytest.mark.parametrize("change", ["missing", "same-name-new-disk"])
def test_missing_original_disk_never_provisions_an_empty_replacement(
    resize, monkeypatch, change
):
    store, vm, kube, native, pvc, _, _ = resize
    begin(resize)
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
    else:
        pvc["metadata"]["uid"] = str(uuid4())
    with pytest.raises(HTTPException, match="disk"):
        store.retry(vm.name, OWNER)
    pending = store.metadata.get_sandbox(vm.record.id)
    assert pending.binding == vm.record.binding
    assert pending.operation.parameters["backup"]["content"] == "content-1"
    assert native.create_calls == 1
