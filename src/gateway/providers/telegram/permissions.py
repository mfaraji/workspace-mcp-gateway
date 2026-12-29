"""What each OAuth client may do in each channel, set by the user in the browser.

A channel has five permissions per client. Reading is on or off; sending, editing, deleting
and reacting are ``off``, ``direct`` or ``ask`` (the model asks the user in chat first). A
client with no stored row may only read. These rows narrow the client's tool grant: the
browser save keeps the grant's Telegram tools in step with them.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from gateway.config import Settings, get_settings
from gateway.db.models import (
    ClientGrant,
    TelegramChannelPermission,
    TelegramDestination,
)
from gateway.oauth.clerk import issuer_url
from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.telegram.service import get_connection, list_destinations

ACTIONS = ("send", "edit", "delete", "react")
MODES = ("off", "direct", "ask")
LIST_TOOL = "telegram_list_destinations"
READ_TOOL = "telegram_read_posts"
ACTION_TOOLS = {
    "send": "telegram_send_message",
    "edit": "telegram_edit_message",
    "delete": "telegram_delete_message",
    "react": "telegram_react",
}
TELEGRAM_TOOLS = (LIST_TOOL, READ_TOOL, *ACTION_TOOLS.values())


@dataclass(frozen=True)
class ChannelPermission:
    read: bool = True
    send: str = "off"
    edit: str = "off"
    delete: str = "off"
    react: str = "off"

    def as_dict(self) -> dict:
        return asdict(self)


def _from_row(row: TelegramChannelPermission | None) -> ChannelPermission:
    if row is None:
        return ChannelPermission()
    return ChannelPermission(row.read, row.send, row.edit, row.delete, row.react)


def rows_for_client(
    session: Session, settings: Settings, client_id: str, destination_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, TelegramChannelPermission]:
    ids = list(destination_ids)
    if not ids:
        return {}
    rows = session.scalars(
        select(TelegramChannelPermission).where(
            TelegramChannelPermission.destination_id.in_(ids),
            TelegramChannelPermission.issuer == issuer_url(settings),
            TelegramChannelPermission.client_id == client_id,
        )
    )
    return {row.destination_id: row for row in rows}


def permissions_for_client(
    session: Session, settings: Settings, client_id: str, destinations: list[TelegramDestination]
) -> dict[uuid.UUID, ChannelPermission]:
    rows = rows_for_client(session, settings, client_id, (d.id for d in destinations))
    return {d.id: _from_row(rows.get(d.id)) for d in destinations}


def find_destination(session: Session, ctx: CallContext, alias: str) -> TelegramDestination:
    """The caller's own enabled channel with this alias."""
    conn = get_connection(session, ctx.user_id)
    if conn is None:
        raise ToolError("not_connected", "Connect Telegram in Settings first.")
    destination = session.scalar(
        select(TelegramDestination).where(
            TelegramDestination.connection_id == conn.id,
            TelegramDestination.alias == alias.strip().lower(),
            TelegramDestination.enabled.is_(True),
        )
    )
    if destination is None:
        raise ToolError("forbidden", "Telegram destination is not verified or enabled.")
    return destination


def channel_permission(
    session: Session, ctx: CallContext, destination: TelegramDestination
) -> ChannelPermission:
    if not ctx.oauth_client_id:
        raise ToolError("permission_denied", "OAuth authentication is required")
    return permissions_for_client(
        session, get_settings(), ctx.oauth_client_id, [destination]
    )[destination.id]


def require(
    session: Session, ctx: CallContext, alias: str, action: str
) -> tuple[TelegramDestination, str]:
    """The channel and mode for one action, or ``forbidden`` when the user has not allowed it."""
    destination = find_destination(session, ctx, alias)
    permission = channel_permission(session, ctx, destination)
    mode = getattr(permission, action)
    if mode in (False, "off"):
        raise ToolError(
            "forbidden",
            f"This client may not {action} in {destination.alias}. The user can allow it under "
            "Connections, Telegram channels.",
        )
    return destination, "direct" if mode is True else mode


def sync_grant(session: Session, settings: Settings, user_id: uuid.UUID, grant: ClientGrant):
    """Make the grant's Telegram tools match what the client may do in any channel."""
    destinations = list_destinations(session, user_id)
    allowed = permissions_for_client(session, settings, grant.client_id, destinations).values()
    tools: set[str] = set()
    for permission in allowed:
        if permission.read:
            tools.add(READ_TOOL)
        tools.update(ACTION_TOOLS[a] for a in ACTIONS if getattr(permission, a) != "off")
    if tools:
        tools.add(LIST_TOOL)
    grant.tools = sorted((set(grant.tools or []) - set(TELEGRAM_TOOLS)) | tools)


def _keep_reading_off(
    session: Session,
    settings: Settings,
    grant: ClientGrant,
    destinations: Iterable[TelegramDestination],
) -> None:
    """Store "no reading" for channels a client without the read tool could not read.

    A missing row means reading is allowed, so giving the client the tool for one channel would
    otherwise open these too, although the channels screen shows them as off.
    """
    if READ_TOOL in (grant.tools or []):
        return
    destinations = list(destinations)
    rows = rows_for_client(session, settings, grant.client_id, (d.id for d in destinations))
    for destination in destinations:
        row = rows.get(destination.id)
        if row is None:
            row = TelegramChannelPermission(
                destination_id=destination.id,
                issuer=issuer_url(settings),
                client_id=grant.client_id,
            )
            session.add(row)
        row.read = False
    session.flush()


def save(
    session: Session,
    settings: Settings,
    user_id: uuid.UUID,
    grant: ClientGrant,
    changes: dict[str, ChannelPermission],
) -> None:
    """Store the permissions of the named channels for one client, then update its grant."""
    destinations = {d.alias: d for d in list_destinations(session, user_id)}
    unknown = set(changes) - set(destinations)
    if unknown:
        raise ToolError("not_found", "Telegram destination not found.")
    _keep_reading_off(
        session, settings, grant, (d for a, d in destinations.items() if a not in changes)
    )
    rows = rows_for_client(
        session, settings, grant.client_id, (d.id for d in destinations.values())
    )
    for alias, permission in changes.items():
        destination = destinations[alias]
        row = rows.get(destination.id)
        if row is None:
            row = TelegramChannelPermission(
                destination_id=destination.id,
                issuer=issuer_url(settings),
                client_id=grant.client_id,
            )
            session.add(row)
        for field, value in permission.as_dict().items():
            setattr(row, field, value)
    session.flush()
    sync_grant(session, settings, user_id, grant)


def grant_reading_to_all(
    session: Session, settings: Settings, user_id: uuid.UUID, added: TelegramDestination
) -> None:
    """A newly added channel is read only for every client the user has approved."""
    others = [d for d in list_destinations(session, user_id) if d.id != added.id]
    grants = session.scalars(
        select(ClientGrant).where(
            ClientGrant.user_id == user_id,
            ClientGrant.issuer == issuer_url(settings),
            ClientGrant.revoked.is_(False),
        )
    )
    for grant in grants:
        _keep_reading_off(session, settings, grant, others)
        grant.tools = sorted(set(grant.tools or []) | {LIST_TOOL, READ_TOOL})


def forget_client(
    session: Session, settings: Settings, user_id: uuid.UUID, client_id: str
) -> None:
    """Drop a removed client's channel settings, so reconnecting starts read only again."""
    ids = [d.id for d in list_destinations(session, user_id)]
    if ids:
        session.execute(
            delete(TelegramChannelPermission).where(
                TelegramChannelPermission.destination_id.in_(ids),
                TelegramChannelPermission.issuer == issuer_url(settings),
                TelegramChannelPermission.client_id == client_id,
            )
        )
