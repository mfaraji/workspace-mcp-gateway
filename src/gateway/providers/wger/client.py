"""HTTP client for a wger instance's REST API (``/api/v2``).

Each user authenticates with their own wger API key (wger: Settings -> API key), stored
the same way an OAuth access token is — see
:class:`~gateway.connectors.upstream.ApiKeyStrategy` and ``WGER_API_KEY``. The base URL is
deployment-wide (``WGER_BASE_URL``). The key is sent as ``Authorization: Token <key>`` and
never appears in an error, a log line or a tool result.
"""

from __future__ import annotations

import functools
from collections.abc import Mapping
from datetime import date, datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session

from gateway.config import Settings, get_settings
from gateway.connectors.upstream import ApiKeyStrategy
from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError

PROVIDER = "wger"
TIMEOUT_SECONDS = 20.0
# wger caps a page at 999 rows (its limit/offset paginator).
MAX_PAGE = 999

WGER_API_KEY = ApiKeyStrategy(
    upstream_provider=PROVIDER,
    display_name="wger",
    set_key_tool="the Connections page (paste your wger API key)",
)

_STATUS_ERROR_CODES = {
    400: "invalid_input",
    401: "reauth_required",
    403: "forbidden",
    404: "not_found",
    429: "rate_limited",
}


@functools.lru_cache(maxsize=1)
def _shared_http() -> httpx.Client:
    """One pooled client for every user. Credentials travel per request, never on it."""
    return httpx.Client(timeout=TIMEOUT_SECONDS)


def _param_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (list, tuple, set)):
        return ",".join(_param_value(v) for v in value)
    return str(value)


def _clean_params(params: Mapping[str, Any] | None) -> dict[str, str]:
    return {k: _param_value(v) for k, v in (params or {}).items() if v is not None}


class WgerClient:
    """A small JSON client bound to one wger instance and one user's API key."""

    def __init__(self, base_url: str, api_key: str, *, http: httpx.Client | None = None) -> None:
        self._root = base_url.rstrip("/")
        self._api = f"{self._root}/api/v2"
        self._key = api_key
        self._http = http or _shared_http()

    @property
    def base_url(self) -> str:
        return self._root

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
    ) -> Any:
        """Call ``/api/v2/<path>`` and return the decoded JSON (``None`` for no body)."""
        url = f"{self._api}/{path.strip('/')}/"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Token {self._key}",
            "User-Agent": "workspace-mcp-gateway",
        }
        try:
            response = self._http.request(
                method, url, params=_clean_params(params), json=json, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise ToolError("provider_timeout", "wger did not answer in time.") from exc
        except httpx.HTTPError as exc:
            raise ToolError("provider_error", "wger is unreachable right now.") from exc

        if response.status_code >= 400:
            raise ToolError(
                _STATUS_ERROR_CODES.get(response.status_code, "provider_error"),
                self._error_message(response),
            )
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise ToolError("provider_error", "wger returned a response that is not JSON.") from exc

    def _error_message(self, response: httpx.Response) -> str:
        status = response.status_code
        if status == 401:
            return (
                "wger rejected the stored API key. Replace it on the Connections page "
                "(wger: Settings -> API key)."
            )
        detail = (response.text or "")[:500]
        return f"wger request failed ({status}): {detail}" if detail else f"wger error {status}"

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, body: Mapping[str, Any]) -> Any:
        return self.request("POST", path, json=dict(body))

    def patch(self, path: str, body: Mapping[str, Any]) -> Any:
        return self.request("PATCH", path, json=dict(body))

    def delete(self, path: str) -> None:
        self.request("DELETE", path)

    def paginate(self, path: str, limit: int, **params: Any) -> list[dict[str, Any]]:
        """Collect up to ``limit`` rows from a list endpoint (offset paging)."""
        rows: list[dict[str, Any]] = []
        while len(rows) < limit:
            want = min(limit - len(rows), MAX_PAGE)
            page = self.get(path, {**params, "limit": want, "offset": len(rows) or None})
            items = page.get("results") if isinstance(page, dict) else None
            if not isinstance(items, list) or not items:
                break
            rows.extend(item for item in items if isinstance(item, dict))
            if len(items) < want:
                break
            count = page.get("count")
            if isinstance(count, int) and len(rows) >= count:
                break
        return rows[:limit]


def build_client(
    session: Session, ctx: CallContext, settings: Settings | None = None
) -> WgerClient:
    """The caller's wger client. Raises ``not_connected`` when no key is stored."""
    settings = settings or get_settings()
    key = WGER_API_KEY.get_credentials(session, ctx, settings)
    return WgerClient(settings.wger_base_url, key)
