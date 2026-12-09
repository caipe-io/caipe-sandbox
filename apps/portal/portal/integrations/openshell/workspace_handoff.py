"""Transfer one verified workspace claim between generations of the same native Sandbox."""

from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException
from kubernetes.client import ApiException

HANDOFF = "sandbox.caipe.io/resize-handoff"


def require_available(pvc):
    if HANDOFF in (pvc["metadata"].get("annotations") or {}):
        raise HTTPException(409, "Workspace disk is reserved for an unfinished resize")


@dataclass(frozen=True)
class WorkspaceHandoff:
    """Identities captured under the resize operation lease before deleting the source."""

    namespace: str
    claim: str
    claim_uid: str
    sandbox_name: str
    source_uid: str
    operation_id: UUID

    @property
    def marker(self):
        return f"{self.operation_id}/{self.source_uid}"

    def transfer(self, core, custom, *, replacement_uid=None):
        """Retain a stopped source's claim, or bind it to a confirmed replacement."""
        live = core.read_namespaced_persistent_volume_claim(
            self.claim, self.namespace, _request_timeout=15
        )
        meta = live.metadata
        if (
            meta.uid != self.claim_uid
            or meta.deletion_timestamp
            or live.status.phase != "Bound"
        ):
            raise HTTPException(409, "Resize workspace identity or binding changed")
        annotations = dict(meta.annotations or {})
        marker = annotations.get(HANDOFF)
        refs = meta.owner_references or []
        owner = {
            "apiVersion": "agents.x-k8s.io/v1beta1",
            "kind": "Sandbox",
            "name": self.sandbox_name,
            "uid": replacement_uid or self.source_uid,
        }
        owned = len(refs) == 1 and (
            refs[0].api_version,
            refs[0].kind,
            refs[0].name,
            refs[0].uid,
        ) == (owner["apiVersion"], owner["kind"], self.sandbox_name, owner["uid"])
        if replacement_uid is None:
            if refs == [] and marker == self.marker:
                return
            if not owned or marker is not None:
                raise HTTPException(
                    409, "Workspace no longer belongs to the resize source"
                )
            self._verify_native(custom, self.source_uid, stopped=True)
            pods = core.list_namespaced_pod(self.namespace, _request_timeout=15)
            if any(
                v.persistent_volume_claim
                and v.persistent_volume_claim.claim_name == self.claim
                for pod in pods.items
                for v in pod.spec.volumes or []
            ):
                raise HTTPException(409, "Workspace disk is still mounted")
            annotations[HANDOFF] = self.marker
            owners = []
        else:
            if replacement_uid == self.source_uid or not replacement_uid:
                raise HTTPException(409, "Expected a new native sandbox UID")
            self._verify_native(custom, replacement_uid, stopped=False)
            if owned and marker is None:
                return
            if refs or marker != self.marker:
                raise HTTPException(409, "Workspace is not retained by this resize")
            del annotations[HANDOFF]
            owners = [owner]
        try:
            core.patch_namespaced_persistent_volume_claim(
                self.claim,
                self.namespace,
                [
                    {"op": "test", "path": "/metadata/uid", "value": self.claim_uid},
                    {
                        "op": "test",
                        "path": "/metadata/resourceVersion",
                        "value": meta.resource_version,
                    },
                    {
                        "op": "add",
                        "path": "/metadata/annotations",
                        "value": annotations,
                    },
                    {"op": "add", "path": "/metadata/ownerReferences", "value": owners},
                ],
                _request_timeout=15,
            )
        except ApiException as exc:
            if exc.status in (409, 422):
                raise HTTPException(
                    409, "Workspace changed during resize; refresh before retrying"
                ) from exc
            raise

    def _verify_native(self, custom, expected_uid, *, stopped):
        native = custom.get_namespaced_custom_object(
            "agents.x-k8s.io",
            "v1beta1",
            self.namespace,
            "sandboxes",
            self.sandbox_name,
            _request_timeout=15,
        )
        meta, spec = native["metadata"], native["spec"]
        claims = [
            volume["persistentVolumeClaim"]
            for volume in spec["podTemplate"]["spec"].get("volumes", [])
            if "persistentVolumeClaim" in volume
        ]
        if (
            meta["uid"] != expected_uid
            or meta.get("deletionTimestamp")
            or (stopped and spec.get("operatingMode") != "Suspended")
            or not any(
                c.get("claimName") == self.claim and not c.get("readOnly")
                for c in claims
            )
        ):
            raise HTTPException(
                409, "Native sandbox identity, mode or workspace changed"
            )
