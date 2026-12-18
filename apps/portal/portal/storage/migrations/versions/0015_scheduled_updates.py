"""Owner-approved update, separate from an active sandbox operation."""

import sqlalchemy as sa
from alembic import op

revision = "0015_scheduled_updates"
down_revision = "0014_shared_app_routes"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("sandboxes", sa.Column("scheduled_update", sa.JSON(none_as_null=True)))


def downgrade():
    op.drop_column("sandboxes", "scheduled_update")
