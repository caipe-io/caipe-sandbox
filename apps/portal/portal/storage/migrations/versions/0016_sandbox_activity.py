"""Bounded activity counters and latest successful interaction."""

import sqlalchemy as sa
from alembic import op

revision = "0016_sandbox_activity"
down_revision = "0015_scheduled_updates"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "sandbox_activity",
        sa.Column(
            "sandbox_id", sa.String(36), sa.ForeignKey("sandboxes.id"), primary_key=True
        ),
        sa.Column("channel", sa.String(12), primary_key=True),
        sa.Column("exposure", sa.String(36), primary_key=True),
        sa.Column("bucket", sa.BigInteger, primary_key=True),
        sa.Column("writer", sa.String(36), primary_key=True),
        sa.Column("observed", sa.BigInteger, nullable=False),
        sa.Column("actor", sa.String(254)),
        sa.Column("total", sa.BigInteger, nullable=False),
        sa.Column("errors", sa.BigInteger, nullable=False),
    )
    op.create_index("ix_activity_bucket", "sandbox_activity", ["bucket"])


def downgrade():
    op.drop_table("sandbox_activity")
