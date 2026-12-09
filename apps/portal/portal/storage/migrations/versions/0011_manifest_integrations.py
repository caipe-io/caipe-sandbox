"""Make the sandbox manifest authoritative for port and MCP intent."""

import sqlalchemy as sa
from alembic import op

revision = "0011_manifest_integrations"
down_revision = "0010_preview_launches"
branch_labels = None
depends_on = None


def upgrade():
    # Keep ownership receipts and wake cleanup for retired preview routes.
    op.execute(
        "UPDATE object_attachments SET next_check = NULL WHERE integration = 'exposedPorts'"
    )
    op.add_column(
        "object_attachments",
        sa.Column(
            "deferred_by_policy", sa.Boolean, nullable=False, server_default=sa.false()
        ),
    )
    op.drop_column("object_attachments", "desired")
    op.drop_column("sandboxes", "mcp")


def downgrade():
    raise RuntimeError(
        "Restore a compatible metadata backup before downgrading manifest integration intent"
    )
