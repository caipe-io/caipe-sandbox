"""Revision-checked updates shared by portal and MCP integration controls."""

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class SyncConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    uid: str = Field(min_length=1, max_length=512)
    revision: int = Field(ge=1)


class IntegrationUpdate(SyncConfiguration):
    native_revision: str = Field(min_length=1, max_length=512)
    configuration: dict[str, JsonValue]


class UpdateReview(SyncConfiguration):
    profile_revision: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    requires_replacement: bool = Field(default=False, strict=True)
    target_image: str | None = Field(default=None, min_length=1, max_length=1024)

    @model_validator(mode="before")
    @classmethod
    def legacy_review(cls, value):
        # Older clients confirmed replacement by providing the reviewed image digest.
        if isinstance(value, dict) and "requires_replacement" not in value and value.get("target_image"):
            return {**value, "requires_replacement": True}
        return value
