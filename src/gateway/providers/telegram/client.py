"""HTTP client for the Telegram Bot API.

Each user authenticates with their own bot token from @BotFather, stored the
same way an OAuth access token is for Google — see
:class:`~gateway.connectors.upstream.ApiKeyStrategy` and ``TELEGRAM_API_KEY``.
"""

from __future__ import annotations

from typing import Any

import httpx

from gateway.config import Settings
from gateway.connectors.upstream import ApiKeyStrategy
from gateway.providers.registry import ToolError

PROVIDER = "telegram"
TELEGRAM_UI = "ui://telegram/send"
UI_NOTE = (
    "Shows an interactive composer in the chat (destination picker, message box, explicit "
    "send confirmation): do not repeat its contents in text; wait for the user to send."
)
TELEGRAM_API_BASE = "https://api.telegram.org"

_STATUS_ERROR_CODES = {
    400: "invalid_input",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    429: "rate_limited",
}

_UNCONFIRMED = "Telegram did not confirm whether the request was delivered."
# Raised before the request leaves the gateway, so nothing can have been posted.
_NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
)

TELEGRAM_API_KEY = ApiKeyStrategy(
    upstream_provider=PROVIDER,
    display_name="Telegram",
    set_key_tool="Telegram settings",
)


class TelegramProviderError(ToolError):
    """A sanitized Telegram failure with delivery-certainty information."""

    def __init__(self, error_code: str, message: str, *, delivery_unknown: bool = False) -> None:
        super().__init__(error_code, message)
        self.delivery_unknown = delivery_unknown


def telegram_request(
    settings: Settings,
    bot_token: str,
    method: str,
    *,
    json: dict[str, Any] | None = None,
) -> Any:
    """Call the Telegram Bot API and return the decoded JSON body.

    Raises ``gateway.providers.registry.ToolError`` on transport failures or
    non-2xx / ``ok: false`` responses. ``delivery_unknown`` is set whenever Telegram may have
    acted on the request: only a failed connection or a clear refusal means it did not.
    """
    url = f"{TELEGRAM_API_BASE}/bot{bot_token}/{method}"
    try:
        response = httpx.post(url, json=json, timeout=30.0)
    except _NOT_SENT as exc:
        raise TelegramProviderError(
            "provider_error", "Telegram is temporarily unavailable."
        ) from exc
    except httpx.HTTPError as exc:
        code = "provider_timeout" if isinstance(exc, httpx.TimeoutException) else "provider_error"
        raise TelegramProviderError(code, _UNCONFIRMED, delivery_unknown=True) from exc

    if response.status_code >= 500:
        raise TelegramProviderError(
            "provider_error", f"{_UNCONFIRMED} ({response.status_code})", delivery_unknown=True
        )
    if response.status_code >= 400:
        detail = response.text[:500] if response.text else str(response.status_code)
        raise TelegramProviderError(
            _STATUS_ERROR_CODES.get(response.status_code, "provider_error"),
            f"telegram request failed ({response.status_code}): {detail}",
        )

    try:
        body = response.json()
    except ValueError as exc:
        raise TelegramProviderError("provider_error", _UNCONFIRMED, delivery_unknown=True) from exc
    if not isinstance(body, dict):
        raise TelegramProviderError("provider_error", _UNCONFIRMED, delivery_unknown=True)
    if body.get("ok") is False:
        description = str(body.get("description", "unknown error"))[:500]
        raise TelegramProviderError("provider_error", f"telegram API error: {description}")

    return body
