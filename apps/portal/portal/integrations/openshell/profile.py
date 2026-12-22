"""Native SandboxSpec validation and portal resource choices."""

import json
import re
from copy import deepcopy
from decimal import DecimalException

from google.protobuf.json_format import ParseDict
from kubernetes.utils.quantity import parse_quantity
from openshell._proto import openshell_pb2 as pb
from pydantic import BaseModel, ConfigDict

from ...config import runtime_classes
from ...resources import Allocation, chosen, policy
from .volumes import enabled, home_path, managed


class OpenShell(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: dict


def validate_settings(settings):
    from .client import gateway_address
    from .service import namespace_name

    if settings.openshell_storage_mode not in {"gateway", "persistentVolumeClaim"}:
        raise ValueError(
            "OpenShell storageMode must be gateway or persistentVolumeClaim"
        )

    if not all(
        (
            settings.openshell_endpoint,
            settings.openshell_gateway_id,
            settings.openshell_gateway_service_account,
            settings.openshell_runner_service_account,
        )
    ):
        raise ValueError(
            "OpenShell profiles require deployment-owned gateway connection and service accounts"
        )
    supervisor_resources(settings)
    namespace_name(settings, "validation")
    gateway_address(settings.openshell_endpoint)


def resource_bounds(settings):
    if enabled(settings):
        return {}
    return {
        "workspace_gib": {
            "min": settings.openshell_storage_gib,
            "max": settings.openshell_storage_gib,
        }
    }


def validate_size(allocation, settings):
    if (
        not enabled(settings)
        and allocation.workspace_gib != settings.openshell_storage_gib
    ):
        raise ValueError("OpenShell disk size is fixed by the gateway configuration")


allocation_pointers = ("/template/resources",)


def capabilities(settings=None):
    return {
        "resize": bool(settings and enabled(settings)),
        "storage_source": "profile" if settings and enabled(settings) else "platform",
    }


def validate_spec(spec):
    try:
        value = ParseDict(spec, pb.SandboxSpec())
    except Exception as exc:
        raise ValueError(
            "openShell.spec must match the native OpenShell SandboxSpec"
        ) from exc
    if not value.template.image or not value.command:
        raise ValueError("OpenShell profiles require an image and startup command")
    if value.policy.version != 1:
        raise ValueError("The supported OpenShell policy version is 1")
    if value.template.driver_config.fields:
        raise ValueError(
            "Caller driver_config is unavailable in the initial OpenShell integration"
        )
    return value


def size(profile, settings):
    defaults = policy(settings).defaults
    resources = profile.openShell.spec.get("template", {}).get("resources", {})
    values = defaults.model_dump()
    for kind in ("request", "limit"):
        section = resources.get(kind + "s", {})
        if "cpu" in section:
            values[f"cpu_{kind}_millicores"] = int(
                parse_quantity(section["cpu"]) * 1000
            )
        if "memory" in section:
            values[f"memory_{kind}_mib"] = int(
                parse_quantity(section["memory"]) / 1024**2
            )
    values["workspace_gib"] = settings.openshell_storage_gib
    return chosen(settings, Allocation(**values))


def render(profile, allocation, settings):
    validate_size(allocation, settings)
    spec = deepcopy(profile.openShell.spec)
    template = spec.setdefault("template", {})
    runtime = template.setdefault("runtime_class_name", settings.runtime_class)
    if runtime not in runtime_classes(settings):
        raise ValueError("OpenShell requires a deployment-approved runtime class")
    template["resources"] = allocation.container_resources()
    validate_spec(spec)
    if enabled(settings):
        home_path(spec)
    return spec


def _changed(old, new):
    return {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}


def _merge_keys(old, new, saved, keys):
    result = deepcopy(saved)
    for key in keys:
        if result.get(key) not in (old.get(key), new.get(key)):
            raise ValueError("Your settings and the profile both changed. Review the differences before updating.")
        if key in new:
            result[key] = new[key]
        else:
            result.pop(key, None)
    return result


def plan_update(current, target, manifest, settings, *, running):
    """Build the reviewed spec from the saved workload, preserving workspace and owner edits."""
    from . import policy as network, profile_policy
    from .network import validate_tls

    saved = manifest["spec"]
    fields = _changed(current, target)
    template = _changed(current["template"], target["template"])
    policies = _changed(current["policy"], target["policy"])
    live = bool(policies.intersection(network.LIVE))
    if "process" in policies:
        raise ValueError("Your administrator needs to check file ownership before changing the sandbox user.")
    if (fields - {"command", "environment", "template", "policy", "log_level", "tty", "restart_policy"}
            or template - {"image", "environment"}
            or policies - {*network.LIVE, "filesystem", "landlock"}):
        raise ValueError(
            "This update changes how your sandbox is set up. You can keep working here. "
            "Ask your administrator to review the new settings before switching."
        )

    summary = []
    if "image" in template:
        summary.append("Container image update")
    if "command" in fields:
        summary.append("Startup command changed")
    if "environment" in fields or "environment" in template:
        summary.append("Environment variables changed")
    if fields.intersection({"log_level", "tty", "restart_policy"}):
        summary.append("Startup settings changed")
    if policies.intersection({"filesystem", "landlock"}):
        summary.append("File access rules changed")
    needs_restart = bool(fields - {"policy"} or policies - set(network.LIVE))
    if live:
        summary.append("Network access rules changed")
    effective = profile_policy.merge(current["policy"], target["policy"], saved["policy"]) if policies else saved["policy"]
    if live:
        validate_tls(effective, saved["policy"])
    if not needs_restart and running:
        return {"summary": summary, "panel": network.descriptor["id"], "configuration": {"policy": effective}}

    if not enabled(settings) or not managed(manifest):
        if not needs_restart:
            raise ValueError("Resume your sandbox to apply the new network rules. No further restart is needed.")
        raise ValueError(
            "This update needs a portal-managed workspace to keep your files. "
            "Ask your administrator to help move your workspace."
        )
    before, after = current["template"]["image"], target["template"]["image"]
    if saved["template"]["image"] != before:
        raise ValueError("The sandbox image changed. Refresh and review the update again.")
    for image in (before, after):
        if not re.fullmatch(r"[^@\s]+@sha256:[0-9a-f]{64}", image):
            raise ValueError("Ask your administrator to pin both sandbox images by SHA-256 digest.")

    spec = _merge_keys(current, target, saved, fields - {"environment", "template", "policy"})
    spec["template"]["image"] = after
    for old, new, dest in ((current, target, spec), (current["template"], target["template"], spec["template"])):
        previous, latest = old.get("environment", {}), new.get("environment", {})
        if previous != latest:
            dest["environment"] = _merge_keys(previous, latest, dest.get("environment", {}), _changed(previous, latest))
    spec["policy"] = effective
    home = home_path(saved)
    if home_path(spec) != home:
        raise ValueError("This update moves your workspace. Ask your administrator to move your files first.")
    profile_policy.verify_access(saved["policy"], effective, home)
    validate_spec({**spec, "template": {k: v for k, v in spec["template"].items() if k != "driver_config"}})
    plan = {"summary": summary, "spec": spec, "requires_replacement": True, "workspace_home": home}
    if before != after:
        plan["image_update"] = {"source": before, "target": after}
    return plan


def supervisor_resources(settings):
    resources = json.loads(settings.openshell_supervisor_resources)
    try:
        if set(resources) != {"requests", "limits"}:
            raise ValueError
        for kind in ("requests", "limits"):
            if set(resources[kind]) != {"cpu", "memory"}:
                raise ValueError
        for resource in ("cpu", "memory"):
            request, limit = (
                parse_quantity(resources[kind][resource])
                for kind in ("requests", "limits")
            )
            if (
                not request.is_finite()
                or not limit.is_finite()
                or not 0 < request <= limit
            ):
                raise ValueError
    except (KeyError, TypeError, ValueError, DecimalException):
        raise ValueError(
            "OpenShell supervisorResources requires positive CPU/memory requests and limits with requests <= limits"
        ) from None
    return resources
