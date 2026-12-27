"""SQLAlchemy ORM models for the gateway data store.

Tables mirror the spec data model: users, provider connections, encrypted
provider tokens, and a tool audit log. Tokens are stored as ciphertext bytes;
see :mod:`gateway.crypto.tokens`.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    Numeric,
    String,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from gateway.db.base import Base


def _uuid() -> uuid.UUID:
    return uuid.uuid4()


class TimestampMixin:
    """created_at / updated_at columns managed by the database."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class User(Base, TimestampMixin):
    """An Open WebUI user, keyed by their external (Open WebUI) identity."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    external_user_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)

    connections: Mapped[list[ProviderConnection]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    client_tokens: Mapped[list[ClientToken]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class ProviderConnection(Base, TimestampMixin):
    """A user's connection to one provider account (e.g. one Google account)."""

    __tablename__ = "provider_connections"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "provider", "product", "provider_account_id", name="provider_account"
        ),
        Index(
            "uq_provider_connection_default",
            "user_id",
            "provider",
            "product",
            unique=True,
            postgresql_where=text("is_default AND status = 'active'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[str] = mapped_column(String(64))
    # Google: which product ("calendar", "drive", "tasks", "gmail") this account serves.
    # Empty for providers without per-product connections (Telegram, API-key connectors).
    product: Mapped[str] = mapped_column(String(32), default="", server_default="")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    provider_account_id: Mapped[str] = mapped_column(String(255))
    provider_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list)
    connection_metadata: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="active")
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="connections")
    token: Mapped[ProviderToken | None] = relationship(
        back_populates="connection", uselist=False, cascade="all, delete-orphan"
    )
    telegram_destinations: Mapped[list[TelegramDestination]] = relationship(
        back_populates="connection", cascade="all, delete-orphan"
    )


class ProviderToken(Base, TimestampMixin):
    """Encrypted OAuth tokens for a single provider connection (1:1)."""

    __tablename__ = "provider_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("provider_connections.id", ondelete="CASCADE"),
        unique=True,
    )
    encrypted_access_token: Mapped[bytes] = mapped_column(LargeBinary)
    encrypted_refresh_token: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    connection: Mapped[ProviderConnection] = relationship(back_populates="token")


class ClientToken(Base, TimestampMixin):
    """A static bearer token authenticating one user from a native MCP client.

    Used by clients (Cursor, Claude Desktop) that can't ride the on-host Open
    WebUI header path. Only the SHA-256 hash of the token is stored; the plaintext
    is shown once at creation. Revoke by setting ``revoked_at``.
    """

    __tablename__ = "client_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(128))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    token_prefix: Mapped[str] = mapped_column(String(16))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped[User] = relationship(back_populates="client_tokens")


class OAuthIdentityLink(Base, TimestampMixin):
    """A verified OAuth subject bound to an existing Open WebUI user."""

    __tablename__ = "oauth_identity_links"
    __table_args__ = (
        UniqueConstraint("issuer", "subject", name="oauth_identity_subject"),
        UniqueConstraint("user_id", "issuer", name="oauth_identity_user_issuer"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    issuer: Mapped[str] = mapped_column(String(512))
    subject: Mapped[str] = mapped_column(String(255))
    user: Mapped[User] = relationship()


class OAuthLinkIntent(Base):
    """Short-lived, single-use account-link flow state; no tokens are stored."""

    __tablename__ = "oauth_link_intents"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    state_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    code_verifier: Mapped[str] = mapped_column(String(128))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    user: Mapped[User] = relationship()


class TelegramDestination(Base, TimestampMixin):
    """A channel that one user's connected Telegram bot may publish to."""

    __tablename__ = "telegram_destinations"
    __table_args__ = (
        UniqueConstraint("connection_id", "alias", name="telegram_destination_alias"),
        UniqueConstraint("connection_id", "chat_id", name="telegram_destination_chat"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    connection_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("provider_connections.id", ondelete="CASCADE"),
        index=True,
    )
    alias: Mapped[str] = mapped_column(String(64))
    chat_id: Mapped[str] = mapped_column(String(64))
    title: Mapped[str] = mapped_column(String(255))
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    verified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    connection: Mapped[ProviderConnection] = relationship(back_populates="telegram_destinations")
    deliveries: Mapped[list[TelegramDelivery]] = relationship(
        back_populates="destination", cascade="all, delete-orphan"
    )


class TelegramDelivery(Base, TimestampMixin):
    """Idempotency and outcome ledger for Telegram channel publications."""

    __tablename__ = "telegram_deliveries"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    destination_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("telegram_destinations.id", ondelete="CASCADE"),
        index=True,
    )
    execution_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(32))
    telegram_message_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)

    destination: Mapped[TelegramDestination] = relationship(back_populates="deliveries")


class TelegramChannelPermission(Base, TimestampMixin):
    """What one OAuth client may do in one channel. No row means read only."""

    __tablename__ = "telegram_channel_permissions"
    __table_args__ = (
        UniqueConstraint(
            "destination_id", "issuer", "client_id", name="telegram_channel_permission_client"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    destination_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("telegram_destinations.id", ondelete="CASCADE"),
        index=True,
    )
    issuer: Mapped[str] = mapped_column(String(512))
    client_id: Mapped[str] = mapped_column(String(255))
    read: Mapped[bool] = mapped_column(Boolean, default=True)
    # "off", "direct" or "ask" (the model asks the user in chat first).
    send: Mapped[str] = mapped_column(String(8), default="off")
    edit: Mapped[str] = mapped_column(String(8), default="off")
    delete: Mapped[str] = mapped_column(String(8), default="off")
    react: Mapped[str] = mapped_column(String(8), default="off")


class TelegramPost(Base, TimestampMixin):
    """A channel post the bot was told about, encrypted and kept for 30 days."""

    __tablename__ = "telegram_posts"
    __table_args__ = (
        UniqueConstraint("destination_id", "message_id", name="telegram_post_message"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    destination_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("telegram_destinations.id", ondelete="CASCADE"),
        index=True,
    )
    message_id: Mapped[int] = mapped_column(BigInteger)
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    encrypted_text: Mapped[bytes] = mapped_column(LargeBinary)


class ClientGrant(Base, TimestampMixin):
    """Explicit tool allowlist for one user's OAuth application."""

    __tablename__ = "client_grants"
    __table_args__ = (UniqueConstraint("user_id", "issuer", "client_id"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    issuer: Mapped[str] = mapped_column(String(512))
    client_id: Mapped[str] = mapped_column(String(255))
    tools: Mapped[list[str]] = mapped_column(JSONB().with_variant(JSON(), "sqlite"), default=list)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)
    # The application's own name as its OAuth registration gives it ("Claude"), for pages.
    client_name: Mapped[str | None] = mapped_column(String(255), nullable=True)


class UserToolSetting(Base, TimestampMixin):
    """A user's risk-tier override for one mutating tool (applies to every OAuth client)."""

    __tablename__ = "user_tool_settings"
    __table_args__ = (UniqueConstraint("user_id", "tool_name", name="user_tool_setting"),)
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    tool_name: Mapped[str] = mapped_column(String(128))
    tier: Mapped[str] = mapped_column(String(16))


class GmailAgentDraft(Base, TimestampMixin):
    """A Gmail draft created through the gateway; only these may be edited/deleted."""

    __tablename__ = "gmail_agent_drafts"
    __table_args__ = (UniqueConstraint("user_id", "draft_id", name="gmail_agent_draft"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    google_account_id: Mapped[str] = mapped_column(String(255))
    draft_id: Mapped[str] = mapped_column(String(255))
    thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True)


class StagedFile(Base):
    """A short-lived, encrypted file handed between tools without passing through the model.

    ``content`` is the Fernet-encrypted, base64-encoded file. Rows are single-use and
    expire quickly; only the owning user may take one.
    """

    __tablename__ = "staged_files"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(127))
    size: Mapped[int] = mapped_column()
    sha256: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(32))
    content: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ReceiptUpload(Base):
    """A pending out-of-band receipt upload (``PUT /uploads/<id>``), bound to one expense.

    ``content`` stays null until the bytes arrive, then holds the Fernet-encrypted,
    base64-encoded file. ``status``: pending -> receiving -> uploaded. Rows are
    deleted when completed and purged after ``expires_at``.
    """

    __tablename__ = "receipt_uploads"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[str] = mapped_column(String(128))
    expense_id: Mapped[str] = mapped_column(String(128))
    filename: Mapped[str] = mapped_column(String(255))
    mime_type: Mapped[str] = mapped_column(String(127))
    size: Mapped[int] = mapped_column()
    sha256: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending")
    content: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class WebSearchToken(Base):
    """A web-search API token added by an admin on /connections (Fernet-encrypted)."""

    __tablename__ = "web_search_tokens"
    __table_args__ = (UniqueConstraint("provider", "nickname", name="web_search_token_name"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(16))
    nickname: Mapped[str] = mapped_column(String(64))
    encrypted_token: Mapped[bytes] = mapped_column(LargeBinary)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WebSearchTokenState(Base):
    """Health of one pool token (env or UI), keyed by provider + nickname."""

    __tablename__ = "web_search_token_state"

    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    nickname: Mapped[str] = mapped_column(String(64), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reason: Mapped[str] = mapped_column(String(64), default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class WebSearchUsage(Base):
    """Successful spend per token per calendar month (UTC); ``month`` is ``YYYY-MM``."""

    __tablename__ = "web_search_usage"

    provider: Mapped[str] = mapped_column(String(16), primary_key=True)
    nickname: Mapped[str] = mapped_column(String(64), primary_key=True)
    month: Mapped[str] = mapped_column(String(7), primary_key=True)
    used: Mapped[float] = mapped_column(Numeric(14, 4), default=0)
    requests: Mapped[int] = mapped_column(default=0)


class WebSearchReportDay(Base):
    """One row per day the usage report was logged (dedupes restarts)."""

    __tablename__ = "web_search_report_days"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
