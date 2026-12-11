"""Manage individual port attachments using the saved sandbox profile."""

from typing import Literal

from .access import Access, fresh_hostname

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ...telemetry import event, span
from .sharing import PortSharing, sharing, visible_ports
from .profile import (
    Port,
    SHARED,
    SharedRoute,
    hostname,
    options,
    policy,
    supports_sandbox as supports_sandbox,
)
from .kubernetes_ingress import KubernetesIngress

descriptor = {"id": "exposedPorts", "title": "Expose ports and apps", "icon": "network"}
requires_native = False


def supports_profile(profile):
    return False


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["add", "remove", "share", "edit"]
    ingressClass: str | None = None
    sharing: PortSharing | None = None
    port: Port
    customName: str | None = Field(default=None, min_length=1, max_length=63)
    draft: str | None = Field(default=None, max_length=2048)


def read(backend, native, record):
    store = backend.store
    platform = policy(store)
    allowed = platform.ports(options(record))
    entries = store.metadata.exposed_port_entries(record.id)
    active = {
        key: entry for key, entry in entries.items() if entry["desired"]["enabled"]
    }
    routes = {key: platform.selected(entry) for key, entry in active.items()}
    eligible = {
        key: entry
        for key, entry in active.items()
        if routes[key] and int(key) in allowed
    }
    ingresses = {
        key: entry
        for key, entry in eligible.items()
        if not isinstance(routes[key], SharedRoute)
    }
    statuses = (
        KubernetesIngress().statuses(store.settings, record, platform, ingresses)
        if ingresses
        else {}
    )
    for key in eligible.keys() - ingresses.keys():
        ready = bool(hostname(record, routes[key], key, eligible[key]))
        statuses[key] = {
            "status": "App route configured" if ready else "App route unavailable",
            "ready": ready,
        }
    unrestricted = isinstance(allowed, range)
    return {
        "any_port": unrestricted,
        "custom_names": platform.customNames.enabled,
        "default_route": platform.default_route,
        "ingress_classes": [
            {
                "name": choice.className,
                "label": choice.label or choice.className,
                "domain": choice.domain,
                "url_template": f"https://{hostname(record, choice, '{port}')}/",
            }
            for choice in platform.routes.values()
        ]
        + (
            [{"name": SHARED, "label": platform.sharedRouting.label, "shared": True, "domain": platform.sharedRouting.domain}]
            if platform.enabled and platform.sharedRouting.domain
            else []
        ),
        "available": [
            {
                "port": port,
                "revision": entries.get(str(port), {}).get("revision", "none"),
            }
            for port in (sorted(map(int, entries)) if unrestricted else allowed)
            if str(port) not in active
        ],
        "exposures": [
            {
                "port": int(key),
                "revision": active[key]["revision"],
                "custom_name": active[key]["desired"].get("customName"),
                **({"pending_url": f"https://{active[key]['pending_hostname']}/"}
                   if active[key].get("pending_hostname") else {}),
                "sharing": sharing(active[key]).model_dump(),
                "ingress_class": SHARED
                if active[key]["desired"].get("route") == "shared"
                else active[key]["desired"].get(
                    "ingressClass", platform.ingress.className
                ),
                **statuses.get(
                    key,
                    {
                        "status": "Custom hostname disabled by policy"
                        if active[key]["desired"].get("customName") and not platform.customNames.permits(active[key]["desired"]["customName"])
                        else "Ingress class no longer offered"
                        if platform.enabled and routes[key] is None
                        else "Disabled by policy",
                        "ready": False,
                    },
                ),
                "url": f"https://{hostname(record, routes[key], key, active[key])}/"
                if key in eligible and (key in ingresses or statuses[key]["ready"])
                else None,
            }
            for key in sorted(active, key=int)
        ],
        "editable": bool(allowed or active),
        "reason": None
        if allowed
        else "The platform and this profile have no enabled ports in common.",
    }


def update(backend, sandbox, update, actor):
    try:
        change = Change.model_validate(update.configuration)
    except ValidationError:
        raise HTTPException(
            422, "Choose an application port to add or remove"
        ) from None
    with span(
        "exposed_port_change",
        category="audit",
        actor=actor,
        sandbox_owner=sandbox.owner,
        sandbox_id=str(sandbox.record.id),
        port=change.port,
        port_action=change.action,
    ):
        return _apply(backend.store, sandbox, update, actor, change)


def _apply(store, sandbox, update, actor, change):
    record = sandbox.record
    if change.action == "share" and change.sharing is None:
        raise HTTPException(422, "Choose who can open this port")
    if change.action == "remove" and change.sharing is not None:
        raise HTTPException(422, "Sharing cannot be set when removing a port")
    platform = policy(store)
    offered = set(platform.routes)
    if platform.enabled and platform.sharedRouting.domain:
        offered.add(SHARED)
    if change.ingressClass is not None and (
        change.action != "add" or change.ingressClass not in offered
    ):
        raise HTTPException(
            422, "Choose an offered Ingress class when exposing a new port"
        )
    previous = next((p for p in saved_ports(record) if p["port"] == change.port), None)
    desired = {"enabled": change.action != "remove"}
    if change.action in {"share", "edit"}:
        if previous is None:
            raise HTTPException(409, "Expose this port before sharing it")
        desired.update(previous)
        if change.sharing is not None:
            desired["sharing"] = change.sharing.model_dump()
    if change.action == "add":
        if change.port not in platform.ports(options(record)):
            raise HTTPException(422, "Port is outside the profile or platform policy")
        route = change.ingressClass or platform.default_route
        if route == SHARED:
            desired["route"] = "shared"
        else:
            desired["ingressClass"] = route
        if change.sharing is not None:
            desired["sharing"] = change.sharing.model_dump()
        if previous is not None:
            raise HTTPException(
                409, "Remove this exposure before choosing a new Ingress class"
            )
        if sandbox.state != "Running" or not record.binding or record.operation:
            raise HTTPException(409, "Expose a port after the sandbox is running")
    elif change.action == "remove" and update.native_revision == "none":
        raise HTTPException(409, "Port is already removed")
    new_hostname = None
    shared = desired.get("route") == "shared"
    was_public = bool(previous and previous.get("sharing", {}).get("mode") == "link")
    public = desired.get("sharing", {}).get("mode") == "link"
    selected = (
        SHARED if shared else desired.get("ingressClass", platform.ingress.className)
    )
    choice = platform.sharedRouting if shared else platform.routes.get(selected)
    managed = shared or desired.get("hostname") or platform.customNames.enabled
    keep_name = desired.get("customName") and not was_public
    rotate = (
        managed
        and desired["enabled"]
        and (previous is None or was_public != public and not keep_name)
    )
    if change.customName is not None or change.draft or rotate:
        if (not desired["enabled"] or not choice or not choice.domain
                or change.port not in platform.ports(options(record))):
            raise HTTPException(422, "Route unavailable; remove the exposure to revoke it")
    if change.customName is not None:
        if change.draft:
            raise HTTPException(422, "Custom subdomain unavailable")
        candidate = platform.customNames.hostname(change.customName, choice.domain)
        if was_public and not public and change.customName == previous.get("customName"):
            raise HTTPException(422, "Turning off link sharing retires the current public name")
        if not previous or change.customName != previous.get("customName"):
            new_hostname = candidate
        desired["customName"] = change.customName
    elif change.draft:
        if not (
            change.action == "add"
            or public and not was_public
            or change.action == "edit" and previous.get("customName")
        ):
            raise HTTPException(
                422, "Choose a new public link or replace the current custom name"
            )
        new_hostname = Access(store.settings).draft_hostname(
            change.draft, record, actor, change.port, selected
        )
        label = new_hostname.split(".", 1)[0]
        desired.pop("customName", None)
        if platform.customNames.permits(label):
            desired["customName"] = label
    elif rotate:
        new_hostname = fresh_hostname(choice.domain)
    if was_public and not public and change.customName is None and not change.draft:
        desired.pop("customName", None)
    if new_hostname and not shared:
        desired["hostname"] = new_hostname
    store.metadata.save_exposed_port(
        record.id,
        change.port,
        update.native_revision,
        desired,
        update.revision,
        new_hostname=new_hostname,
        stage_ingress=bool(new_hostname and previous and not shared
                           and previous.get("sharing") == desired.get("sharing")),
    )
    event(
        "exposed_port_update",
        category="audit",
        outcome="accepted",
        actor=actor,
        sandbox_owner=record.owner,
        sandbox_id=str(record.id),
        action=change.action,
        hostname_replaced=bool(previous and new_hostname),
        port=change.port,
        route=desired.get("route", "ingress")
        if desired["enabled"]
        else (previous or {}).get("route", "ingress"),
        previous_ingress_class=previous.get("ingressClass") if previous else None,
        previous_sharing_mode=sharing({"desired": previous}).mode if previous else None,
        ingress_class=desired.get("ingressClass"),
        sharing_mode=sharing({"desired": desired}).mode if desired["enabled"] else None,
    )
    return store.get(str(record.id), record.owner)


def for_viewer(result, owner, viewer):
    if viewer == owner:
        return result
    visible = visible_ports(result["exposures"], owner, viewer)
    return {**result, "exposures": visible, "available": [], "can_edit": False}


def saved_ports(record):
    return (
        record.manifest.get("integrations", {}).get("exposedPorts", {}).get("ports", [])
    )


def badges(store, sandboxes, actor, *, admin=False):
    platform = policy(store)
    if not platform.enabled and not admin:
        return {}
    result = {}
    for sandbox in sandboxes:
        record = sandbox.record
        if not admin and not supports_sandbox(record):
            continue
        allowed = platform.ports(options(record))
        for port in saved_ports(record):
            entry = {"desired": port}
            access = sharing(entry)
            if admin or (
                port["port"] in allowed
                and platform.selected(entry)
                and access.allows(actor, sandbox.owner)
            ):
                result.setdefault(str(record.id), []).append(
                    {"port": port["port"], "mode": access.mode}
                )
    return result
