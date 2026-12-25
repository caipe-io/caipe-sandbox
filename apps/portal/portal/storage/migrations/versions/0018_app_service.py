"""Optional native service receipts for exposed port attachments."""

import sqlalchemy as sa
from alembic import op

revision = "0018_app_service"
down_revision = "0017_restart_batches"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("object_attachments", sa.Column("app_service", sa.JSON()))


def downgrade():
    op.drop_column("object_attachments", "app_service")
