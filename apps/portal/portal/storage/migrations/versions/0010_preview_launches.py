"""Allow multiple viewers to redeem independent one-use preview tickets."""

import sqlalchemy as sa
from alembic import op

revision = "0010_preview_launches"
down_revision = "0009_object_attachments"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "preview_launches",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("revision", sa.String(36), nullable=False),
        sa.Column("expires", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_preview_launches_expires", "preview_launches", ["expires"])


def downgrade():
    op.drop_table("preview_launches")
