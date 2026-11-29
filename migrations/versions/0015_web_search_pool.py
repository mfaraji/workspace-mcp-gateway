"""Web search token pool: UI tokens, token health, monthly usage, daily report marker."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015_web_search_pool"
down_revision = "0014_refit_fitness_grants"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "web_search_tokens",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("nickname", sa.String(64), nullable=False),
        sa.Column("encrypted_token", sa.LargeBinary(), nullable=False),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("provider", "nickname", name="web_search_token_name"),
    )
    op.create_table(
        "web_search_token_state",
        sa.Column("provider", sa.String(16), primary_key=True),
        sa.Column("nickname", sa.String(64), primary_key=True),
        sa.Column("fingerprint", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(64), nullable=False, server_default=""),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_table(
        "web_search_usage",
        sa.Column("provider", sa.String(16), primary_key=True),
        sa.Column("nickname", sa.String(64), primary_key=True),
        sa.Column("month", sa.String(7), primary_key=True),
        sa.Column("used", sa.Numeric(14, 4), nullable=False, server_default="0"),
        sa.Column("requests", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "web_search_report_days",
        sa.Column("day", sa.String(10), primary_key=True),
    )


def downgrade():
    op.drop_table("web_search_report_days")
    op.drop_table("web_search_usage")
    op.drop_table("web_search_token_state")
    op.drop_table("web_search_tokens")
