"""Provider-independent metadata records and persistence contract."""

import hashlib
import json
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

if TYPE_CHECKING:
    from .executions import ExecutionRecords
    from .restarts import RestartRecords
    from .database import DatabaseSettings


class StorageError(Exception):
    """A sanitized persistence failure, safe to report without database details."""


def scope_key(provider, instance, scope):
    return hashlib.sha256(json.dumps([provider, instance, scope]).encode()).hexdigest()


class Conflict(StorageError):
    """A request, revision or native identity conflicts with a saved record."""


class SchemaMismatch(StorageError):
    """The database schema is incompatible with this portal image."""


class SchemaUpgradeRequired(SchemaMismatch):
    """Only known, unapplied revisions separate the database from this image."""


class Lease(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=160)
    token: UUID
    expires_at: datetime


class ManifestUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    manifest: dict[str, JsonValue]
    requested_mode: Literal["running", "suspended"] = "running"


class MCPConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = Field(default=False, strict=True)


class SandboxIntent(ManifestUpdate):
    id: UUID
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,15}$")
    owner: str = Field(min_length=1, max_length=254)
    title: str = Field(default="My sandbox", min_length=1, max_length=80)
    provider: str = Field(min_length=1, max_length=40)
    provider_instance: str = Field(min_length=1, max_length=254)
    profile_snapshot: dict[str, JsonValue] | None = None
    scope: str = Field(min_length=1, max_length=512)
    scope_owner: str = Field(default="", max_length=254)
    resource_usage: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def namespace_owner(cls, values):
        if isinstance(values, dict) and not values.get("scope_owner"):
            return {**values, "scope_owner": values.get("owner", "")}
        return values


OPENSHELL_WORKSPACE_REPLACEMENT = "openshell-workspace-v1"
# Keep operation identifiers stable for updates already in progress.
OPENSHELL_STOPPED_UPDATE = "openshell-image-v1"
OPENSHELL_UPDATE = "openshell-image-v2"
OPENSHELL_PROFILE_UPDATES = frozenset({OPENSHELL_STOPPED_UPDATE, OPENSHELL_UPDATE})
OPENSHELL_REPLACEMENTS = OPENSHELL_PROFILE_UPDATES | {OPENSHELL_WORKSPACE_REPLACEMENT}


class PendingOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["create", "configure", "mode", "delete", "integration", "restart"]
    request_id: UUID
    actor: str
    state: Literal["pending", "needs_attention"] = "pending"
    parameters: dict[str, JsonValue] = Field(default_factory=dict)

    @property
    def live_profile_update(self) -> bool:
        return self.kind == "integration" and "target_profile" in self.parameters

    @property
    def error(self) -> str | None:
        value = self.parameters.get("_error")
        return value if isinstance(value, str) else None


class NativeBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    key: str = Field(min_length=1, max_length=512)
    reference: dict[str, JsonValue]


class ScheduledUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)
    version: UUID
    owner: str
    scheduled_for: float
    latest_start: float
    profile_revision: str
    target_image: str | None
    source: str
    running: bool
    via_mcp: bool = False
    review_required: bool = False

    @property
    def requires_replacement(self):
        # Persist the pinned boot image for every replacement in the existing schedule format.
        return self.target_image is not None


class SandboxRecord(SandboxIntent):
    scheduled_update: ScheduledUpdate | None = None
    binding: NativeBinding | None = None
    revision: int
    created_at: datetime
    updated_at: datetime
    grants: dict[str, Literal["view", "shell"]] = Field(default_factory=dict)
    control: dict[str, JsonValue] = Field(default_factory=dict)
    operation: PendingOperation | None = None
    deleted_at: datetime | None = None

    @property
    def restart_queued(self):
        return bool(self.operation and self.operation.kind == "restart"
                    and self.operation.parameters.get("phase") == "queued")

    @property
    def provider_manifest(self):
        return {
            key: value for key, value in self.manifest.items() if key != "integrations"
        }

    @property
    def mcp(self):
        return MCPConfiguration.model_validate(
            self.manifest.get("integrations", {}).get("mcp", {})
        )


class PortalControls(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    policy: dict[str, JsonValue]
    revision: int = Field(ge=1)


class MetadataStore(Protocol):
    """Shared guarantees; authorization and provider calls belong to the caller."""

    executions: "ExecutionRecords"
    restarts: "RestartRecords"

    def save_activity(self, rows: list[dict]) -> None: ...

    def activity_summaries(self, ids: list[str], now: int) -> dict: ...

    def admin_records(self, *, ids=None, **options) -> tuple[list[SandboxRecord], dict]: ...

    def publish_terminal_counts(self, replica: str, counts: dict[str, int], ttl: int) -> None: ...

    def fresh_terminal_counts(self, ttl: int): ...

    def reserve_create(
        self,
        intent: SandboxIntent,
        request_id: UUID,
        *,
        quota: dict[str, str] | None = None,
        retained_usage: dict[str, str] | None = None,
    ) -> SandboxRecord:
        """Reserve once per owner/request; changed retry input raises Conflict."""
        ...

    def get_sandbox(self, sandbox_id: UUID) -> SandboxRecord | None: ...

    def save_mcp(
        self,
        sandbox_id: UUID,
        configuration: MCPConfiguration,
        *,
        expected_revision: int,
    ) -> SandboxRecord: ...

    def find_creation(self, owner: str, request_id: UUID) -> SandboxRecord | None: ...

    def find_sandbox(
        self,
        name: str,
        *,
        owner: str | None = None,
        scope: str | None = None,
        scope_owner: str | None = None,
    ) -> SandboxRecord | None: ...

    def list_sandboxes(
        self,
        *,
        after: UUID | None = None,
        limit: int = 100,
        owner: str | None = None,
        include_deleted: bool = False,
    ) -> list[SandboxRecord]: ...

    def list_scopes(self) -> list[dict]: ...

    def get_scope_grants(
        self, owner: str, provider: str, provider_instance: str, scope: str
    ) -> dict[str, str]: ...

    def clear_scope_grants(
        self, provider: str, provider_instance: str, scope: str
    ) -> None: ...

    def list_authorized_sandboxes(
        self, principal: str, *, after: UUID | None = None, limit: int = 100
    ) -> list[SandboxRecord]: ...

    def confirm_binding(
        self,
        sandbox_id: UUID,
        binding: NativeBinding,
        *,
        expected_revision: int,
        lease: Lease | None = None,
        operation_id: UUID | None = None,
    ) -> SandboxRecord:
        """Bind one native identity; an identical confirmed binding is retry-safe."""
        ...

    def checkpoint_update(self, sandbox_id: UUID, parameters: dict, *, expected_revision: int, lease: Lease, operation_id: UUID, error: str | None = None) -> SandboxRecord: ...

    def resume_replacement(self, sandbox_id: UUID, *, expected_revision: int, lease: Lease, operation_id: UUID, target_id: str | None = None) -> SandboxRecord: ...

    def finish_replacement(self, sandbox_id: UUID, binding: NativeBinding, resource_usage: dict[str, str], *, expected_revision: int, lease: Lease, operation_id: UUID) -> SandboxRecord: ...

    def revise_manifest(
        self,
        sandbox_id: UUID,
        manifest: dict[str, JsonValue],
        *,
        expected_revision: int,
        requested_mode: Literal["running", "suspended"],
    ) -> SandboxRecord: ...

    def set_scope_grants(
        self,
        sandbox_id: UUID,
        members: dict[str, Literal["view", "shell"]],
        *,
        expected_revision: int,
    ) -> SandboxRecord:
        """Replace access to the allocation's owner/provider/instance/scope atomically."""
        ...

    def save_sandbox_control(
        self, sandbox_id: UUID, control: dict[str, JsonValue], *, expected_revision: int
    ) -> SandboxRecord: ...

    def save_profile_snapshot(
        self, sandbox_id: UUID, snapshot: dict, *, expected_revision: int, consume_schedule: bool = False
    ) -> SandboxRecord: ...

    def save_schedule(
        self, sandbox_id: UUID, schedule: ScheduledUpdate | None, *, expected_revision: int
    ) -> SandboxRecord: ...

    def begin_operation(
        self,
        sandbox_id: UUID,
        operation: PendingOperation,
        *,
        expected_revision: int,
        manifest: dict[str, JsonValue],
        requested_mode: Literal["running", "suspended"],
        resource_usage: dict[str, str],
        quota: dict[str, str] | None = None,
        retained_usage: dict[str, str] | None = None,
        replace_operation_id: UUID | None = None,
    ) -> SandboxRecord: ...

    def finish_operation(
        self,
        sandbox_id: UUID,
        *,
        expected_revision: int,
        resource_usage: dict[str, str],
        restore_manifest: dict | None = None,
        deleted: bool = False,
        lease: Lease | None = None,
        operation_id: UUID | None = None,
    ) -> SandboxRecord: ...

    def operation_needs_attention(
        self,
        sandbox_id: UUID,
        *,
        expected_revision: int,
        error: str | None = None,
        creation_rejected: bool = False,
        lease: Lease | None = None,
        operation_id: UUID | None = None,
    ) -> SandboxRecord: ...

    def acquire_lease(self, name: str, *, seconds: int) -> Lease | None:
        """Claim with database time; an unexpired claim returns None."""
        ...

    def renew_lease(self, lease: Lease, *, seconds: int) -> bool: ...

    def release_lease(self, lease: Lease) -> None: ...

    def scope_has_sandboxes(
        self, provider: str, provider_instance: str, scope: str
    ) -> bool: ...

    def get_controls(self) -> PortalControls:
        """Read the required record seeded by the explicit schema migration."""
        ...

    def save_controls(
        self, policy: dict[str, JsonValue], *, expected_revision: int
    ) -> PortalControls: ...

    def check_schema(self) -> None: ...

    def migrate(self) -> None: ...

    def close(self) -> None: ...


def open_store(settings: "DatabaseSettings") -> MetadataStore:
    from .sql import SQLMetadataStore

    return SQLMetadataStore(settings)
