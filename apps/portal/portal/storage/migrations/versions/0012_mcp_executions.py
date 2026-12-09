"""Track sandbox-owned command executions across portal replicas."""

import sqlalchemy as sa
from alembic import op

revision = "0012_mcp_executions"
down_revision = "0011_manifest_integrations"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mcp_executions",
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
    op.create_index("ix_execution_due", "mcp_executions", ["due"])


def downgrade():
    op.drop_table("mcp_executions")
