"""Stopped, snapshot-protected replacement for the OpenShell Kubernetes driver."""

import hashlib
from copy import deepcopy
from uuid import uuid5

from fastapi import HTTPException
from google.protobuf.json_format import ParseDict
from kubernetes.client import ApiException
from openshell._proto import openshell_pb2 as pb
from openshell._proto import sandbox_pb2 as spb

from ...storage import OPENSHELL_WORKSPACE_REPLACEMENT
from ...telemetry import event
from ..kubernetes.metadata import native_errors
from . import volumes
from .client import scope
from .resize_preflight import inspect_bound_source, verify_mount
from .workspace_handoff import HANDOFF, WorkspaceHandoff

SNAPSHOTS = ("snapshot.storage.k8s.io", "v1")
RESIZE = volumes.PREFIX + "resize-operation"


@native_errors
def plan(backend, record):
    if record.operation or record.requested_mode != "suspended":
        raise HTTPException(
            409, "Wait for suspension and other sandbox operations to finish"
        )
    verify_class(backend, backend.settings.openshell_resize_snapshot_class)
    source = inspect_bound_source(backend, record)
    check_configuration(backend, record, record.manifest)
    return {
        "method": OPENSHELL_WORKSPACE_REPLACEMENT,
        "source": source,
        "source_resources": record.manifest["spec"]["template"]["resources"],
        "snapshot_class": backend.settings.openshell_resize_snapshot_class,
    }


def check_configuration(backend, record, expected):
    cr = backend.bound_resource(record.binding)
    native = backend.native(cr)
    config = backend.config(native)
    selectors = {
        "workspace_scope": scope(record.scope),
        "sandbox": record.name,
        "page_size": 1,
    }
    providers = backend.client.call(
        "ListSandboxProviders", pb.ListSandboxProvidersRequest(**selectors)
    )
    services = backend.client.call("ListServices", pb.ListServicesRequest(**selectors))
    local_settings = any(
        item.HasField("value") and item.scope != spb.SETTING_SCOPE_GLOBAL
        for item in config.settings.values()
    )
    if (
        backend.drift(expected, cr)
        or config.settings_revision
        or local_settings
        or native.spec.providers
        or providers.providers
        or providers.next_page_token
        or services.services
        or services.next_page_token
    ):
        raise HTTPException(
            409, "OpenShell settings differ or require an operator-assisted migration"
        )


def verify_class(backend, snapshot_class):
    custom = backend.catalog.custom
    cls = custom.get_cluster_custom_object(
        *SNAPSHOTS, "volumesnapshotclasses", snapshot_class, _request_timeout=15
    )
    if cls.get("deletionPolicy") != "Retain" or cls["metadata"].get(
        "deletionTimestamp"
    ):
        raise HTTPException(409, "Resize requires a retained CSI snapshot class")


def backup(backend, record, *, create):
    op = record.operation
    src = op.parameters["source"]
    snapshot_class = op.parameters["snapshot_class"]
    custom = backend.catalog.custom
    verify_class(backend, snapshot_class)
    name = "resize-" + op.request_id.hex
    args = (*SNAPSHOTS, record.scope, "volumesnapshots")
    labels = {
        RESIZE: str(op.request_id),
        volumes.UID: src["workspace_uid"],
        volumes.PREFIX + "sandbox-id": str(record.id),
    }
    spec = {
        "volumeSnapshotClassName": snapshot_class,
        "source": {"persistentVolumeClaimName": src["workspace_claim"]},
    }
    try:
        snap = custom.get_namespaced_custom_object(*args, name, _request_timeout=15)
    except ApiException as exc:
        if exc.status != 404 or not create:
            raise
        try:
            snap = custom.create_namespaced_custom_object(
                *args,
                {
                    "apiVersion": "snapshot.storage.k8s.io/v1",
                    "kind": "VolumeSnapshot",
                    "metadata": {"name": name, "labels": labels},
                    "spec": spec,
                },
                _request_timeout=15,
            )
        except ApiException as conflict:
            if conflict.status != 409:
                raise
            snap = custom.get_namespaced_custom_object(*args, name, _request_timeout=15)
    meta, status = snap["metadata"], snap.get("status", {})
    if (
        snap["spec"] != spec
        or any(meta.get("labels", {}).get(k) != v for k, v in labels.items())
        or meta.get("ownerReferences")
        or meta.get("deletionTimestamp")
        or status.get("error")
    ):
        raise HTTPException(
            409,
            "Workspace recovery snapshot changed or failed; operator inspection required",
        )
    if status.get("readyToUse") is not True or not status.get(
        "boundVolumeSnapshotContentName"
    ):
        if create:
            return None
        raise HTTPException(409, "Recorded workspace snapshot is no longer ready")
    receipt = {
        "uid": meta["uid"],
        "name": name,
        "content": status["boundVolumeSnapshotContentName"],
    }
    if not create and op.parameters.get("backup") != receipt:
        raise HTTPException(409, "Workspace recovery snapshot identity changed")
    return receipt


def gateway_allocation(backend, record):
    try:
        return backend.client.get(record.scope, record.name)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return None


def workspace(backend, record):
    pvc = backend.volumes.verify(record.manifest, backend.volumes.read(record.manifest))
    src = record.operation.parameters["source"]
    if (
        pvc["metadata"]["uid"] != src["workspace_uid"]
        or pvc["spec"].get("volumeName") != src["persistent_volume"]
        or pvc.get("status", {}).get("phase") != "Bound"
    ):
        raise HTTPException(
            409, "Original workspace disk identity changed; operator recovery required"
        )
    return pvc


@native_errors
def run(backend, record, check, checkpoint):
    op = record.operation
    src = op.parameters["source"]
    if (
        not backend.can_replace(record.manifest)
        or op.parameters["snapshot_class"]
        != backend.settings.openshell_resize_snapshot_class
    ):
        raise HTTPException(
            409, "Restore the configured resize snapshot class to continue"
        )
    handoff = WorkspaceHandoff(
        record.scope,
        src["workspace_claim"],
        src["workspace_uid"],
        record.name,
        record.binding.key,
        op.request_id,
    )
    custom, core = backend.catalog.custom, backend.catalog.core
    if backend.catalog.namespaces.get(record.scope_owner, record.scope) != record.scope:
        raise HTTPException(409, "OpenShell namespace ownership changed")
    gateway_workspace = backend.client.call(
        "GetWorkspace", pb.GetWorkspaceRequest(name=record.scope)
    ).workspace
    labels = gateway_workspace.metadata.labels
    if (
        labels.get(volumes.PREFIX + "instance") != backend.instance
        or labels.get(volumes.PREFIX + "owner")
        != hashlib.sha256(record.scope_owner.encode()).hexdigest()[:32]
    ):
        raise HTTPException(409, "OpenShell gateway workspace ownership changed")
    original = deepcopy(record.manifest)
    original["spec"]["template"]["resources"] = op.parameters["source_resources"]
    if not op.parameters.get("backup"):
        observed = inspect_bound_source(backend, record)
        if any(observed[k] != src[k] for k in src if k != "sandbox_revision"):
            raise HTTPException(409, "Workspace changed before snapshot")
        check_configuration(backend, record, original)
        check()
        receipt = backup(backend, record, create=True)
        if receipt is None:
            return None
        record = checkpoint(receipt)
        event(
            "resize_backup_confirmed",
            category="audit",
            snapshot=receipt["name"],
            snapshot_uid=receipt["uid"],
            workspace_uid=src["workspace_uid"],
        )
    backup(backend, record, create=False)
    native = gateway_allocation(backend, record)
    source_id = record.binding.reference["sandbox_id"]
    if native and native.metadata.id == source_id:
        if native.status.phase == pb.SANDBOX_PHASE_DELETING:
            return None
        retire_source(backend, record, original, handoff, check)
        native = gateway_allocation(backend, record)
        if native and native.metadata.id == source_id:
            return None
    if native is None:
        native = create_target(backend, record, handoff, check)
        if native is None:
            return None
    workspace(backend, record)
    if (
        native.metadata.id == record.binding.reference["sandbox_id"]
        or native.metadata.annotations.get(RESIZE) != str(op.request_id)
        or native.metadata.annotations.get(volumes.UID) != src["workspace_uid"]
        or native.metadata.annotations.get(volumes.PREFIX + "owner") != record.owner
    ):
        raise HTTPException(
            409,
            "Replacement identity is unconfirmed; original workspace and recovery snapshot are retained",
        )
    if native.status.phase in {
        pb.SANDBOX_PHASE_STARTING,
        pb.SANDBOX_PHASE_PROVISIONING,
        pb.SANDBOX_PHASE_STOPPING,
    }:
        return None
    check()
    cr = backend.record(native, bind_workspace=False)
    check()
    stopped = backend.mode(
        cr, "Suspended", gateway_request_id=uuid5(op.request_id, "stop-target")
    )
    if backend.native(stopped).status.phase != pb.SANDBOX_PHASE_STOPPED:
        return None
    backend.volumes.require_unmounted(stopped)
    verify_mount(stopped, src["workspace_claim"], src["home"])
    backend.validate_created(stopped, record.manifest)
    if backend.drift(record.manifest, stopped):
        raise HTTPException(
            409,
            "Replacement configuration differs; workspace recovery snapshot retained",
        )
    check()
    handoff.transfer(core, custom, replacement_uid=cr["metadata"]["uid"])
    volumes.require_sandbox_owner(cr, workspace(backend, record))
    return backend.binding(cr)


def retire_source(backend, record, original, handoff, check):
    cr = backend.bound_resource(record.binding)
    if (
        cr["metadata"]["generation"]
        != record.operation.parameters["source"]["native_generation"]
    ):
        raise HTTPException(
            409, "Source VM changed since the workspace snapshot was requested"
        )
    backend.require_stopped(cr)
    check_configuration(backend, record, original)
    inspect_bound_source(backend, record, retained_marker=handoff.marker)
    check()
    handoff.transfer(backend.catalog.core, backend.catalog.custom)
    # Read back the committed retention before issuing the name-based deletion.
    pvc = workspace(backend, record)
    require_retained(pvc, handoff)
    backend.volumes.require_unmounted(cr)
    check()
    backend.delete(
        cr, gateway_request_id=uuid5(record.operation.request_id, "delete-source")
    )


def create_target(backend, record, handoff, check):
    try:
        backend.catalog.custom.get_namespaced_custom_object(
            "agents.x-k8s.io",
            "v1beta1",
            record.scope,
            "sandboxes",
            record.name,
            _request_timeout=15,
        )
    except ApiException as exc:
        if exc.status != 404:
            raise
    else:
        return None
    require_retained(workspace(backend, record), handoff)
    backend.volumes.require_unmounted(record.manifest)
    meta = record.manifest["metadata"]
    check()
    return backend.client.call(
        "CreateSandbox",
        pb.CreateSandboxRequest(
            name=record.name,
            workspace_scope=scope(record.scope),
            request_id=str(uuid5(record.operation.request_id, "create-target")),
            labels={
                **meta["labels"],
                volumes.PREFIX + "instance": backend.instance,
            },
            annotations={
                **meta["annotations"],
                volumes.UID: handoff.claim_uid,
                RESIZE: str(record.operation.request_id),
            },
            spec=ParseDict(record.manifest["spec"], pb.SandboxSpec()),
        ),
        timeout=90,
    ).sandbox


def require_retained(pvc, handoff):
    meta = pvc["metadata"]
    if (
        meta.get("ownerReferences")
        or meta.get("annotations", {}).get(HANDOFF) != handoff.marker
    ):
        raise HTTPException(409, "Original workspace retention could not be confirmed")
