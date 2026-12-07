"""Deployment policy and the subset of ports offered by a profile."""

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator
from typing import Annotated

Port = Annotated[int, Field(strict=True, ge=1, le=65535)]
Ports = Annotated[list[Port], Field(min_length=1, max_length=64)]
DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?"
DNS_NAME = rf"^{DNS_LABEL}(?:\.{DNS_LABEL})*$"


class IngressProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allowedPorts: Ports


class Platform(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    enabled: bool = False
    domain: str = Field(default="", max_length=210, pattern=rf"^$|{DNS_NAME}")
    className: str = Field(default="", max_length=253, pattern=rf"^$|{DNS_NAME}")
    tlsSecret: str = Field(default="", max_length=253, pattern=rf"^$|{DNS_NAME}")
    allowedPorts: Ports = Field(default_factory=lambda: [8080])

    @model_validator(mode="after")
    def configured(self):
        if self.enabled and not (self.domain and self.className and self.tlsSecret):
            raise ValueError(
                "Enabled ingresses require domain, className and tlsSecret"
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
        return (
            sorted(set(profile.allowedPorts).intersection(self.allowedPorts))
            if self.enabled
            else []
        )


def options(record):
    blocks = ((record.profile_snapshot or {}).get("definition") or {}).get(
        "integrations", {}
    )
    return (
        IngressProfile.model_validate(blocks["ingresses"])
        if "ingresses" in blocks
        else None
    )


def supports_sandbox(record):
    from .. import registered

    return options(record) is not None and any(
        p.key == record.provider
        and callable(getattr(p.Integration, "preview_target", None))
        for p in registered()
    )


def policy(store):
    return Platform.model_validate_json(store.settings.ingresses)


def hostname(record, platform, port):
    return f"s-{record.id.hex}-p{port}.{platform.domain}"
