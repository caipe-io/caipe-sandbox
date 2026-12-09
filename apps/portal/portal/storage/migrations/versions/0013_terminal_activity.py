"""Store a short-lived terminal count snapshot per portal pod."""

import sqlalchemy as sa
from alembic import op

revision = "0013_terminal_activity"
down_revision = "0012_mcp_executions"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "terminal_activity",
        sa.Column("replica", sa.String(64), primary_key=True),
        sa.Column("observed", sa.BigInteger, nullable=False),
        sa.Column("counts", sa.JSON, nullable=False),
    )


def downgrade():
    op.drop_table("terminal_activity")
