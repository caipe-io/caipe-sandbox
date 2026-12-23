"""Deployment policy and the subset of ports offered by a profile."""

import re
from functools import cached_property
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
from pydantic_core import SchemaError, SchemaValidator, core_schema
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


class CustomNameDenied(HTTPException):
    def __init__(self):
        super().__init__(422, "This subdomain is reserved by your platform. Choose another name or use a generated URL.")


class CustomNames(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    reserved: list[Annotated[str, Field(pattern=rf"^{DNS_LABEL}$")]] = Field(
        default_factory=list, max_length=256
    )

    deniedPatterns: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        default_factory=list, max_length=64
    )
    _patterns: list[SchemaValidator] = PrivateAttr(default_factory=list)

    @model_validator(mode="after")
    def compile_patterns(self):
        try:
            self._patterns = [
                SchemaValidator(
                    core_schema.str_schema(pattern=pattern, regex_engine="rust-regex")
                )
                for pattern in self.deniedPatterns
            ]
        except SchemaError as exc:
            raise ValueError(f"Invalid custom hostname deny pattern: {exc}") from exc
        return self

    def hostname(self, name, domain):
        if not self.permits(name):
            if not self.enabled:
                raise HTTPException(422, "Custom subdomains are disabled. Use a generated URL.")
            if not re.fullmatch(DNS_LABEL, name):
                raise HTTPException(422, "Choose a valid lowercase DNS label.")
            raise CustomNameDenied()
        host = f"{name}.{domain}"
        if len(host) > 253:
            raise HTTPException(422, "App hostname is too long")
        return host

    def permits(self, name):
        return (
            self.enabled
            and re.fullmatch(DNS_LABEL, name) is not None
            and not name.startswith(("app-", "s-", "xn--"))
            and name not in self.reserved
            and not any(pattern.isinstance_python(name) for pattern in self._patterns)
        )


class Platform(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    openShellServiceDomain: str = Field(default="", max_length=210, pattern=rf"^$|{DNS_NAME}")
    maxConcurrentRequests: int = Field(default=16, ge=2, le=128)
    maxConcurrentRequestsPerSandbox: int = Field(default=8, ge=1, le=127)
    sessionSeconds: int = Field(default=3600, ge=60, le=86400)
    domain: str = Field(default="", max_length=210, pattern=rf"^$|{DNS_NAME}")
    customNames: CustomNames = Field(default_factory=CustomNames)
    sharedRouting: SharedRoute = Field(default_factory=SharedRoute)
    ingress: IngressSettings = Field(default_factory=IngressSettings)
    allowedPorts: Ports = Field(default_factory=list)

    @model_validator(mode="after")
    def configured(self):
        if self.openShellServiceDomain and not self.enabled:
            raise ValueError("OpenShell service preparation requires exposedPorts.enabled")
        if self.maxConcurrentRequestsPerSandbox >= self.maxConcurrentRequests:
            raise ValueError("maxConcurrentRequestsPerSandbox must be below maxConcurrentRequests")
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
        if self.openShellServiceDomain and any(
            self.openShellServiceDomain == route.domain
            for route in (*self.routes.values(), self.sharedRouting)
        ):
            raise ValueError("Use a separate private domain for OpenShell services")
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
        desired = entry["desired"]
        if desired.get("customName") and not self.customNames.permits(desired["customName"]):
            return None
        if desired.get("route") == "shared":
            return self.sharedRouting if self.enabled and self.sharedRouting.domain else None
        route = self.routes.get(desired.get("ingressClass", self.ingress.className))
        if route and desired.get("hostname") and desired["hostname"].partition(".")[2] != route.domain:
            return None
        return route

    def validate_origin(self, origin):
        host = urlsplit(origin).hostname or ""
        if any(
            host == domain or host.endswith("." + domain) or domain.endswith("." + host)
            for domain in (
                *(route.domain for route in self.routes.values()),
                self.sharedRouting.domain, self.openShellServiceDomain,
            )
            if domain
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
    if isinstance(route, SharedRoute) or (entry and entry["desired"].get("hostname")):
        host = entry.get("hostname") if entry else None
        return host if host and host.partition(".")[2] == route.domain else None
    return f"s-{record.id.hex}-p{port}.{route.domain}"
