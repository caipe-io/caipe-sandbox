"""Revision-checked updates shared by portal and MCP integration controls."""

from pydantic import BaseModel, ConfigDict, Field, JsonValue


class SyncConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uid: str = Field(min_length=1, max_length=512)
    revision: int = Field(ge=1)


class IntegrationUpdate(SyncConfiguration):
    native_revision: str = Field(min_length=1, max_length=512)
    configuration: dict[str, JsonValue]
