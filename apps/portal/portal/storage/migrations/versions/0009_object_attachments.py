"""Retain versioned integration intent independently of VM operations."""

import sqlalchemy as sa
from alembic import op

revision = "0009_object_attachments"
down_revision = "0008_mcp"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "object_attachments",
        sa.Column(
            "sandbox_id", sa.String(36), sa.ForeignKey("sandboxes.id"), primary_key=True
        ),
        sa.Column("integration", sa.String(40), primary_key=True),
        sa.Column("slot", sa.String(40), primary_key=True),
        sa.Column("revision", sa.String(36), nullable=False),
        sa.Column("desired", sa.JSON, nullable=False),
        sa.Column("ownership", sa.String(36), nullable=False),
        sa.Column("object_uid", sa.String(128)),
        sa.Column("launch_hash", sa.String(64)),
        sa.Column("next_check", sa.DateTime(timezone=True)),
    )


def downgrade():
    raise RuntimeError("Restore a compatible backup before removing integration intent")
