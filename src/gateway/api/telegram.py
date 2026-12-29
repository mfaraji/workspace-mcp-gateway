"""Private Telegram connector API for the on-host Open WebUI backend."""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from gateway.access.routes import request_user
from gateway.config import get_settings
from gateway.db.engine import session_scope
from gateway.db.models import ClientGrant
from gateway.identity.models import AuthenticatedUser, IdentityError
from gateway.identity.resolver import get_or_create_user
from gateway.oauth.clerk import issuer_url
from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.telegram import permissions
from gateway.providers.telegram.inbound import RETENTION_DAYS, ensure_webhook
from gateway.providers.telegram.service import (
    connect_bot,
    disconnect_bot,
    get_connection,
    list_destinations,
    remove_destination,
    verify_destination,
)

router = APIRouter(prefix="/api/telegram", tags=["telegram-integration"])


Mode = Literal["off", "direct", "ask"]


class ChannelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    read: bool
    send: Mode
    edit: Mode
    delete: Mode
    react: Mode


class PermissionsBody(BaseModel):
    client_id: str = Field(..., min_length=1, max_length=255)
    channels: dict[str, ChannelBody] = Field(..., max_length=200)


class ConnectBody(BaseModel):
    bot_token: str = Field(..., min_length=10, max_length=256)


class DestinationBody(BaseModel):
    alias: str = Field(..., min_length=2, max_length=64)
    target: str = Field(..., min_length=2, max_length=255)


def _authenticate(request: Request) -> tuple[AuthenticatedUser, uuid.UUID] | JSONResponse:
    try:
        auth = request_user(request)
    except IdentityError as exc:
        return _error("unauthorized", str(exc), 401)
    try:
        with session_scope() as session:
            user_id = get_or_create_user(session, auth).id
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)
    return auth, user_id


def _error(code: str, detail: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"error": code, "detail": detail},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def _tool_error(exc: ToolError) -> JSONResponse:
    status = {
        "invalid_input": 400,
        "unauthorized": 401,
        "not_connected": 409,
        "forbidden": 403,
        "not_found": 404,
        "conflict": 409,
        "rate_limited": 429,
        "provider_timeout": 504,
    }.get(exc.error_code, 502)
    return _error(exc.error_code, str(exc), status)


def _destination_json(item) -> dict:
    return {
        "alias": item.alias,
        "chat_id": item.chat_id,
        "title": item.title,
        "username": item.username,
        "enabled": item.enabled,
        "verified_at": item.verified_at.isoformat(),
    }


@router.get("/status")
def status(request: Request):
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    _, user_id = resolved
    try:
        with session_scope() as session:
            conn = get_connection(session, user_id)
            if conn is None:
                return JSONResponse(
                    {"connected": False, "bot": None, "destinations": []},
                    headers={"Cache-Control": "no-store"},
                )
            return JSONResponse(
                {
                    "connected": True,
                    "bot": conn.connection_metadata,
                    "destinations": [
                        _destination_json(item) for item in list_destinations(session, user_id)
                    ],
                },
                headers={"Cache-Control": "no-store"},
            )
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.put("/connection")
def put_connection(body: ConnectBody, request: Request):
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    _, user_id = resolved
    try:
        with session_scope() as session:
            bot = connect_bot(session, user_id, body.bot_token, get_settings())
            conn = get_connection(session, user_id)
            if any(d.enabled for d in list_destinations(session, user_id)):
                ensure_webhook(get_settings(), conn)
        return JSONResponse({"connected": True, "bot": bot}, headers={"Cache-Control": "no-store"})
    except ToolError as exc:
        return _tool_error(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.delete("/connection")
def delete_connection(request: Request):
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    _, user_id = resolved
    try:
        with session_scope() as session:
            disconnect_bot(session, user_id, get_settings())
        return JSONResponse({"connected": False}, headers={"Cache-Control": "no-store"})
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.post("/destinations")
def add_destination(body: DestinationBody, request: Request):
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    auth, user_id = resolved
    ctx = CallContext(
        user_id=user_id,
        external_user_id=auth.external_user_id,
        request_id=uuid.uuid4().hex,
    )
    try:
        with session_scope() as session:
            settings = get_settings()
            known = {d.chat_id for d in list_destinations(session, user_id)}
            item = verify_destination(session, ctx, body.alias, body.target, settings)
            if item.chat_id not in known:
                permissions.grant_reading_to_all(session, settings, user_id, item)
            ensure_webhook(settings, get_connection(session, user_id))
            payload = _destination_json(item)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    except IntegrityError:
        return _error("conflict", "That channel is already registered under another alias.", 409)
    except ToolError as exc:
        return _tool_error(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.post("/destinations/{alias}/verify")
def reverify_destination(alias: str, request: Request):
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    auth, user_id = resolved
    try:
        with session_scope() as session:
            items = {item.alias: item for item in list_destinations(session, user_id)}
            existing = items.get(alias.lower())
            if existing is None:
                return _error("not_found", "Telegram destination not found.", 404)
            ctx = CallContext(
                user_id=user_id,
                external_user_id=auth.external_user_id,
                request_id=uuid.uuid4().hex,
            )
            item = verify_destination(
                session, ctx, existing.alias, existing.chat_id, get_settings()
            )
            ensure_webhook(get_settings(), get_connection(session, user_id))
            payload = _destination_json(item)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    except ToolError as exc:
        return _tool_error(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.delete("/destinations/{alias}")
def delete_destination(alias: str, request: Request):
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    _, user_id = resolved
    try:
        with session_scope() as session:
            removed = remove_destination(session, user_id, alias)
        if not removed:
            return _error("not_found", "Telegram destination not found.", 404)
        return JSONResponse({"removed": True}, headers={"Cache-Control": "no-store"})
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.get("/channels")
def channels(request: Request):
    """Every channel with what each approved client may do in it (the channels screen)."""
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    _, user_id = resolved
    settings = get_settings()
    try:
        with session_scope() as session:
            conn = get_connection(session, user_id)
            if conn is None:
                return _error("not_connected", "Connect a Telegram bot first.", 409)
            destinations = list_destinations(session, user_id)
            reading = (conn.connection_metadata or {}).get("reading", "off")
            # Checked every time: the webhook, BASE_URL or the secret may have changed since.
            if any(d.enabled for d in destinations):
                reading = ensure_webhook(settings, conn)
            clients = []
            for grant in session.scalars(
                select(ClientGrant).where(
                    ClientGrant.user_id == user_id,
                    ClientGrant.issuer == issuer_url(settings),
                    ClientGrant.revoked.is_(False),
                )
            ):
                allowed = permissions.permissions_for_client(
                    session, settings, grant.client_id, destinations
                )
                reads = permissions.READ_TOOL in (grant.tools or [])
                clients.append(
                    {
                        "client_id": grant.client_id,
                        "name": grant.client_name or grant.client_id,
                        "channels": {
                            d.alias: {
                                **allowed[d.id].as_dict(),
                                # Without the tool the client cannot read, whatever the row.
                                "read": allowed[d.id].read and reads,
                            }
                            for d in destinations
                        },
                    }
                )
            body = {
                "csrf": request.session.get("csrf"),
                "bot": conn.connection_metadata,
                "reading": reading,
                "retention_days": RETENTION_DAYS,
                "destinations": [_destination_json(d) for d in destinations],
                "clients": clients,
            }
        return JSONResponse(body, headers={"Cache-Control": "no-store"})
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.put("/permissions")
def put_permissions(body: PermissionsBody, request: Request):
    resolved = _authenticate(request)
    if isinstance(resolved, JSONResponse):
        return resolved
    _, user_id = resolved
    settings = get_settings()
    try:
        with session_scope() as session:
            grant = session.scalar(
                select(ClientGrant)
                .where(
                    ClientGrant.user_id == user_id,
                    ClientGrant.issuer == issuer_url(settings),
                    ClientGrant.client_id == body.client_id,
                    ClientGrant.revoked.is_(False),
                )
                .with_for_update()
            )
            if grant is None:
                return _error("not_found", "Approve this client before setting channels.", 404)
            permissions.save(
                session,
                settings,
                user_id,
                grant,
                {
                    alias: permissions.ChannelPermission(**item.model_dump())
                    for alias, item in body.channels.items()
                },
            )
        return JSONResponse({"saved": True}, headers={"Cache-Control": "no-store"})
    except ToolError as exc:
        return _tool_error(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)
