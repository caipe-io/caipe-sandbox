"""Stopped, same-volume replacement for the OpenShell Kubernetes driver."""

import hashlib
import json
from copy import deepcopy
from uuid import uuid5

from fastapi import HTTPException
from google.protobuf.json_format import ParseDict
from kubernetes.client import ApiException
from openshell._proto import openshell_pb2 as pb
from openshell._proto import sandbox_pb2 as spb

from ...storage import (
    OPENSHELL_STOPPED_UPDATE, OPENSHELL_PROFILE_UPDATES, OPENSHELL_UPDATE,
    OPENSHELL_WORKSPACE_REPLACEMENT, Conflict,
)
from ..kubernetes.metadata import native_errors
from . import volumes
from .client import scope
from .resize_preflight import inspect_bound_source, verify_mount
from .service import main_process_result
from .workspace_handoff import HANDOFF, WorkspaceHandoff

RESIZE = volumes.PREFIX + "resize-operation"


class ReviewRequired(Conflict):
    """The catalog changed while the original VM still owns its workspace."""


def review_digest(source, target):
    return hashlib.sha256(json.dumps([source, target], sort_keys=True).encode()).hexdigest()


@native_errors
def plan(backend, record, *, target_profile=None, target_spec=None, owner_update=False):
    running = owner_update and target_spec is not None and record.requested_mode == "running"
    if record.operation or (not running and record.requested_mode != "suspended"):
        raise HTTPException(
            409, "Wait for suspension and other sandbox operations to finish"
        )
    source = inspect_bound_source(backend, record, running=running)
    check_configuration(backend, record, record.provider_manifest, target_spec)
    if target_profile is not None:
        spec = record.provider_manifest["spec"]
        driver = volumes.workspace_driver_config(source["workspace_claim"], source["home"])
        for reviewed in (spec, target_spec):
            if (reviewed["template"].get("driver_config") != driver
                    or volumes.home_path(reviewed) != source["home"]):
                raise HTTPException(409, "Unexpected workspace driver configuration")
        verify_image(backend.bound_resource(record.binding), spec["template"]["image"])
        target_profile["spec"] = target_spec
        target_profile["image_workspace"] = {
            k: source[k] for k in ("workspace_claim", "workspace_uid", "persistent_volume", "home")
        }
        return {
            "method": OPENSHELL_UPDATE if owner_update else OPENSHELL_STOPPED_UPDATE,
            "phase": "stop" if running else "replace",
            "source": source,
            "source_revision": record.profile_snapshot["revision"],
            "target_profile": target_profile,
            "review_digest": review_digest(spec, target_spec),
        }
    return {
        "method": OPENSHELL_WORKSPACE_REPLACEMENT,
        "source": source,
        "source_resources": record.provider_manifest["spec"]["template"]["resources"],
    }


def check_configuration(backend, record, expected, target_spec=None):
    cr = backend.bound_resource(record.binding)
    native = backend.native(cr)
    config = backend.config(native)
    if target_spec is None and record.operation:
        target_spec = record.operation.parameters.get("target_profile", {}).get("spec")
    if (target_spec and config.policy_source == spb.POLICY_SOURCE_GLOBAL
            and expected["spec"]["policy"] != target_spec["policy"]):
        raise HTTPException(409, "Your administrator manages these rules through a global policy.")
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


def gateway_allocation(backend, record):
    try:
        return backend.client.get(record.scope, record.name)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        return None


def verify_image(cr, expected):
    containers = cr["spec"]["podTemplate"]["spec"]["containers"]
    if [c.get("image") for c in containers if c["name"] == "agent"] != [expected]:
        raise HTTPException(409, "OpenShell agent image differs from the reviewed image")


def workspace(backend, record):
    return verify_workspace(backend, record.provider_manifest, record.operation.parameters["source"])


def verify_workspace(backend, resource, src):
    pvc = backend.volumes.verify(resource, backend.volumes.read(resource))
    if (
        pvc["metadata"]["name"] != src["workspace_claim"]
        or pvc["metadata"]["uid"] != src["workspace_uid"]
        or pvc["spec"].get("volumeName") != src["persistent_volume"]
        or pvc.get("status", {}).get("phase") != "Bound"
    ):
        raise HTTPException(
            409, "Original workspace disk identity changed; operator recovery required"
        )
    return pvc


def verify_namespace(backend, record):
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


def verify_review(record):
    params = record.operation.parameters
    source = record.provider_manifest["spec"]
    target = params["target_profile"]["spec"]
    if "review_digest" in params:
        matches = review_digest(source, target) == params["review_digest"]
    else:
        # Older in-flight approvals cover an image change only.
        expected = deepcopy(source)
        expected["template"]["image"] = target["template"]["image"]
        matches = expected == target
    if not matches or record.profile_snapshot["revision"] != params["source_revision"]:
        raise HTTPException(409, "The reviewed settings changed. Review the update again.")


@native_errors
def run(backend, record, check, remember_target):
    op = record.operation
    src = op.parameters["source"]
    if not backend.can_replace(record.provider_manifest):
        raise HTTPException(409, "A portal-managed workspace is required for replacement")
    handoff = WorkspaceHandoff(
        record.scope,
        src["workspace_claim"],
        src["workspace_uid"],
        record.name,
        record.binding.key,
        op.request_id,
    )
    custom, core = backend.catalog.custom, backend.catalog.core
    verify_namespace(backend, record)
    original = deepcopy(record.provider_manifest)
    updating = op.parameters["method"] in OPENSHELL_PROFILE_UPDATES
    if updating:
        target = op.parameters["target_profile"]
        verify_review(record)
    else:
        original["spec"]["template"]["resources"] = op.parameters["source_resources"]
    native = gateway_allocation(backend, record)
    target_id = op.parameters.get("target_id")
    if target_id and (native is None or native.metadata.id != target_id):
        raise HTTPException(
            409, "Recorded replacement is missing or changed. Operator recovery required"
        )
    source_id = record.binding.reference["sandbox_id"]
    if native and native.metadata.id == source_id:
        if native.status.phase == pb.SANDBOX_PHASE_DELETING:
            return None
        retire_source(backend, record, original, handoff, check)
        native = gateway_allocation(backend, record)
        if native and native.metadata.id == source_id:
            return None
    if updating:
        record = record.model_copy(update={"manifest": {**record.manifest, "spec": target["spec"]}})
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
            "Cannot confirm the replacement VM identity",
        )
    if updating:
        if not target_id:
            remember_target(native.metadata.id)
        if main_process_result(native.status) or native.status.phase == pb.SANDBOX_PHASE_ERROR:
            raise HTTPException(409, "Replacement startup failed or exited. Inspect the existing runtime")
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
    status = backend.native(stopped).status
    if main_process_result(status):
        if updating:
            raise HTTPException(409, "Replacement startup exited before suspension")
        volumes.verify_inactive_consumers(
            stopped, backend.volumes.workspace_pods(stopped)
        )
    elif status.phase == pb.SANDBOX_PHASE_STOPPED:
        backend.volumes.require_unmounted(stopped)
    elif status.phase == pb.SANDBOX_PHASE_ERROR:
        raise HTTPException(
            409,
            "OpenShell could not stop the replacement; inspect its runtime status before retrying",
        )
    else:
        return None
    if updating:
        if stopped["spec"].get("operatingMode") != "Suspended":
            return None
        verify_image(stopped, target["spec"]["template"]["image"])
    verify_mount(stopped, src["workspace_claim"], src["home"])
    backend.validate_created(stopped, record.provider_manifest)
    if backend.drift(record.provider_manifest, stopped):
        raise HTTPException(
            409,
            "Replacement configuration differs from the requested configuration",
        )
    check()
    handoff.transfer(core, custom, replacement_uid=cr["metadata"]["uid"])
    volumes.require_sandbox_owner(cr, workspace(backend, record))
    return backend.binding(cr)


def retire_source(backend, record, original, handoff, check):
    cr = backend.bound_resource(record.binding)
    backend.require_stopped(cr)
    check_configuration(backend, record, original)
    observed = inspect_bound_source(backend, record, retained_marker=handoff.marker)
    source = record.operation.parameters["source"]
    if any(
        observed[key] != source[key]
        for key in (
            "native_generation",
            "workspace_uid",
            "persistent_volume",
            "workspace_claim",
            "home",
        )
    ):
        raise HTTPException(
            409, "Source VM or workspace changed since replacement was requested"
        )
    if record.operation.parameters["method"] in OPENSHELL_PROFILE_UPDATES:
        target = record.operation.parameters["target_profile"]
        verify_image(cr, original["spec"]["template"]["image"])
        # After retention, finish the exact reviewed target even during a catalog rollout.
        if record.requested_mode != "running" and not workspace(backend, record)["metadata"].get("annotations", {}).get(HANDOFF):
            latest = backend.store.profiles.items.get(target["id"])
            if not latest or latest.revision != target["revision"]:
                raise ReviewRequired("Profile revision changed. Review the update again")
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
    backend.volumes.require_unmounted(record.provider_manifest)
    meta = record.provider_manifest["metadata"]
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
            spec=ParseDict(record.provider_manifest["spec"], pb.SandboxSpec()),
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
