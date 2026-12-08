"""Native Agent Sandbox resource sizing and workload rendering."""

from copy import deepcopy

from kubernetes.utils.quantity import parse_quantity
from pydantic import BaseModel, ConfigDict

from ...config import runner_pull_secrets, runtime_classes, sandbox_security_context
from ...resources import allocation, policy

PREFIX = "sandbox.caipe.io/"


class AgentSandbox(BaseModel):
    model_config = ConfigDict(extra="forbid")
    spec: dict


allocation_pointers = (
    "/podTemplate/spec/containers/0/resources",
    "/volumeClaimTemplates/0/spec/resources/requests/storage",
)


def capabilities(settings=None):
    return {"resize": True}


def size(profile, settings):
    spec = deepcopy(profile.agentSandbox.spec)
    host = next(
        (
            c
            for c in spec.get("podTemplate", {}).get("spec", {}).get("containers", [])
            if c.get("name") == "host"
        ),
        {},
    )
    resources = policy(settings).defaults.container_resources()
    for kind in ("requests", "limits"):
        resources[kind].update(host.get("resources", {}).get(kind, {}))
    claims = spec.get("volumeClaimTemplates") or [
        {
            "metadata": {"name": "home"},
            "spec": {
                "resources": {
                    "requests": {
                        "storage": f"{policy(settings).defaults.workspace_gib}Gi"
                    }
                }
            },
        }
    ]
    if len(claims) != 1 or claims[0].get("metadata", {}).get("name") != "home":
        raise ValueError(
            "The portal currently requires one persistent claim named home"
        )
    claims[0].setdefault("spec", {}).setdefault("resources", {}).setdefault(
        "requests", {}
    ).setdefault("storage", f"{policy(settings).defaults.workspace_gib}Gi")
    size = allocation(
        {
            "spec": {
                "podTemplate": {
                    "spec": {"containers": [{"name": "host", "resources": resources}]}
                },
                "volumeClaimTemplates": claims,
            }
        }
    )
    normalized = size.container_resources()
    for kind in ("requests", "limits"):
        for resource in ("cpu", "memory"):
            if parse_quantity(resources[kind][resource]) != parse_quantity(
                normalized[kind][resource]
            ):
                raise ValueError("Portal sizes require whole millicores and whole MiB")
    storage = claims[0]["spec"]["resources"]["requests"]["storage"]
    if parse_quantity(storage) != size.workspace_gib * 1024**3:
        raise ValueError("Portal disk sizes require whole GiB")
    return size


def render(profile, size, settings):
    spec = deepcopy(profile.agentSandbox.spec)
    pod = spec.setdefault("podTemplate", {}).setdefault("spec", {})
    containers = pod.get("containers", [])
    if (
        len(containers) != 1
        or containers[0].get("name") != "host"
        or not containers[0].get("image")
    ):
        raise ValueError(
            "The portal currently requires one workload container named host with an image"
        )
    for metadata in [
        spec["podTemplate"].get("metadata", {}),
        *(c.get("metadata", {}) for c in spec.get("volumeClaimTemplates", [])),
    ]:
        if set(metadata) & {
            "namespace",
            "uid",
            "ownerReferences",
            "resourceVersion",
            "finalizers",
            "generateName",
        }:
            raise ValueError(
                "Native workload identity/ownership metadata is platform-controlled"
            )
        for entries in (
            metadata.get("labels", {}),
            metadata.get("annotations", {}),
        ):
            if any(
                key.startswith(PREFIX) or key == "app.kubernetes.io/name"
                for key in entries
            ):
                raise ValueError(
                    "Portal workload metadata keys are platform-controlled"
                )
    if profile.admin and profile.admin.resources:
        supplied = containers[0].get("resources", {})
        if any(
            resource in supplied.get(kind, {})
            for kind in ("requests", "limits")
            for resource in ("cpu", "memory")
        ):
            raise ValueError(
                "Define editable CPU/memory defaults only in admin.resources.default"
            )
        for entry in spec.get("volumeClaimTemplates", []):
            if "storage" in entry.get("spec", {}).get("resources", {}).get(
                "requests", {}
            ):
                raise ValueError(
                    "Define editable storage defaults only in admin.resources.default"
                )
    pod.setdefault("runtimeClassName", settings.runtime_class)
    runtime = pod["runtimeClassName"]
    if ("" if runtime is None else runtime) not in runtime_classes(settings):
        raise ValueError("Profile runtimeClassName must be an approved runtime class")
    # Retain an explicit default in saved intent; Kubernetes omits the null field.
    if runtime == "":
        pod["runtimeClassName"] = None
    protected = {
        "serviceAccountName": settings.runner_service_account,
        "automountServiceAccountToken": False,
        "hostNetwork": False,
        "hostPID": False,
        "hostIPC": False,
        "securityContext": sandbox_security_context(settings),
    }
    for key, value in protected.items():
        if key in pod and pod[key] != value:
            raise ValueError(
                f"Profile conflicts with platform-controlled pod field {key}"
            )
        pod[key] = value
    if "imagePullSecrets" in pod:
        raise ValueError("imagePullSecrets are supplied by the platform")
    if (
        spec.get("operatingMode", "Running") != "Running"
        or spec.get("shutdownPolicy", "Retain") != "Retain"
    ):
        raise ValueError(
            "Initial operatingMode and shutdownPolicy are platform-controlled"
        )
    spec.update(operatingMode="Running", shutdownPolicy="Retain")
    claims = spec.setdefault(
        "volumeClaimTemplates",
        [
            {
                "metadata": {"name": "home"},
                "spec": {"accessModes": ["ReadWriteOnce"]},
            }
        ],
    )
    if len(claims) != 1 or claims[0].get("metadata", {}).get("name") != "home":
        raise ValueError(
            "The portal currently requires one persistent claim named home"
        )
    claim = claims[0].setdefault("spec", {})
    if (
        "storageClassName" in claim
        and claim["storageClassName"] != settings.storage_class
    ):
        raise ValueError("storageClassName is platform-controlled")
    if settings.storage_class:
        claim["storageClassName"] = settings.storage_class
    else:
        claim.pop("storageClassName", None)
    claim.setdefault("resources", {}).setdefault("requests", {})["storage"] = (
        f"{size.workspace_gib}Gi"
    )
    for container in [*containers, *pod.get("initContainers", [])]:
        if container.get("restartPolicy"):
            raise ValueError(
                "Sidecar init containers are not supported by portal resource accounting"
            )
        security = container.setdefault("securityContext", {})
        for key in ("runAsUser", "runAsGroup"):
            if key in security and security[key] != protected["securityContext"][key]:
                raise ValueError(
                    f"Profile conflicts with platform-controlled container field {key}"
                )
        for key, value in {
            "allowPrivilegeEscalation": False,
            "privileged": False,
            "capabilities": {"drop": ["ALL"]},
        }.items():
            if key in security and security[key] != value:
                raise ValueError(
                    f"Profile conflicts with platform-controlled container field {key}"
                )
            security[key] = value
        supplied = container.get("resources", {})
        budget = size.container_resources()
        for kind in ("requests", "limits"):
            for resource, value in supplied.get(kind, {}).items():
                if resource not in budget[kind]:
                    raise ValueError(
                        "The portal resource editor does not support extended resources"
                    )
                if resource == "ephemeral-storage" and parse_quantity(
                    value
                ) != parse_quantity(budget[kind][resource]):
                    raise ValueError(
                        "Ephemeral storage budgets are platform-controlled"
                    )
        if container is containers[0] or not supplied:
            container["resources"] = budget
        else:
            effective = deepcopy(budget)
            for kind in ("requests", "limits"):
                effective[kind].update(supplied.get(kind, {}))
                for resource in ("cpu", "memory"):
                    value = parse_quantity(effective[kind][resource])
                    if value <= 0 or value > parse_quantity(budget[kind][resource]):
                        raise ValueError(
                            "Init container resources must fit the selected sandbox allocation"
                        )
            for resource in ("cpu", "memory"):
                if parse_quantity(effective["requests"][resource]) > parse_quantity(
                    effective["limits"][resource]
                ):
                    raise ValueError("Init container requests must fit its limits")
            container["resources"] = effective
    for volume in pod.get("volumes", []):
        if "hostPath" in volume or any(
            "serviceAccountToken" in source
            for source in volume.get("projected", {}).get("sources", [])
        ):
            raise ValueError(
                "Host paths and service-account token projections are not supported"
            )
    return spec


def prepare_spec(spec, settings, labels):
    pod = spec["podTemplate"]
    pod.setdefault("metadata", {}).setdefault("labels", {}).update(labels)
    pod["spec"]["imagePullSecrets"] = runner_pull_secrets(settings)
