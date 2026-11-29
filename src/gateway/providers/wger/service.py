"""wger connection management: validate, store and remove a user's API key."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from gateway.config import Settings
from gateway.connectors.apikey import store_api_key
from gateway.db.models import ProviderConnection
from gateway.providers.registry import ToolError
from gateway.providers.wger.client import PROVIDER, WgerClient


def get_connection(session: Session, user_id: uuid.UUID) -> ProviderConnection | None:
    return session.scalar(
        select(ProviderConnection).where(
            ProviderConnection.user_id == user_id,
            ProviderConnection.provider == PROVIDER,
            ProviderConnection.status == "active",
        )
    )


def connect_key(session: Session, user_id: uuid.UUID, api_key: str, settings: Settings) -> dict:
    """Check the key against wger, then store it encrypted. Returns non-secret details."""
    key = api_key.strip()
    try:
        profile = WgerClient(settings.wger_base_url, key).get("userprofile")
    except ToolError as exc:
        if exc.error_code == "reauth_required":
            raise ToolError("unauthorized", "wger rejected this API key.") from exc
        raise
    if not isinstance(profile, dict):
        raise ToolError("provider_error", "wger returned an invalid profile.")

    conn = store_api_key(session, user_id, PROVIDER, key)
    conn.connection_metadata = {
        "username": profile.get("username"),
        "weight_unit": profile.get("weight_unit"),
    }
    session.flush()
    return conn.connection_metadata


def disconnect(session: Session, user_id: uuid.UUID) -> bool:
    conn = get_connection(session, user_id)
    if conn is None:
        return False
    session.delete(conn)
    session.flush()
    return True
