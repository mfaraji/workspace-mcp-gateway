"""Private wger connector API: the browser connections page stores the user's API key here.

The key is never accepted or returned by a model-visible tool. Same session + CSRF rules as
the Telegram routes.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from gateway.access.routes import request_user
from gateway.config import get_settings
from gateway.db.engine import session_scope
from gateway.identity.models import IdentityError
from gateway.identity.resolver import get_or_create_user
from gateway.providers.registry import ToolError
from gateway.providers.wger.service import connect_key, disconnect, get_connection

router = APIRouter(prefix="/api/wger", tags=["wger-integration"])

_NO_STORE = {"Cache-Control": "no-store"}


class ConnectBody(BaseModel):
    api_key: str = Field(..., min_length=10, max_length=256)


def _error(code: str, detail: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status, headers=_NO_STORE)


def _tool_error(exc: ToolError) -> JSONResponse:
    status = {
        "invalid_input": 400,
        "unauthorized": 401,
        "reauth_required": 401,
        "not_connected": 409,
        "forbidden": 403,
        "not_found": 404,
        "rate_limited": 429,
        "provider_timeout": 504,
    }.get(exc.error_code, 502)
    return _error(exc.error_code, str(exc), status)


def _authenticate(request: Request) -> uuid.UUID | JSONResponse:
    try:
        auth = request_user(request)
    except IdentityError as exc:
        return _error("unauthorized", str(exc), 401)
    try:
        with session_scope() as session:
            return get_or_create_user(session, auth).id
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.get("/status")
def status(request: Request):
    user_id = _authenticate(request)
    if isinstance(user_id, JSONResponse):
        return user_id
    try:
        with session_scope() as session:
            conn = get_connection(session, user_id)
            return JSONResponse(
                {
                    "connected": conn is not None,
                    "account": conn.connection_metadata if conn else None,
                },
                headers=_NO_STORE,
            )
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.put("/connection")
def put_connection(body: ConnectBody, request: Request):
    user_id = _authenticate(request)
    if isinstance(user_id, JSONResponse):
        return user_id
    try:
        with session_scope() as session:
            account = connect_key(session, user_id, body.api_key, get_settings())
        return JSONResponse({"connected": True, "account": account}, headers=_NO_STORE)
    except ToolError as exc:
        return _tool_error(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


@router.delete("/connection")
def delete_connection(request: Request):
    user_id = _authenticate(request)
    if isinstance(user_id, JSONResponse):
        return user_id
    try:
        with session_scope() as session:
            disconnect(session, user_id)
        return JSONResponse({"connected": False}, headers=_NO_STORE)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)
