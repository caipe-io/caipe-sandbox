"""Deployment policy and the subset of ports offered by a profile."""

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


class IngressSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    className: str = Field(default="", max_length=253, pattern=rf"^$|{DNS_NAME}")
    tlsSecret: str = Field(default="", max_length=253, pattern=rf"^$|{DNS_NAME}")


class Platform(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    sessionSeconds: int = Field(default=3600, ge=60, le=86400)
    domain: str = Field(default="", max_length=210, pattern=rf"^$|{DNS_NAME}")
    ingress: IngressSettings = Field(default_factory=IngressSettings)
    allowedPorts: Ports = Field(default_factory=list)

    @model_validator(mode="after")
    def configured(self):
        if self.enabled and not (
            self.domain and self.ingress.className and self.ingress.tlsSecret
        ):
            raise ValueError(
                "Enabled exposedPorts require domain, ingress.className and ingress.tlsSecret"
            )
        return self

    def validate_origin(self, origin):
        host = urlsplit(origin).hostname or ""
        if self.enabled and (
            host == self.domain
            or host.endswith("." + self.domain)
            or self.domain.endswith("." + host)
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


def hostname(record, platform, port):
    return f"s-{record.id.hex}-p{port}.{platform.domain}"
