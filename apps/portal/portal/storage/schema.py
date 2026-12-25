"""Current relational schema; native specifications remain JSON documents."""

import sqlalchemy as sa

metadata = sa.MetaData()
leases = sa.Table(
    "portal_leases",
    metadata,
    sa.Column("name", sa.String(160), primary_key=True),
    sa.Column("token", sa.String(36), nullable=False),
    sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
)
controls = sa.Table(
    "portal_controls",
    metadata,
    sa.Column("id", sa.String(16), primary_key=True),
    sa.Column("policy", sa.JSON, nullable=False),
    sa.Column("revision", sa.Integer, nullable=False),
    sa.CheckConstraint("id = 'global'", name="ck_controls_singleton"),
    sa.CheckConstraint("revision >= 1", name="ck_controls_revision"),
)
sandboxes = sa.Table(
    "sandboxes",
    metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("owner", sa.String(254), nullable=False),
    sa.Column("name", sa.String(16), nullable=False),
    sa.Column("title", sa.String(80), nullable=False),
    sa.Column("provider", sa.String(40), nullable=False),
    sa.Column("provider_instance", sa.String(254), nullable=False),
    sa.Column("manifest", sa.JSON, nullable=False),
    sa.Column("profile_snapshot", sa.JSON(none_as_null=True)),
    sa.Column("scope", sa.String(512), nullable=False, server_default=""),
    sa.Column("scope_owner", sa.String(254), nullable=False, server_default=""),
    sa.Column("resource_usage", sa.JSON, nullable=False, server_default="{}"),
    sa.Column("control", sa.JSON, nullable=False, server_default="{}"),
    sa.Column("scheduled_update", sa.JSON(none_as_null=True)),
    sa.Column("operation", sa.JSON(none_as_null=True)),
    sa.Column("deleted_at", sa.DateTime(timezone=True)),
    sa.Column("requested_mode", sa.String(16), nullable=False),
    sa.Column("native_key", sa.String(512)),
    sa.Column("native_reference", sa.JSON(none_as_null=True)),
    sa.Column("revision", sa.Integer, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    sa.UniqueConstraint("owner", "name", name="uq_sandbox_owner_name"),
    sa.UniqueConstraint(
        "provider", "provider_instance", "native_key", name="uq_sandbox_native"
    ),
    sa.CheckConstraint("requested_mode IN ('running', 'suspended')", name="ck_mode"),
)
sa.Index("ix_sandbox_scope", sandboxes.c.provider, sandboxes.c.scope)
grants = sa.Table(
    "scope_grants",
    metadata,
    sa.Column("owner", sa.String(254), primary_key=True),
    sa.Column("provider", sa.String(40), primary_key=True),
    sa.Column("provider_instance", sa.String(254), primary_key=True),
    sa.Column("scope", sa.String(512), primary_key=True),
    sa.Column("principal", sa.String(254), primary_key=True),
    sa.Column("role", sa.String(8), nullable=False),
    sa.CheckConstraint("role IN ('view', 'shell')", name="ck_scope_grant_role"),
)
sa.Index("ix_scope_grant_principal", grants.c.principal)
requests = sa.Table(
    "creation_requests",
    metadata,
    sa.Column("owner", sa.String(254), primary_key=True),
    sa.Column("request_id", sa.String(36), primary_key=True),
    sa.Column("fingerprint", sa.String(64), nullable=False),
    sa.Column(
        "sandbox_id", sa.String(36), sa.ForeignKey("sandboxes.id"), nullable=False
    ),
)

attachments = sa.Table(
    "object_attachments",
    metadata,
    sa.Column(
        "sandbox_id", sa.String(36), sa.ForeignKey("sandboxes.id"), primary_key=True
    ),
    sa.Column("integration", sa.String(40), primary_key=True),
    sa.Column("slot", sa.String(40), primary_key=True),
    sa.Column("revision", sa.String(36), nullable=False),
    sa.Column("deferred_by_policy", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("reconcile_ingress", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("ownership", sa.String(36), nullable=False),
    sa.Column("object_uid", sa.String(128)),
    sa.Column("app_service", sa.JSON(none_as_null=True)),
    sa.Column("launch_hash", sa.String(64)),
    sa.Column("next_check", sa.DateTime(timezone=True)),
)

app_routes = sa.Table(
    "app_routes",
    metadata,
    sa.Column("hostname", sa.String(253), primary_key=True),
    sa.Column("sandbox_id", sa.String(36)),
    sa.Column("slot", sa.String(40)),
    sa.UniqueConstraint("sandbox_id", "slot", name="uq_app_route_attachment"),
)

preview_launches = sa.Table(
    "preview_launches",
    metadata,
    sa.Column("digest", sa.String(64), primary_key=True),
    sa.Column("revision", sa.String(36), nullable=False),
    sa.Column("expires", sa.DateTime(timezone=True), nullable=False, index=True),
)

executions = sa.Table(
    "mcp_executions",
    metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column(
        "sandbox_id",
        sa.String(36),
        sa.ForeignKey("sandboxes.id", ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column("actor", sa.Text, nullable=False),
    sa.Column("subject", sa.Text, nullable=False),
    sa.Column("client_id", sa.Text, nullable=False),
    sa.Column("title", sa.String(80), nullable=False),
    sa.Column("native_uid", sa.Text, nullable=False),
    sa.Column("target", sa.JSON, nullable=False),
    sa.Column("origin", sa.String(128), nullable=False),
    sa.Column("slot", sa.Integer),
    sa.Column("state", sa.String(12), nullable=False),
    sa.Column("cancel_requested", sa.Boolean, nullable=False),
    sa.Column("exit_code", sa.Integer),
    sa.Column("started", sa.BigInteger, nullable=False),
    sa.Column("deadline", sa.BigInteger, nullable=False),
    sa.Column("due", sa.BigInteger, nullable=False),
    sa.Column("expires_at", sa.BigInteger),
    sa.UniqueConstraint("origin", "slot", name="uq_execution_origin_slot"),
    sa.CheckConstraint(
        "state IN ('starting','running','completed','unknown')",
        name="ck_execution_state",
    ),
)
sa.Index("ix_execution_due", executions.c.due)

terminal_activity = sa.Table(
    "terminal_activity",
    metadata,
    sa.Column("replica", sa.String(64), primary_key=True),
    sa.Column("observed", sa.BigInteger, nullable=False),
    sa.Column("counts", sa.JSON, nullable=False),
)

usage = sa.Table(
    "sandbox_activity",
    metadata,
    sa.Column("sandbox_id", sa.String(36), sa.ForeignKey("sandboxes.id"), primary_key=True),
    sa.Column("channel", sa.String(12), primary_key=True),
    sa.Column("exposure", sa.String(36), primary_key=True),
    sa.Column("bucket", sa.BigInteger, primary_key=True),
    sa.Column("writer", sa.String(36), primary_key=True),
    sa.Column("observed", sa.BigInteger, nullable=False),
    sa.Column("actor", sa.String(254)),
    sa.Column("total", sa.BigInteger, nullable=False),
    sa.Column("errors", sa.BigInteger, nullable=False),
)
sa.Index("ix_activity_bucket", usage.c.bucket)


restart_batches = sa.Table(
    "restart_batches",
    metadata,
    sa.Column("id", sa.String(36), primary_key=True),
    sa.Column("actor", sa.String(254), nullable=False),
    sa.Column("admin", sa.Boolean, nullable=False),
    sa.Column("slot", sa.String(16), unique=True),
    sa.Column("state", sa.String(20), nullable=False),
    sa.Column("created", sa.BigInteger, nullable=False),
    sa.Column("targets", sa.JSON, nullable=False),
)
sa.Index("ix_restart_state", restart_batches.c.state, restart_batches.c.created)
