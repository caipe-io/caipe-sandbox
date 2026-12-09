"""A resize inspection accepts an existing stopped PVC-backed VM without mutation."""

from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from portal.integrations.openshell import volumes
from portal.integrations.openshell.resize_preflight import inspect_source
from test_openshell import (
    runtime_class,  # noqa: F401 (pytest fixture)
    setup_store,
)
from test_openshell_volumes import storage_store
from test_portal import OWNER


@pytest.fixture
def stopped():
    _, store, kube, native = storage_store()
    vm = store.create(OWNER)
    store.mode(str(vm.record.id), OWNER, "Suspended")
    cr = kube.items[vm.scope, vm.name]
    pvc = next(iter(kube.pvcs.values()))
    pvc.update(status={"phase": "Bound"})
    pvc["spec"]["volumeName"] = "bound-test-volume"
    pod = cr["spec"]["podTemplate"]["spec"]
    agent = next(c for c in pod["containers"] if c["name"] == "agent")
    agent["volumeMounts"] = [{"name": "portal-workspace", "mountPath": "/sandbox/home"}]
    return store, vm, kube, native, cr, pvc


def test_inspect_existing_allocation_is_read_only(stopped):
    store, vm, _, native, cr, pvc = stopped
    before = deepcopy((cr, pvc, store.metadata.get_sandbox(vm.record.id)))
    native.calls.clear()
    result = inspect_source(store, vm.record.id)
    assert result["workspace_uid"] == pvc["metadata"]["uid"]
    assert result["native_uid"] == vm.uid
    assert result["sandbox_id"] == str(vm.record.id)
    assert result["home"] == "/sandbox/home"
    assert result["persistent_volume"] == "bound-test-volume"
    assert (cr, pvc, store.metadata.get_sandbox(vm.record.id)) == before
    assert all(call[0] == "get" for call in native.calls)


@pytest.mark.parametrize(
    "change", ["claim", "owner", "unbound", "mount", "pod", "deleted", "uid"]
)
def test_inspection_refuses_unsafe_source(stopped, monkeypatch, change):
    store, vm, kube, _, cr, pvc = stopped
    if change == "claim":
        pvc["metadata"]["uid"] = str(uuid4())
    elif change == "owner":
        pvc["metadata"]["ownerReferences"][0]["uid"] = str(uuid4())
    elif change == "unbound":
        pvc["status"]["phase"] = "Pending"
    elif change == "mount":
        cr["spec"]["podTemplate"]["spec"]["containers"][0]["volumeMounts"][0][
            "mountPath"
        ] = "/other"
    elif change == "pod":
        pod = {
            "spec": {
                "volumes": [
                    {"persistentVolumeClaim": {"claimName": volumes.claim_name(cr)}}
                ]
            }
        }
        monkeypatch.setattr(
            kube, "list_namespaced_pod", lambda *a, **k: SimpleNamespace(items=[pod])
        )
    elif change == "deleted":
        cr["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    else:
        cr["metadata"]["uid"] = str(uuid4())
    with pytest.raises(HTTPException) as exc:
        inspect_source(store, vm.record.id)
    assert exc.value.status_code == 409


def test_running_and_gateway_storage_are_ineligible():
    _, store, _, _ = setup_store()
    vm = store.create(OWNER)
    with pytest.raises(HTTPException, match="suspension"):
        inspect_source(store, vm.record.id)
    store.mode(str(vm.record.id), OWNER, "Suspended")
    with pytest.raises(HTTPException, match="portal-managed"):
        inspect_source(store, vm.record.id)
