"""Native OpenShell gateway integration."""

from ...names import sandbox_name as sandbox_name
from ...storage import OPENSHELL_PROFILE_UPDATES, OPENSHELL_REPLACEMENTS, SandboxRecord
from ..status import OperationStatus
from . import policy as policy
from . import profile
from .namespaces import bootstrap
from .service import Integration, namespace_name

__all__ = ["profile", "bootstrap", "Integration", "namespace_name", "sandbox_name"]

panels = (policy,)
key = Integration.key
title = "OpenShell"
badge_id = policy.descriptor["id"]
profile_model = profile.OpenShell
reserved_prefixes = ("openshell.ai/",)


def is_workspace_replacement(record: SandboxRecord) -> bool:
    return bool(
        record.provider == key
        and record.operation
        and record.operation.kind == "configure"
        and record.operation.parameters.get("method") in OPENSHELL_REPLACEMENTS
    )


def operation_status(record: SandboxRecord) -> OperationStatus | None:
    if is_workspace_replacement(record):
        params = record.operation.parameters
        if params["method"] in OPENSHELL_PROFILE_UPDATES:
            if record.operation.state == "needs_attention":
                return OperationStatus("Update interrupted", "Review the update")
            if params.get("retry_at"):
                return OperationStatus("Updating", "Connection interrupted. Retrying automatically.")
            messages = {
                "stop": "Stopping services and suspending the sandbox",
                "replace": "Applying the new sandbox settings" if params.get("deadline") else "Sandbox update requested",
                "verify": "Verifying the replacement and workspace",
                "restore": "Starting the sandbox and checking the update",
            }
            return OperationStatus("Updating", messages.get(params["phase"], "Checking update"))
        return OperationStatus("Resizing", "Resize requested")
    return None


def supports_namespace(settings):
    return len(settings.namespace_prefix) <= 6


def namespace_labels(settings):
    return {settings.openshell_namespace_label: "true"}


def managed(resource):
    meta = resource.get("metadata", {})
    return (
        meta.get("labels", {}).get("openshell.ai/managed-by") == "openshell"
        or meta.get("annotations", {}).get("sandbox.caipe.io/backend") == "openShell"
    )


def supports_creation_field(parts):
    """The native gateway accepts workload environment overrides at creation."""
    return len(parts) == 3 and parts[:2] == ("spec", "environment")
