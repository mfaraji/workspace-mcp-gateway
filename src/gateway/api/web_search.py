"""Private admin API for the shared web-search token pool (used by the /connections page).

Same session + CSRF rules as the wger and Telegram routes, plus an admin check. A token is
accepted once and never returned: listings carry nicknames, state and usage only.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.exc import SQLAlchemyError

from gateway.access.admin import is_admin
from gateway.access.routes import request_user
from gateway.config import get_settings
from gateway.db.engine import session_scope
from gateway.identity.models import IdentityError
from gateway.identity.resolver import get_or_create_user
from gateway.providers.registry import ToolError
from gateway.providers.websearch import admin
from gateway.providers.websearch.router import get_router

router = APIRouter(prefix="/api/web-search", tags=["web-search-admin"])

_NO_STORE = {"Cache-Control": "no-store"}
_STATUS = {
    "invalid_input": 400,
    "forbidden": 403,
    "not_found": 404,
    "duplicate": 409,
    "conflict": 409,
}


class AddBody(BaseModel):
    provider: str = Field(..., max_length=16)
    nickname: str = Field(..., min_length=2, max_length=64)
    token: str = Field(..., min_length=10, max_length=512)


def _error(code: str, detail: str, status: int) -> JSONResponse:
    return JSONResponse({"error": code, "detail": detail}, status_code=status, headers=_NO_STORE)


def _admin_user(request: Request):
    """The admin's user id, or the error response to send."""
    try:
        auth = request_user(request)
    except IdentityError as exc:
        return _error("unauthorized", str(exc), 401)
    settings = get_settings()
    if not is_admin(auth, settings):
        return _error("forbidden", "Only gateway administrators can manage web search tokens.", 403)
    try:
        with session_scope() as session:
            return get_or_create_user(session, auth).id
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)


def _failure(exc: ToolError) -> JSONResponse:
    return _error(exc.error_code, str(exc), _STATUS.get(exc.error_code, 502))


@router.get("/tokens")
def list_tokens(request: Request):
    user_id = _admin_user(request)
    if isinstance(user_id, JSONResponse):
        return user_id
    try:
        tokens = admin.list_tokens(get_settings(), get_router())
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)
    return JSONResponse({"tokens": tokens}, headers=_NO_STORE)


@router.post("/tokens", status_code=201)
def add_token(body: AddBody, request: Request):
    user_id = _admin_user(request)
    if isinstance(user_id, JSONResponse):
        return user_id
    try:
        admin.add_token(
            get_settings(),
            get_router(),
            user_id,
            body.provider.strip().lower(),
            body.nickname.strip().lower(),
            body.token.strip(),
        )
    except ToolError as exc:
        return _failure(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)
    return JSONResponse({"added": True}, status_code=201, headers=_NO_STORE)


@router.delete("/tokens/{provider}/{nickname}")
def delete_token(provider: str, nickname: str, request: Request):
    user_id = _admin_user(request)
    if isinstance(user_id, JSONResponse):
        return user_id
    try:
        admin.delete_token(get_settings(), get_router(), provider, nickname)
    except ToolError as exc:
        return _failure(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)
    return JSONResponse({"deleted": True}, headers=_NO_STORE)


@router.post("/tokens/{provider}/{nickname}/reset")
def reset_token(provider: str, nickname: str, request: Request):
    user_id = _admin_user(request)
    if isinstance(user_id, JSONResponse):
        return user_id
    try:
        admin.reset_token(get_settings(), get_router(), provider, nickname)
    except ToolError as exc:
        return _failure(exc)
    except SQLAlchemyError:
        return _error("internal_error", "Backing store unavailable.", 503)
    return JSONResponse({"reset": True}, headers=_NO_STORE)
