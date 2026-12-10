"""Deployment policy and the subset of ports offered by a profile."""

from functools import cached_property
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Annotated

Port = Annotated[int, Field(strict=True, ge=1, le=65535)]
Ports = Annotated[list[Port], Field(max_length=64)]
DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
DNS_NAME = rf"^{DNS_LABEL}(?:\.{DNS_LABEL})*$"


class ExposedPortsProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = True
    allowedPorts: Ports = Field(default_factory=list)


class IngressChoice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    className: str = Field(max_length=253, pattern=DNS_NAME)
    label: str = Field(default="", max_length=80)
    domain: str = Field(default="", max_length=210, pattern=rf"^$|{DNS_NAME}")
    tlsSecret: str = Field(default="", max_length=253, pattern=rf"^$|{DNS_NAME}")


class IngressSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    className: str = Field(default="", max_length=253, pattern=rf"^$|{DNS_NAME}")
    tlsSecret: str = Field(default="", max_length=253, pattern=rf"^$|{DNS_NAME}")

    label: str = Field(default="", max_length=80)
    alternatives: list[IngressChoice] = Field(default_factory=list, max_length=32)


SHARED = "@shared"


class SharedRoute(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    domain: str = Field(default="", max_length=210, pattern=rf"^$|{DNS_NAME}")
    label: str = Field(default="Shared app endpoint", min_length=1, max_length=80)


class Platform(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    sessionSeconds: int = Field(default=3600, ge=60, le=86400)
    domain: str = Field(default="", max_length=210, pattern=rf"^$|{DNS_NAME}")
    sharedRouting: SharedRoute = Field(default_factory=SharedRoute)
    ingress: IngressSettings = Field(default_factory=IngressSettings)
    allowedPorts: Ports = Field(default_factory=list)

    @model_validator(mode="after")
    def configured(self):
        ingress_requested = any(
            (
                self.domain,
                self.ingress.className,
                self.ingress.tlsSecret,
                self.ingress.alternatives,
            )
        )
        if (
            self.enabled
            and (ingress_requested or not self.sharedRouting.domain)
            and not (self.domain and self.ingress.className and self.ingress.tlsSecret)
        ):
            raise ValueError(
                "Enabled exposedPorts require domain, ingress.className and ingress.tlsSecret"
            )
        names = [
            self.ingress.className,
            *(c.className for c in self.ingress.alternatives),
        ]
        if len(set(names)) != len(names):
            raise ValueError("Each offered Ingress class must have a unique className")
        return self

    @cached_property
    def routes(self) -> dict[str, IngressChoice]:
        if not self.enabled or not self.domain:
            return {}
        default = IngressChoice(
            className=self.ingress.className,
            label=self.ingress.label,
            domain=self.domain,
            tlsSecret=self.ingress.tlsSecret,
        )
        return {
            choice.className: choice.model_copy(
                update={
                    "domain": choice.domain or default.domain,
                    "tlsSecret": choice.tlsSecret or default.tlsSecret,
                }
            )
            for choice in (default, *self.ingress.alternatives)
        }

    @property
    def default_route(self) -> str | None:
        if self.enabled:
            return self.ingress.className or SHARED
        return None

    def selected(self, entry):
        if entry["desired"].get("route") == "shared":
            return self.sharedRouting if self.enabled and self.sharedRouting.domain else None
        name = entry["desired"].get("ingressClass", self.ingress.className)
        return self.routes.get(name)

    def validate_origin(self, origin):
        host = urlsplit(origin).hostname or ""
        if any(
            host == choice.domain
            or host.endswith("." + choice.domain)
            or choice.domain.endswith("." + host)
            for choice in (*self.routes.values(), self.sharedRouting)
            if choice.domain
        ):
            raise ValueError("Use a preview DNS zone separate from the portal")

    def ports(self, profile):
        if not self.enabled or not profile.enabled:
            return []
        limits = [
            set(items) for items in (self.allowedPorts, profile.allowedPorts) if items
        ]
        return sorted(set.intersection(*limits)) if limits else range(1, 65536)


def options(record):
    definition = (record.profile_snapshot or {}).get("definition") or {}
    admin = definition.get("admin") or {}
    legacy = (definition.get("integrations") or {}).get("exposedPorts", {})
    return ExposedPortsProfile.model_validate(admin.get("exposedPorts", legacy))


def supports_sandbox(record):
    from .. import registered

    return options(record).enabled and any(
        p.key == record.provider
        and callable(getattr(p.Integration, "preview_target", None))
        for p in registered()
    )


def policy(store):
    return Platform.model_validate_json(store.settings.exposed_ports)


def hostname(record, route, port, entry=None):
    if isinstance(route, SharedRoute):
        host = entry.get("hostname") if entry else None
        return host if host and host.partition(".")[2] == route.domain else None
    return f"s-{record.id.hex}-p{port}.{route.domain}"
