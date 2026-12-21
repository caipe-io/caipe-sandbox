"""Read-only evidence for a stop/start against the same native sandbox."""

from fastapi import HTTPException
from kubernetes.client import ApiException

from .metadata import native_errors


@native_errors
def claims(core, cr):
    meta, spec = cr["metadata"], cr["spec"]
    names = {
        template["metadata"]["name"] + "-" + meta["name"]
        for template in spec.get("volumeClaimTemplates", [])
    }
    names.update(
        volume["persistentVolumeClaim"]["claimName"]
        for volume in spec["podTemplate"]["spec"].get("volumes", [])
        if "persistentVolumeClaim" in volume
    )
    if not names:
        raise HTTPException(409, "No persistent workspace could be verified")
    result = []
    for name in sorted(names):
        items = core.list_namespaced_persistent_volume_claim(
            meta["namespace"], field_selector="metadata.name=" + name, _request_timeout=15
        ).items
        if len(items) != 1 or items[0].metadata.name != name:
            raise HTTPException(409, "Cannot verify the original workspace claim")
        pvc = items[0]
        if (pvc.metadata.deletion_timestamp or not pvc.metadata.uid or
                pvc.status.phase != "Bound" or not pvc.spec.volume_name):
            raise HTTPException(409, "Workspace disk is not bound")
        result.append((name, pvc.metadata.uid, pvc.spec.volume_name))
    return result


@native_errors
def running(core, cr):
    meta = cr["metadata"]
    try:
        pod = core.read_namespaced_pod(
            cr.get("status", {}).get("podName") or meta["name"], meta["namespace"]
        )
    except ApiException as exc:
        if exc.status == 404:
            return False
        raise
    return (pod.status.phase == "Running"
            and any(c.type == "Ready" and c.status == "True" for c in pod.status.conditions or [])
            and not getattr(pod.metadata, "deletion_timestamp", None)
            and any(ref.uid == meta["uid"] for ref in pod.metadata.owner_references or []))
