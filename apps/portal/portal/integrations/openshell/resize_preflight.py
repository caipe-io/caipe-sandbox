"""Read-only operator inspection of the source workspace for a stopped resize."""

import argparse
import json
from uuid import UUID

from fastapi import HTTPException
from openshell._proto import openshell_pb2 as pb

from ...config import Settings
from ...storage import StorageError
from ..kubernetes.metadata import native_errors
from . import volumes
from .workspace_handoff import HANDOFF


@native_errors
def inspect_source(store, sandbox_id):
    record = store.metadata.get_sandbox(sandbox_id)
    if record is None or record.deleted_at or record.provider != "openShell":
        raise HTTPException(404, "Existing OpenShell sandbox required")
    if record.operation or not record.binding or record.requested_mode != "suspended":
        raise HTTPException(
            409, "Wait for suspension and all pending operations to finish"
        )
    backend = store.integrations.items.get("openShell")
    if not backend or record.provider_instance != backend.provider_instance:
        raise HTTPException(409, "Recorded OpenShell provider instance is unavailable")
    return inspect_bound_source(backend, record)


@native_errors
def inspect_bound_source(backend, record, *, retained_marker=None, running=False):
    cr = backend.bound_resource(record.binding)
    meta = cr["metadata"]
    gateway = backend.native(cr)
    if (
        meta.get("deletionTimestamp")
        or cr["spec"].get("operatingMode") != ("Running" if running else "Suspended")
        or gateway.status.phase != (pb.SANDBOX_PHASE_READY if running else pb.SANDBOX_PHASE_STOPPED)
    ):
        raise HTTPException(
            409, "Wait for the running sandbox to be ready" if running
            else "Both OpenShell and its native sandbox must be stopped"
        )
    if not volumes.managed(cr) or not volumes.managed(record.provider_manifest):
        raise HTTPException(409, "This sandbox has no portal-managed workspace PVC")
    if (
        meta["namespace"] != record.scope
        or meta["annotations"].get(volumes.PREFIX + "owner") != record.owner
        or meta["annotations"].get(volumes.PREFIX + "request-id")
        != record.provider_manifest["metadata"]["annotations"].get(volumes.PREFIX + "request-id")
    ):
        raise HTTPException(409, "Saved and live workspace ownership differ")
    pvc = backend.volumes.verify(cr, backend.volumes.read(cr))
    marker = (pvc["metadata"].get("annotations") or {}).get(HANDOFF)
    if marker is not None:
        if marker != retained_marker or pvc["metadata"].get("ownerReferences"):
            raise HTTPException(
                409, "Workspace disk is reserved by a different operation"
            )
    else:
        volumes.require_sandbox_owner(cr, pvc)
    if pvc.get("status", {}).get("phase") != "Bound" or not pvc["spec"].get(
        "volumeName"
    ):
        raise HTTPException(409, "Workspace disk is not bound to a persistent volume")
    home = volumes.home_path(record.provider_manifest["spec"])
    verify_mount(cr, pvc["metadata"]["name"], home)
    for item in backend.catalog.core.list_namespaced_persistent_volume_claim(
        record.scope
    ).items:
        other = backend.catalog.namespaces.data(item)["metadata"]
        if other["uid"] != pvc["metadata"]["uid"] and any(
            ref.get("uid") == meta["uid"] for ref in other.get("ownerReferences", [])
        ):
            raise HTTPException(
                409, "Additional owned disks require operator-assisted migration"
            )
    if running:
        backend.ready(cr)
        for pod in backend.volumes.workspace_pods(cr):
            if not any(
                ref.get("uid") == meta["uid"] and ref.get("controller")
                for ref in pod["metadata"].get("ownerReferences") or []
            ):
                raise HTTPException(409, "Another workload uses this workspace")
    else:
        backend.volumes.require_unmounted(cr)
    return {
        "sandbox_id": str(record.id),
        "sandbox_revision": record.revision,
        "namespace": record.scope,
        "native_uid": meta["uid"],
        "native_generation": meta["generation"],
        "workspace_claim": pvc["metadata"]["name"],
        "workspace_uid": pvc["metadata"]["uid"],
        "persistent_volume": pvc["spec"]["volumeName"],
        "storage_class": pvc["spec"].get("storageClassName"),
        "home": home,
    }


def verify_mount(cr, claim, home):
    pod = cr["spec"]["podTemplate"]["spec"]
    if cr["spec"].get("volumeClaimTemplates") or any(
        v.get("persistentVolumeClaim", {}).get("claimName") not in (None, claim)
        or "ephemeral" in v
        for v in pod.get("volumes", [])
    ):
        raise HTTPException(
            409, "Additional workspace volumes require operator-assisted migration"
        )
    claims = [
        v
        for v in pod.get("volumes", [])
        if v.get("persistentVolumeClaim", {}).get("claimName") == claim
    ]
    agent = next((c for c in pod["containers"] if c["name"] == "agent"), {})
    mounts = [m for m in agent.get("volumeMounts", []) if m.get("mountPath") == home]
    if (
        len(claims) != 1
        or len(mounts) != 1
        or mounts[0]["name"] != claims[0]["name"]
        or mounts[0].get("readOnly")
        or mounts[0].get("subPath")
        or mounts[0].get("subPathExpr")
        or claims[0]["persistentVolumeClaim"].get("readOnly")
    ):
        raise HTTPException(409, "Native workspace mount differs from the saved HOME")


def main():
    from ...sandboxes import Store

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sandbox_id", type=UUID, help="Immutable portal sandbox UUID")
    args = parser.parse_args()
    store = Store(Settings.from_env())
    try:
        print(json.dumps(inspect_source(store, args.sandbox_id), indent=2))
    except (HTTPException, StorageError) as exc:
        parser.exit(1, f"{getattr(exc, 'detail', str(exc))}\n")
    finally:
        store.close()


if __name__ == "__main__":
    main()
