"""Deployment-owned presets and retained, nonsecret allocation configuration."""

import hashlib
import json
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator

from . import integrations, profile_fields
from .commands import Command, Identifier, Probe
from .integrations import profile_backend, profile_models
from .profile_layout import LEGACY_PROVIDERS, normalize_definition, provider_keys
from .resource_controls import ProfileAdmin
from .resources import chosen, policy

PREFIX = "sandbox.caipe.io/"
ICONS = Literal[
    "terminal",
    "code",
    "git",
    "package",
    "folder",
    "file",
    "logs",
    "key",
    "play",
    "refresh",
    "download",
    "upload",
    "settings",
    "info",
    "external",
    "server",
    "database",
    "network",
    "globe",
    "shield",
    "disk",
    "cpu",
    "memory",
    "box",
    "claude",
    "codex",
    "caipe",
    "omnigent",
]
MAX_SNAPSHOT_BYTES = 128 * 1024


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def definition_revision(value):
    return "sha256:" + hashlib.sha256(encoded(value).encode()).hexdigest()


class Helper(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    title: str = Field(min_length=1, max_length=60)
    icon: ICONS = "terminal"
    script: str = Field(min_length=1, max_length=8192)
    status: Probe | None = None

    @model_validator(mode="after")
    def valid_text(self):
        if (
            not self.title.strip()
            or not self.title.isprintable()
            or "\x00" in self.script
        ):
            raise ValueError("Helper title/script contains invalid characters")
        return self

    def public(self):
        return {
            "id": self.id,
            "title": self.title,
            "icon": self.icon,
            "status_available": self.status is not None,
        }


class Terminal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: Command = Field(default_factory=lambda: ["/bin/sh", "-i"])

    @model_validator(mode="after")
    def executable(self):
        if not self.command[0]:
            raise ValueError("Terminal command executable must not be empty")
        return self


class CommonProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    title: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=1000)
    envoyEgress: dict | None = None
    terminal: Terminal = Field(default_factory=Terminal)
    helpers: list[Helper] = Field(default_factory=list, max_length=16)
    admin: ProfileAdmin | None = None

    @model_validator(mode="before")
    @classmethod
    def accept_integrations(cls, value):
        return normalize_definition(value)

    @model_validator(mode="after")
    def supported(self):
        if not self.title.strip() or not self.title.isprintable():
            raise ValueError("Profile title must be printable")
        providers = provider_keys()
        if sum(getattr(self, key, None) is not None for key in providers) != 1:
            raise ValueError("Choose exactly one of " + " or ".join(providers))
        for option in integrations.PROFILE_OPTIONS:
            validate = getattr(option, "validate_provider", None)
            if validate and getattr(self, option.key, None) is not None:
                validate(profile_backend(self))
        if self.envoyEgress is not None:
            raise ValueError(
                "envoyEgress is deployment-owned and is not integrated yet"
            )
        if len({h.id for h in self.helpers}) != len(self.helpers):
            raise ValueError("Helper IDs must be unique within a profile")
        profile_fields.descriptors(self)
        if len(encoded(self.snapshot_definition()).encode()) > 48 * 1024:
            raise ValueError("Profile definition exceeds 48 KiB")
        return self

    @property
    def revision(self):
        return definition_revision(self.snapshot_definition())

    def snapshot_definition(self):
        # Older replicas read schema v1 and hash this same definition on create.
        definition = self.model_dump(exclude_none=True)
        # Keep legacy snapshots and create retries equivalent through the 0.x transition.
        admin = definition.get("admin", {})
        if not admin.get("custom_editable_fields"):
            admin.pop("custom_editable_fields", None)
        if admin.get("exposedPorts", {}).get("enabled") and admin["exposedPorts"].get(
            "allowedPorts"
        ):
            definition["exposedPorts"] = admin.pop("exposedPorts")
            if not admin:
                del definition["admin"]
        if "admin" in definition and set(admin) <= {"resources"}:
            definition["ui"] = definition.pop("admin")
        provider = profile_backend(self).key
        if provider not in LEGACY_PROVIDERS or any(
            option.key in definition for option in integrations.PROFILE_OPTIONS
        ):
            definition["integrations"] = {
                key: definition.pop(key)
                for key in profile_models()
                if key in definition
            }
        legacy_ports = definition.get("integrations", {}).get("exposedPorts")
        if legacy_ports and legacy_ports.get("enabled") is True:
            legacy_ports.pop("enabled")
        return definition

    def public(self, settings=None):
        backend = profile_backend(self)
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "revision": self.revision,
            "helpers": [h.public() for h in self.helpers],
            "backend": backend.key,
            "capabilities": backend.profile.capabilities(settings),
        }


def build_profile_model():
    fields = {}
    for key, model in profile_models().items():
        if (
            key == "integrations"
            or key in CommonProfile.model_fields
            or hasattr(CommonProfile, key)
        ):
            raise ValueError(
                f"Profile integration key conflicts with a core field: {key}"
            )
        fields[key] = (model | None, None)
    return create_model("Profile", __base__=CommonProfile, **fields)


Profile = build_profile_model()


class Profiles:
    def __init__(self, settings):
        self.settings = settings
        if len(settings.profiles.encode()) > 512 * 1024:
            raise ValueError("Profile catalog exceeds 512 KiB")
        raw = json.loads(settings.profiles)
        if not isinstance(raw, list) or not 1 <= len(raw) <= 32:
            raise ValueError("Profiles must contain between 1 and 32 definitions")
        values = [Profile.model_validate(item) for item in raw]
        self.items = {p.id: p for p in values}
        if len(self.items) != len(values) or settings.default_profile not in self.items:
            raise ValueError(
                "Profile IDs must be unique and defaultProfile must reference a seeded profile"
            )
        for profile in values:
            backend = profile_backend(profile)
            if validate := getattr(backend.profile, "validate_settings", None):
                validate(settings)
            if profile.admin and profile.admin.resources:
                for size in (
                    profile.admin.resources.minimum,
                    profile.admin.resources.maximum,
                ):
                    policy(settings).validate_allocation(size.allocation())
            try:
                self.render(profile, self.size(profile))
            except (KeyError, TypeError, AttributeError, StopIteration) as exc:
                raise ValueError(
                    f"Profile {profile.id} does not match the supported native Sandbox layout"
                ) from exc

    def get(self, profile_id=None, revision=None):
        profile = self.items.get(profile_id or self.settings.default_profile)
        if profile is None:
            raise HTTPException(422, "Select an available profile")
        if revision and revision != profile.revision:
            raise HTTPException(
                409, "Profile revision changed; refresh before creating"
            )
        return profile

    def bounds(self, profile=None):
        limits = policy(self.settings)
        result = {}
        for field in limits.defaults.model_dump():
            key = (
                "cpu_millicores"
                if field.startswith("cpu_")
                else "memory_mib"
                if field.startswith("memory_")
                else "workspace_gib"
            )
            result[field] = getattr(limits, key).model_dump()
        if profile and profile.admin and profile.admin.resources:
            for field, bounds in profile.admin.resources.bounds().items():
                result[field] = {
                    "min": max(result[field]["min"], bounds["min"]),
                    "max": min(result[field]["max"], bounds["max"]),
                }
        backend = profile_backend(profile)
        if backend and (bounds := getattr(backend.profile, "resource_bounds", None)):
            result.update(bounds(self.settings))
        return result

    def validate_size(self, profile, requested):
        size = chosen(self.settings, requested)
        if profile and profile.admin and profile.admin.resources:
            try:
                profile.admin.resources.validate_allocation(size)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        backend = profile_backend(profile)
        if backend and (validate := getattr(backend.profile, "validate_size", None)):
            try:
                validate(size, self.settings)
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from None
        return size

    def size(self, profile, requested=None):
        if requested is not None:
            return self.validate_size(profile, requested)
        if profile.admin and profile.admin.resources:
            return self.validate_size(
                profile, profile.admin.resources.default.allocation()
            )
        backend = profile_backend(profile)
        return self.validate_size(profile, backend.profile.size(profile, self.settings))

    def render(self, profile, size):
        return profile_backend(profile).profile.render(profile, size, self.settings)


def applied(sandbox):
    sandbox.require_metadata()
    return sandbox.profile_snapshot


def helper(cr, helper_id):
    snapshot = applied(cr)
    if snapshot:
        for entry in snapshot["definition"]["helpers"]:
            if entry["id"] == helper_id:
                return Helper.model_validate(entry)
    raise HTTPException(404, "Helper is not defined in this sandbox's applied profile")
