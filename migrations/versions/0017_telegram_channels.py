"""Per-client Telegram channel permissions, stored channel posts, and client names.

Clients that can post today keep posting to the existing channels and gain reading; editing,
deleting and reacting stay off until the user allows them.
"""

import json
import uuid

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017_telegram_channels"
down_revision = "0016_receipt_uploads"
branch_labels = None
depends_on = None

_LIST = "telegram_list_destinations"
_READ = "telegram_read_posts"
_SEND = "telegram_send_message"


def _timestamps():
    return [
        sa.Column(
            name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        )
        for name in ("created_at", "updated_at")
    ]


def _destination():
    return sa.Column(
        "destination_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("telegram_destinations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )


def upgrade():
    op.add_column("client_grants", sa.Column("client_name", sa.String(255), nullable=True))
    op.create_table(
        "telegram_channel_permissions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _destination(),
        sa.Column("issuer", sa.String(512), nullable=False),
        sa.Column("client_id", sa.String(255), nullable=False),
        sa.Column("read", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("send", sa.String(8), nullable=False, server_default="off"),
        sa.Column("edit", sa.String(8), nullable=False, server_default="off"),
        sa.Column("delete", sa.String(8), nullable=False, server_default="off"),
        sa.Column("react", sa.String(8), nullable=False, server_default="off"),
        *_timestamps(),
        sa.UniqueConstraint(
            "destination_id", "issuer", "client_id", name="telegram_channel_permission_client"
        ),
    )
    op.create_table(
        "telegram_posts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _destination(),
        sa.Column("message_id", sa.BigInteger(), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=False, index=True),
        sa.Column("edited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("encrypted_text", sa.LargeBinary(), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint("destination_id", "message_id", name="telegram_post_message"),
    )
    _carry_over(op.get_bind())


def _carry_over(bind) -> None:
    grants = bind.execute(
        sa.text(
            "SELECT id, user_id, issuer, client_id, tools FROM client_grants WHERE NOT revoked"
        )
    ).fetchall()
    for grant in grants:
        tools = set(grant.tools or [])
        if not tools & {_LIST, _SEND}:
            continue
        bind.execute(
            sa.text("UPDATE client_grants SET tools = CAST(:tools AS jsonb) WHERE id = :id"),
            {"tools": json.dumps(sorted(tools | {_LIST, _READ})), "id": grant.id},
        )
        if _SEND not in tools:
            continue
        ask = bind.execute(
            sa.text(
                "SELECT 1 FROM user_tool_settings "
                "WHERE user_id = :user AND tool_name = :tool AND tier = 'medium'"
            ),
            {"user": grant.user_id, "tool": _SEND},
        ).first()
        destinations = bind.execute(
            sa.text(
                "SELECT d.id FROM telegram_destinations d "
                "JOIN provider_connections c ON c.id = d.connection_id WHERE c.user_id = :user"
            ),
            {"user": grant.user_id},
        ).fetchall()
        for destination in destinations:
            bind.execute(
                sa.text(
                    "INSERT INTO telegram_channel_permissions "
                    "(id, destination_id, issuer, client_id, send) "
                    "VALUES (:id, :destination, :issuer, :client, :send)"
                ),
                {
                    "id": uuid.uuid4(),
                    "destination": destination.id,
                    "issuer": grant.issuer,
                    "client": grant.client_id,
                    "send": "ask" if ask else "direct",
                },
            )


def downgrade():
    op.drop_table("telegram_posts")
    op.drop_table("telegram_channel_permissions")
    op.drop_column("client_grants", "client_name")
