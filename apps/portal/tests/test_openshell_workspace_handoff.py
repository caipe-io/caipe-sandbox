"""Regression coverage for retries and ownership conflicts during a stopped resize."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from kubernetes.client import ApiException
from portal.integrations.openshell.workspace_handoff import HANDOFF, WorkspaceHandoff
from test_openshell import runtime_class  # noqa: F401 (pytest fixture)
from test_openshell_volumes import storage_store
from test_portal import OWNER


@pytest.fixture
def source():
    op = WorkspaceHandoff("test", "volume", "disk-uid", "vm", "original", uuid4())
    owner = SimpleNamespace(
        api_version="agents.x-k8s.io/v1beta1", kind="Sandbox", name="vm", uid="original"
    )
    meta = SimpleNamespace(
        uid="disk-uid",
        deletion_timestamp=None,
        annotations={"test": "keep"},
        owner_references=[owner],
        resource_version="12",
    )
    core, custom = Mock(), Mock()
    core.read_namespaced_persistent_volume_claim.return_value = SimpleNamespace(
        metadata=meta, status=SimpleNamespace(phase="Bound")
    )
    core.list_namespaced_pod.return_value.items = []
    cr = {
        "metadata": {"uid": "original"},
        "spec": {
            "operatingMode": "Suspended",
            "podTemplate": {
                "spec": {
                    "volumes": [{"persistentVolumeClaim": {"claimName": "volume"}}]
                }
            },
        },
    }
    custom.get_namespaced_custom_object.return_value = cr
    return op, core, custom, meta, cr


def test_retain_and_bind_retry(source):
    op, core, custom, meta, cr = source
    patch = core.patch_namespaced_persistent_volume_claim
    op.transfer(core, custom)
    checks, version, annotations, owners = patch.call_args.args[2]
    assert checks == {"op": "test", "path": "/metadata/uid", "value": "disk-uid"}
    assert version == {"op": "test", "path": "/metadata/resourceVersion", "value": "12"}
    assert owners["value"] == []
    meta.annotations, meta.owner_references = annotations["value"], []
    assert meta.annotations == {"test": "keep", HANDOFF: op.marker}
    op.transfer(core, custom)
    assert patch.call_count == 1
    with pytest.raises(HTTPException):
        replace(op, operation_id=uuid4()).transfer(core, custom)
    cr["metadata"]["uid"] = "dest"
    with pytest.raises(HTTPException):
        replace(op, operation_id=uuid4()).transfer(core, custom, replacement_uid="dest")
    with pytest.raises(HTTPException):
        op.transfer(core, custom, replacement_uid="other")
    assert patch.call_count == 1
    op.transfer(core, custom, replacement_uid="dest")
    assert patch.call_args.args[2][-2]["value"] == {"test": "keep"}
    assert patch.call_args.args[2][-1]["value"][0]["uid"] == "dest"
    meta.annotations = {"test": "keep"}
    meta.owner_references = [
        SimpleNamespace(
            kind="Sandbox", api_version="agents.x-k8s.io/v1beta1", name="vm", uid="dest"
        )
    ]
    op.transfer(core, custom, replacement_uid="dest")
    assert patch.call_count == 2


@pytest.mark.parametrize(
    "hazard",
    [
        "running",
        "mounted",
        "deleted",
        "new disk",
        "foreign owner",
        "different mount",
        "stale version",
    ],
)
def test_conflicts_stop_handoff(source, hazard):
    op, core, custom, meta, cr = source
    if hazard == "running":
        cr["spec"]["operatingMode"] = "Running"
    elif hazard == "mounted":
        volume = SimpleNamespace(
            persistent_volume_claim=SimpleNamespace(claim_name=op.claim)
        )
        core.list_namespaced_pod.return_value.items = [
            SimpleNamespace(spec=SimpleNamespace(volumes=[volume]))
        ]
    elif hazard == "deleted":
        cr["metadata"]["deletionTimestamp"] = "now"
    elif hazard == "new disk":
        meta.uid = "different"
    elif hazard == "foreign owner":
        meta.owner_references[0].uid = "foreign"
    elif hazard == "different mount":
        cr["spec"]["podTemplate"]["spec"]["volumes"] = []
    else:
        core.patch_namespaced_persistent_volume_claim.side_effect = ApiException(422)
    with pytest.raises(HTTPException) as exc:
        op.transfer(core, custom)
    assert exc.value.status_code == 409
    assert core.patch_namespaced_persistent_volume_claim.call_count == int(
        hazard == "stale version"
    )


def test_ordinary_create_binding_and_cleanup_leave_retained_workspace_alone():
    _, store, kube, _ = storage_store()
    vm = store.create(OWNER)
    backend = store.integrations.items["openShell"]
    pvc = next(iter(kube.pvcs.values()))
    pvc["metadata"].pop("ownerReferences")
    pvc["metadata"].setdefault("annotations", {})[HANDOFF] = str(uuid4())
    for method, resource in (
        (backend.volumes.ensure, vm.record.manifest),
        (backend.volumes.bind, vm.reference),
        (backend.volumes.cancel, vm.record.manifest),
    ):
        with pytest.raises(HTTPException, match="reserved"):
            method(resource)
    assert list(kube.pvcs.values()) == [pvc]
    assert not pvc["metadata"].get("ownerReferences")
