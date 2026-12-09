"""Access to one HTTP application, independent of sandbox or shell grants."""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PortSharing(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["private", "people", "link"] = "private"
    people: Annotated[list[str], Field(max_length=100)] = Field(default_factory=list)

    @model_validator(mode="after")
    def recipients(self):
        if (self.mode == "people") != bool(self.people):
            raise ValueError("Select specific people and enter at least one email")
        self.people = sorted({email.strip().lower() for email in self.people})
        if any(
            len(email) > 254
            or not re.fullmatch(r"[^\s@,;]+@[^\s@,;]+\.[^\s@,;]+", email)
            for email in self.people
        ):
            raise ValueError("Enter valid email addresses")
        return self

    def allows(self, visitor, owner):
        return (
            visitor == owner
            or self.mode == "link"
            or (self.mode == "people" and visitor in self.people)
        )


def sharing(entry):
    return PortSharing.model_validate(entry["desired"].get("sharing", {}))


def visible_ports(ports, owner, viewer):
    if viewer == owner:
        return ports
    visible = []
    for port in ports:
        access = PortSharing.model_validate(port.get("sharing", {}))
        if access.allows(viewer, owner):
            visible.append({**port, "sharing": {"mode": access.mode}})
    return visible
