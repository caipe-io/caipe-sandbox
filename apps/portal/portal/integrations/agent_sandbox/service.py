"""Native lifecycle and resource accounting for Kubernetes Agent Sandbox."""

import json
import logging
import time
from copy import deepcopy

from fastapi import HTTPException
from kubernetes.client import ApiException
from kubernetes.utils.quantity import parse_quantity

from ...profile_layout import profile_spec
from .execution import target
from ..kubernetes import restart
from ..kubernetes.inventory import Inventory, describe
from ..kubernetes.metadata import (
    binding,
    contains,
    manifest,
    native_errors,
    verify_binding,
)
from ..kubernetes.status import enrich, suspended

GROUP, VERSION, PLURAL = "agents.x-k8s.io", "v1beta1", "sandboxes"
PREFIX = "sandbox.caipe.io/"


class Integration:
    key = "agentSandbox"
    namespace_network_selector = {}

    def __init__(self, store, *, catalog=None):
        self.store = store
        self.catalog = catalog or Inventory(store)
        self.provider_instance = store.settings.namespace_access_role

    binding = staticmethod(binding)
    manifest = staticmethod(manifest)

    @staticmethod
    def allocation(reference, *, snapshot=None):
        from ...resources import allocation

        return allocation(reference)

    @native_errors
    def observe(self, saved):
        ref = saved.reference
        cr = self.catalog.custom.get_namespaced_custom_object(
            GROUP, VERSION, ref["namespace"], PLURAL, ref["name"], _request_timeout=15
        )
        verify_binding(cr, saved)
        if self.catalog.backend_for(cr) is not self:
            raise HTTPException(409, "Sandbox provider identity changed")
        return self.describe(cr)

    @native_errors
    def find_created(self, manifest, request_id):
        meta = manifest["metadata"]
        try:
            cr = self.catalog.custom.get_namespaced_custom_object(
                GROUP,
                VERSION,
                meta["namespace"],
                PLURAL,
                meta["name"],
                _request_timeout=15,
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        annotations = cr["metadata"].get("annotations", {})
        if (
            cr["metadata"].get("labels", {}).get("app.kubernetes.io/name")
            != "agent-sandbox-portal"
            or self.catalog.namespaces.get(
                meta["annotations"].get(
                    PREFIX + "namespace-owner", meta["annotations"][PREFIX + "owner"]
                ),
                meta["namespace"],
            )
            != meta["namespace"]
            or annotations.get(PREFIX + "request-id") != str(request_id)
            or annotations.get(PREFIX + "owner")
            != meta["annotations"][PREFIX + "owner"]
            or self.catalog.backend_for(cr) is not self
        ):
            raise HTTPException(
                409, "Creation request conflicts with an existing allocation"
            )
        return cr

    @native_errors
    def create(self, body, request_id):
        with self.store.scope_operation(self, body["metadata"]["namespace"]) as owner:
            owner.check()
            self.ensure(body)
            # Newly created namespace RoleBindings can lag across API servers.
            for attempt in range(6):
                owner.check()
                try:
                    return self._create(body, request_id)
                except ApiException as exc:
                    if exc.status != 403:
                        raise
                    if attempt == 5:
                        raise HTTPException(
                            503,
                            "Kubernetes did not permit micro VM creation after waiting for namespace permissions. Use Retry to check and continue safely. If this persists, ask a platform administrator to check namespace RBAC and admission policies.",
                        ) from None
                    logging.getLogger(__name__).info(
                        "sandbox_rbac_pending namespace=%s request_id=%s attempt=%s",
                        body["metadata"]["namespace"],
                        request_id,
                        attempt + 1,
                    )
                    time.sleep(min(2, 0.2 * 2**attempt))

    @native_errors
    def verify_creation_absent(self, manifest, *, rejected):
        if not rejected:
            raise HTTPException(
                409,
                "The original creation outcome is still unknown; an administrator must verify runtime cleanup before cancellation",
            )
        meta = manifest["metadata"]
        claims = [
            claim["metadata"]["name"] + "-" + meta["name"]
            for claim in manifest["spec"].get("volumeClaimTemplates", [])
        ]
        self.catalog.verify_creation_absent(meta["namespace"], meta["name"], claims)

    def _create(self, body, request_id):
        meta = body["metadata"]
        # Native CRD/schema/admission validation remains authoritative.
        self.catalog.custom.create_namespaced_custom_object(
            GROUP,
            VERSION,
            meta["namespace"],
            PLURAL,
            body,
            dry_run="All",
            field_validation="Strict",
        )
        try:
            return self.catalog.custom.create_namespaced_custom_object(
                GROUP,
                VERSION,
                meta["namespace"],
                PLURAL,
                body,
                field_validation="Strict",
            )
        except ApiException as exc:
            if exc.status != 409:
                raise
            existing = self.catalog.custom.get_namespaced_custom_object(
                GROUP,
                VERSION,
                meta["namespace"],
                PLURAL,
                meta["name"],
                _request_timeout=15,
            )
            annotations = existing["metadata"].get("annotations", {})
            if (
                existing["metadata"].get("labels", {}).get("app.kubernetes.io/name")
                != meta["labels"]["app.kubernetes.io/name"]
                or annotations.get(PREFIX + "owner")
                != meta["annotations"][PREFIX + "owner"]
                or annotations.get(PREFIX + "request-id") != str(request_id)
                or self.catalog.backend_for(existing) is not self
            ):
                raise HTTPException(
                    409,
                    "Creation request was already used for different sandbox settings",
                ) from None
            return existing

    def plan_configure(self, cr, size, *, manifest=None):
        from ...resources import allocation

        current = allocation(cr)
        if size.workspace_gib != current.workspace_gib:
            raise HTTPException(
                409,
                "Disk size is set at creation; this controller's volume-claim template is immutable",
            )
        if size == current:
            return self._resize(manifest or cr, size)
        self.require_stopped(cr)
        return self._resize(manifest or cr, size)

    @native_errors
    def require_stopped(self, cr):
        if not suspended(cr):
            raise HTTPException(
                409, "Suspend the sandbox completely before changing CPU or memory"
            )
        meta = cr["metadata"]
        try:
            self.catalog.core.read_namespaced_pod(meta["name"], meta["namespace"])
        except ApiException as exc:
            if exc.status != 404:
                raise
        else:
            raise HTTPException(
                409, "Wait for the sandbox Pod to terminate before changing resources"
            )

    def _resize(self, cr, size):
        containers = deepcopy(cr["spec"]["podTemplate"]["spec"]["containers"])
        host = next(c for c in containers if c["name"] == "host")
        for kind, values in size.container_resources().items():
            for resource in ("cpu", "memory"):
                host["resources"][kind][resource] = values[resource]
        candidate = deepcopy(cr)
        candidate["spec"]["podTemplate"]["spec"]["containers"] = containers
        return candidate

    @native_errors
    def configure(self, cr, size):
        candidate = self.plan_configure(cr, size)
        meta = cr["metadata"]
        containers = candidate["spec"]["podTemplate"]["spec"]["containers"]
        return self.catalog.custom.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            meta["namespace"],
            PLURAL,
            meta["name"],
            {
                "metadata": {
                    "uid": meta["uid"],
                    "resourceVersion": meta["resourceVersion"],
                },
                "spec": {"podTemplate": {"spec": {"containers": containers}}},
            },
        )

    def drift(self, saved, reference):
        return not contains(reference["spec"], saved["spec"]) or any(
            not contains(
                reference["metadata"].get(key, {}), saved["metadata"].get(key, {})
            )
            for key in ("labels", "annotations")
        )

    @native_errors
    def reconcile(self, saved, reference, *, check):
        if reference["metadata"].get("deletionTimestamp"):
            raise HTTPException(
                409, "Sandbox is being deleted; configuration cannot be synced"
            )
        if not self.drift(saved, reference):
            return False
        meta = reference["metadata"]
        check()
        if saved["spec"].get("operatingMode", "Running") == "Running":
            self.ensure(saved)
            check()
        self.catalog.custom.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            meta["namespace"],
            PLURAL,
            meta["name"],
            {
                "metadata": {
                    "uid": meta["uid"],
                    "resourceVersion": meta["resourceVersion"],
                    **{
                        key: deepcopy(saved["metadata"].get(key, {}))
                        for key in ("labels", "annotations")
                    },
                },
                "spec": deepcopy(saved["spec"]),
            },
            _request_timeout=15,
        )
        return True

    def validate_created(self, native, saved, *, snapshot=None):
        if self.allocation(native) != self.allocation(saved):
            raise HTTPException(
                409,
                "Native allocation differs from the reserved resources; administrator investigation is required",
            )

    def restart_workspace(self, cr):
        return restart.claims(self.catalog.core, cr)

    def restart_ready(self, cr):
        return restart.running(self.catalog.core, cr)

    def plan_mode(self, saved, mode):
        candidate = deepcopy(saved)
        candidate["spec"].update(operatingMode=mode, shutdownTime=None)
        return candidate

    @native_errors
    def mode(self, cr, mode, *, request_id=None):
        meta = cr["metadata"]
        if mode == "Running":
            self.catalog.namespaces.ensure(
                meta["annotations"].get(
                    PREFIX + "namespace-owner", meta["annotations"][PREFIX + "owner"]
                ),
                meta["name"],
                namespace=meta["namespace"],
                strategy=meta["annotations"].get(PREFIX + "namespace-strategy"),
                expected_uid=meta["annotations"].get(PREFIX + "namespace-uid"),
            )
        # Resume the retained native spec without today's profile defaults.
        return self.catalog.custom.patch_namespaced_custom_object(
            GROUP,
            VERSION,
            meta["namespace"],
            PLURAL,
            meta["name"],
            {
                "metadata": {
                    "uid": meta["uid"],
                    "resourceVersion": meta["resourceVersion"],
                },
                "spec": {"operatingMode": mode, "shutdownTime": None},
            },
        )

    @native_errors
    def delete(self, cr, *, request_id=None):
        meta = cr["metadata"]
        result = {"status": "deleting"}
        owner = meta.get("annotations", {}).get(
            PREFIX + "namespace-owner",
            meta.get("annotations", {}).get(PREFIX + "owner"),
        )
        if (
            owner
            and meta.get("labels", {}).get("app.kubernetes.io/name")
            == "agent-sandbox-portal"
            and json.loads(self.store.settings.namespace_policy).get("deleteWhenEmpty")
        ):
            try:
                if (
                    self.catalog.namespaces.get(owner, meta["namespace"])
                    == meta["namespace"]
                ):
                    result["namespace_cleanup"] = "pending"
            except HTTPException:
                pass
        self.catalog.custom.delete_namespaced_custom_object(
            GROUP,
            VERSION,
            meta["namespace"],
            PLURAL,
            meta["name"],
            body={
                "propagationPolicy": "Foreground",
                "preconditions": {
                    "uid": meta["uid"],
                    "resourceVersion": meta["resourceVersion"],
                },
            },
        )
        return result

    def usage(self, cr):
        usage = {
            "pods": 1,
            "count/sandboxes.agents.x-k8s.io": 1,
            "requests.storage": 0,
            "persistentvolumeclaims": 0,
        }
        pod = cr["spec"]["podTemplate"]["spec"]
        for kind in ("requests", "limits"):
            for resource in ("cpu", "memory"):
                main = sum(
                    parse_quantity(
                        c.get("resources", {}).get(kind, {}).get(resource, "0")
                    )
                    for c in pod["containers"]
                )
                init = max(
                    (
                        parse_quantity(
                            c.get("resources", {}).get(kind, {}).get(resource, "0")
                        )
                        for c in pod.get("initContainers", [])
                    ),
                    default=0,
                )
                usage[kind + "." + resource] = max(main, init)
        for claim in cr["spec"].get("volumeClaimTemplates", []):
            usage["requests.storage"] += parse_quantity(
                claim["spec"]["resources"]["requests"]["storage"]
            )
            usage["persistentvolumeclaims"] += 1
        return usage

    @native_errors
    def status(self, cr, row):
        if cr is None:
            return row
        return enrich(self.catalog.core, cr, row)

    @native_errors
    def configuration(self, cr, result):
        snapshot = result.get("creation")
        result["profile_spec"] = profile_spec(snapshot, "agentSandbox")
        if cr is None:
            return {**result, "observation_error": "Native allocation is unavailable"}
        result["native_configuration"] = {
            "apiVersion": cr["apiVersion"],
            "kind": cr["kind"],
            "metadata": {
                key: cr["metadata"].get(key, {}) for key in ("labels", "annotations")
            },
            "spec": cr["spec"],
        }
        return {
            **result,
            "namespace_configuration": self.catalog.namespaces.data(
                self.catalog.core.read_namespace(cr["metadata"]["namespace"])
            ),
            "desired": result["desired"],
            "observed": cr.get("status", {}),
        }

    def preview_target(self, sandbox):
        from .preview import target

        return target(self, sandbox)

    def execution(self, cr, *, admin=False):
        return target(cr, self.catalog.core, admin=admin)

    def cleanup_namespace(self, namespace):
        pass

    def close(self):
        pass

    def describe(self, cr):
        return describe(cr, self.key, generic=True)

    def prepare(
        self,
        owner,
        title,
        request_id,
        size,
        profile,
        *,
        namespace_strategy=None,
        namespace=None,
        namespace_owner=None,
        namespace_uid=None,
    ):
        return self.catalog.prepare(
            owner,
            title,
            request_id,
            size,
            profile,
            self,
            namespace_strategy=namespace_strategy,
            namespace=namespace,
            namespace_owner=namespace_owner,
            namespace_uid=namespace_uid,
        )

    @native_errors
    def namespace_info(self, owner, name):
        return self.catalog.namespace_info(owner, name, self)

    @native_errors
    def ensure(self, reference):
        return self.catalog.ensure(reference)

    @native_errors
    def retained_usage(self, owner, uids):
        return self.catalog.retained_usage(owner, uids)

    def cleanup(self):
        self.catalog.cleanup_namespaces()
