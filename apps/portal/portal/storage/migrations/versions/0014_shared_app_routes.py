"""Reserve active and retired shared app hostnames."""

import sqlalchemy as sa
from alembic import op

revision = "0014_shared_app_routes"
down_revision = "0013_terminal_activity"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "app_routes",
        sa.Column("hostname", sa.String(253), primary_key=True),
        sa.Column("sandbox_id", sa.String(36)),
        sa.Column("slot", sa.String(40)),
        sa.UniqueConstraint("sandbox_id", "slot", name="uq_app_route_attachment"),
    )
    op.add_column(
        "object_attachments",
        sa.Column(
            "reconcile_ingress", sa.Boolean, nullable=False, server_default=sa.true()
        ),
    )


def downgrade():
    op.drop_column("object_attachments", "reconcile_ingress")
    op.drop_table("app_routes")
