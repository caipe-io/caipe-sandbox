"""Reviewed restart requests and their ordered progress."""

import sqlalchemy as sa
from alembic import op

revision = "0017_restart_batches"
down_revision = "0016_sandbox_activity"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "restart_batches",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("actor", sa.String(254), nullable=False),
        sa.Column("admin", sa.Boolean, nullable=False),
        sa.Column("slot", sa.String(16), unique=True),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("created", sa.BigInteger, nullable=False),
        sa.Column("targets", sa.JSON, nullable=False),
    )
    op.create_index("ix_restart_state", "restart_batches", ["state", "created"])


def downgrade():
    op.drop_table("restart_batches")
