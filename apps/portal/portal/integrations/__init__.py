"""Explicit runtime registration; native behavior stays with each adapter."""

from fastapi import HTTPException

from . import agent_sandbox, exposed_ports, kata, kubernetes, omnigent, openshell

PROVIDERS = (agent_sandbox, openshell)
PROFILE_OPTIONS = (exposed_ports,)
SCOPE_RECONCILERS = {"kubernetes": kubernetes.policy}
UI_INTEGRATIONS = (kubernetes.policy, exposed_ports.panel)


def registered_panels():
    """Integrations may contribute panels under their own profile key."""
    items = []
    for owner in (*PROVIDERS, *PROFILE_OPTIONS):
        for panel in getattr(owner, "panels", ()):
            if panel.descriptor.get("profileKey") != owner.key:
                raise ValueError(
                    f"{owner.key} panel must declare its owning profileKey"
                )
            items.append(panel)
    items.extend(UI_INTEGRATIONS)
    ids = [panel.descriptor["id"] for panel in items]
    if {"resources", "profile-options", "network-security"}.intersection(ids):
        raise ValueError(
            "Integration panel ID conflicts with a built-in configuration section"
        )
    if len(set(ids)) != len(ids):
        raise ValueError("Integration panel IDs must be unique")
    return items


def profile_ui(profile):
    return {
        item.descriptor["id"]: item
        for item in registered_panels()
        if (
            not (key := item.descriptor.get("profileKey"))
            or getattr(profile, key, None) is not None
        )
        and item.supports_profile(profile)
    }


def sandbox_ui(record):
    definition = (record.profile_snapshot or {}).get("definition", {})
    keys = {record.provider, *definition.get("integrations", {})}
    return {
        item.descriptor["id"]: item
        for item in registered_panels()
        if (not (key := item.descriptor.get("profileKey")) or key in keys)
        and item.supports_sandbox(record)
    }


def creation_ui(profile):
    return [
        {**item.descriptor, "creation": item.creation_defaults(profile)}
        for item in profile_ui(profile).values()
        if callable(getattr(item, "prepare_creation", None))
    ]


def prepare_creation(profile, manifest, configuration):
    configured = profile_ui(profile)
    for key, values in configuration.items():
        integration = configured.get(key)
        if integration is None or not callable(
            getattr(integration, "prepare_creation", None)
        ):
            raise HTTPException(
                422, "Integration is not available in the selected profile"
            )
        manifest = integration.prepare_creation(manifest, values)
    return manifest


def registered():
    return PROVIDERS


def profile_models():
    models = {}
    for item in (*PROVIDERS, *PROFILE_OPTIONS):
        if item.key in models:
            raise ValueError(f"Duplicate profile integration key: {item.key}")
        models[item.key] = item.profile_model
    return models


def operation_status(record):
    if record.operation is None:
        return None
    provider = next((p for p in PROVIDERS if p.key == record.provider), None)
    report = getattr(provider, "operation_status", None)
    return report(record) if report else None


def scope_reconcilers(record):
    return (
        (key, controller)
        for key, controller in SCOPE_RECONCILERS.items()
        if controller.supports_scope(record)
    )


def profile_backend(profile):
    if profile is None:
        return None
    for provider in PROVIDERS:
        if getattr(profile, provider.key, None) is not None:
            return provider
    raise ValueError("Profile has no registered sandbox provider")


def namespace_backend(key):
    provider = next((p for p in PROVIDERS if p.key == key), None)
    if provider is None:
        raise HTTPException(409, "Sandbox backend is unavailable; execution is blocked")
    return provider


class Integrations:
    def __init__(self, store, custom=None, core=None, namespaces=None):
        from .kubernetes.inventory import Inventory

        self.catalog = Inventory(store, custom, core, namespaces)
        self.items = {
            p.key: p.Integration(store, catalog=self.catalog) for p in PROVIDERS
        }
        self.status_sources = (kata.Status(self.catalog), omnigent.Status())

    def status(self, sandbox, row):
        badges = {badge["id"]: badge for badge in row.get("integrations", [])}
        for source in getattr(self, "status_sources", ()):
            badge = source.status(sandbox)
            if badge is not None and badge.id not in badges:
                badges[badge.id] = badge.model_dump(exclude_none=True)
        row["integrations"] = list(badges.values())
        return row

    def for_profile(self, profile):
        return self.items[profile_backend(profile).key]

    def for_sandbox(self, sandbox):
        backend = self.items.get(sandbox.provider)
        if backend is None:
            raise HTTPException(
                409, "Sandbox backend is unavailable; execution is blocked"
            )
        return backend

    def execution(self, sandbox, *, admin=False):
        return self.for_sandbox(sandbox).execution(sandbox.reference, admin=admin)

    def retained_usage(self, owner, uids):
        usage = {}
        for backend in self.items.values():
            for key, value in backend.retained_usage(owner, uids).items():
                usage[key] = usage.get(key, 0) + value
        return usage

    def cleanup_namespaces(self):
        for backend in self.items.values():
            backend.cleanup()

    def close(self):
        for backend in self.items.values():
            backend.close()
