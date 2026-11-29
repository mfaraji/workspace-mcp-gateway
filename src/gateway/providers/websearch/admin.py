"""Admin operations on the shared token pool (called by the private /api/web-search routes).

Secrets never leave this module: listings carry nicknames, state and usage only.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from gateway.config import Settings
from gateway.crypto.tokens import get_cipher
from gateway.db.engine import session_scope
from gateway.db.models import WebSearchToken
from gateway.providers.registry import ToolError
from gateway.providers.websearch.adapters.base import FailureKind, ProviderFailure, TokenFailure
from gateway.providers.websearch.pool import month_key, utcnow
from gateway.providers.websearch.router import WebSearchRouter
from gateway.providers.websearch.store import WORKING
from gateway.providers.websearch.tokens import (
    NICKNAME_RE,
    PROVIDERS,
    PoolToken,
    load_tokens,
)


def list_tokens(settings: Settings, router: WebSearchRouter) -> list[dict]:
    now = utcnow()
    tokens = load_tokens(settings)
    rows = []
    for provider in PROVIDERS:
        states = router.pool.store.states(provider)
        usage = router.pool.store.usage(provider, month_key(now))
        for token in (t for t in tokens if t.provider == provider):
            state = states.get(token.nickname)
            status, until, reason = WORKING, None, ""
            if state is not None and state.fingerprint == token.fingerprint:
                expired = state.until is not None and state.until <= now
                if state.status != WORKING and not expired:
                    status, until, reason = state.status, state.until, state.reason
            spent = usage.get(token.nickname)
            rows.append(
                {
                    "provider": provider,
                    "nickname": token.nickname,
                    "source": token.source,
                    "backup": token.backup,
                    "status": status,
                    "until": _iso(until),
                    "reason": reason,
                    "used": round(spent.used, 4) if spent else 0,
                    "requests": spent.requests if spent else 0,
                    "limit": token.monthly_limit or None,
                    "unit": router.adapters[provider].unit,
                }
            )
    return rows


def add_token(
    settings: Settings,
    router: WebSearchRouter,
    user_id: uuid.UUID,
    provider: str,
    nickname: str,
    secret: str,
) -> None:
    if provider not in PROVIDERS:
        raise ToolError("invalid_input", f"provider must be one of {', '.join(PROVIDERS)}.")
    if not NICKNAME_RE.match(nickname):
        raise ToolError(
            "invalid_input",
            "Nickname: 2-64 characters; lowercase letters, digits, '-' or '_'; "
            "starting with a letter.",
        )
    if any(t.key == (provider, nickname) for t in load_tokens(settings)):
        raise ToolError("duplicate", f"A {provider} token named {nickname} already exists.")
    try:
        router.adapters[provider].check(secret)
    except TokenFailure as failure:
        if failure.kind is FailureKind.INVALID:
            raise ToolError("invalid_input", f"{provider} rejected this token.") from None
    except ProviderFailure:
        pass  # could not verify; judged on first use
    try:
        with session_scope() as session:
            session.add(
                WebSearchToken(
                    provider=provider,
                    nickname=nickname,
                    encrypted_token=get_cipher().encrypt(secret),
                    created_by_user_id=user_id,
                )
            )
    except IntegrityError:
        raise ToolError(
            "duplicate", f"A {provider} token named {nickname} already exists."
        ) from None


def _find(settings: Settings, provider: str, nickname: str) -> PoolToken:
    token = next((t for t in load_tokens(settings) if t.key == (provider, nickname)), None)
    if token is None:
        raise ToolError("not_found", "No such token.")
    return token


def delete_token(settings: Settings, router: WebSearchRouter, provider: str, nickname: str) -> None:
    token = _find(settings, provider, nickname)
    if token.source != "ui":
        raise ToolError(
            "conflict", "This token comes from the environment; remove it there and restart."
        )
    with session_scope() as session:
        session.execute(
            delete(WebSearchToken).where(
                WebSearchToken.provider == provider, WebSearchToken.nickname == nickname
            )
        )
    router.pool.store.forget(provider, nickname)


def reset_token(settings: Settings, router: WebSearchRouter, provider: str, nickname: str) -> None:
    router.pool.reset(_find(settings, provider, nickname))


def ui_token_count() -> int:
    with session_scope() as session:
        return len(session.scalars(select(WebSearchToken.id)).all())


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None
