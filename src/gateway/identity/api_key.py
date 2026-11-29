"""Static bearer key for the shared web-search mount (``/mcp/web``) only.

Web search is universal and read-only, so Open WebUI may call it with one configured key instead
of per-user OAuth. This is a deliberate, narrow exception to the OAuth-only rule: the key is
looked at only when the mount's resource is exactly ``/mcp/web``, it maps to one fixed service
identity, and ``access.policy.tool_allowed`` lets that identity use nothing but the web tools.
Never log the key or the presented bearer.
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Mapping

from gateway.config import Settings
from gateway.identity.models import AuthenticatedUser
from gateway.identity.resolver import _extract_bearer

log = logging.getLogger("gateway.identity")

WEB_RESOURCE = "/mcp/web"
MIN_KEY_LENGTH = 32
SERVICE_EXTERNAL_ID = "service:web-search-key"


def configured_key(settings: Settings) -> str | None:
    """The key, or ``None`` when unset, too short or colliding with the legacy ``wmcp_`` prefix."""
    secret = settings.web_search_mcp_api_key
    key = secret.get_secret_value().strip() if secret is not None else ""
    if not key:
        return None
    if len(key) < MIN_KEY_LENGTH or key.startswith("wmcp_"):
        log.warning(
            "WEB_SEARCH_MCP_API_KEY ignored: must be at least %d characters and not start with "
            "wmcp_",
            MIN_KEY_LENGTH,
        )
        return None
    return key


def resolve_api_key(
    headers: Mapping[str, str], settings: Settings, resource: str
) -> AuthenticatedUser | None:
    """The service identity when the bearer is the web-search key on ``/mcp/web``, else ``None``.

    ``None`` means "not this kind of credential": the caller falls through to OAuth, which
    produces the normal 401 for anything that is not a valid Clerk token.
    """
    if resource != WEB_RESOURCE:
        return None
    key = configured_key(settings)
    if key is None:
        return None
    bearer = _extract_bearer({k.lower(): v for k, v in headers.items()})
    if not bearer or not hmac.compare_digest(bearer.encode(), key.encode()):
        return None
    return AuthenticatedUser(
        external_user_id=SERVICE_EXTERNAL_ID,
        display_name="Web search API key",
        source="api_key",
        oauth_resource=f"{settings.base_url.rstrip('/')}{resource}",
    )
