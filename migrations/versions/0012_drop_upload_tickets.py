"""Drop used_upload_tickets: receipts are only uploaded inline now."""

import sqlalchemy as sa
from alembic import op

revision = "0012_drop_upload_tickets"
down_revision = "0011_retire_txn_listing"
branch_labels = None
depends_on = None


def upgrade():
    op.drop_table("used_upload_tickets")


def downgrade():
    op.create_table(
        "used_upload_tickets",
        sa.Column("jti", sa.String(64), primary_key=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_used_upload_tickets_expires_at", "used_upload_tickets", ["expires_at"])
