"""The static bearer key is accepted on /mcp/web only and reaches nothing but the web tools."""

import logging
from dataclasses import replace
from types import SimpleNamespace

import pytest

from gateway.access import policy
from gateway.identity.api_key import SERVICE_EXTERNAL_ID, configured_key, resolve_api_key
from gateway.identity.models import AuthenticatedUser, IdentityError
from gateway.mcp import context
from gateway.mcp.context import IdentityMiddleware, _current_user
from gateway.mcp.server import build_mcp, product_tool_filter
from gateway.providers.registry import ToolError
from tests.test_clerk_oauth import _settings
from tests.test_client_access import store  # noqa: F401

KEY = "wsk_" + "k" * 40


def settings(key: str | None = KEY):
    return _settings(web_search_mcp_api_key=key)


def bearer(value: str) -> dict:
    return {"Authorization": f"Bearer {value}"}


def keyed_identity() -> AuthenticatedUser:
    return resolve_api_key(bearer(KEY), settings(), "/mcp/web")


def test_valid_key_on_web_mount_resolves_to_the_service_identity():
    user = keyed_identity()
    assert user.source == "api_key"
    assert user.external_user_id == SERVICE_EXTERNAL_ID
    assert user.clerk_subject is None and user.oauth_client_id is None
    assert user.oauth_resource == "https://mcp.example.test/mcp/web"


@pytest.mark.parametrize(
    ("headers", "key"),
    [
        (bearer("wsk_" + "x" * 40), KEY),  # wrong key
        (bearer(""), KEY),  # empty bearer
        ({}, KEY),  # no header
        (bearer("short"), "short"),  # configured key too short: feature off
        (bearer("wmcp_" + "k" * 40), "wmcp_" + "k" * 40),  # legacy prefix never honored
        (bearer(KEY), None),  # unset: feature off
        (bearer(KEY), ""),
    ],
)
def test_bad_or_disabled_key_is_not_a_credential(headers, key):
    assert resolve_api_key(headers, settings(key), "/mcp/web") is None


@pytest.mark.parametrize(
    "resource",
    ["/mcp", "/mcp/finance", "/mcp/fitness", "/mcp/google", "/mcp/webx", "/mcp/web/extra"],
)
def test_key_is_ignored_off_the_web_mount(resource):
    assert resolve_api_key(bearer(KEY), settings(), resource) is None


def test_header_name_is_case_insensitive():
    assert resolve_api_key({"authorization": f"bearer {KEY}"}, settings(), "/mcp/web")


def test_compare_is_constant_time(monkeypatch):
    import hmac

    calls = []
    original = hmac.compare_digest
    monkeypatch.setattr(hmac, "compare_digest", lambda a, b: calls.append(1) or original(a, b))
    assert resolve_api_key(bearer(KEY), settings(), "/mcp/web") is not None
    assert calls


def test_key_never_logged(caplog):
    with caplog.at_level(logging.DEBUG):
        assert configured_key(settings("short")) is None  # warns about the config
        resolve_api_key(bearer("wsk_" + "z" * 40), settings(), "/mcp/web")
        resolve_api_key(bearer(KEY), settings(), "/mcp/web")
    assert KEY not in caplog.text and "short" not in caplog.text.replace("too short", "")
    assert "z" * 40 not in caplog.text


async def _call(resource: str, headers: dict, monkeypatch, seen: dict):
    """Run one request through IdentityMiddleware with a recording inner app."""

    async def inner(scope, receive, send):
        seen["user"] = context.require_current_user()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    def oauth_only(headers, settings, oauth_resource=None):
        seen["oauth_tried"] = True
        raise IdentityError("OAuth authentication required")

    monkeypatch.setattr(context, "resolve_identity", oauth_only)
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    app = IdentityMiddleware(inner, settings(), resource)
    await app({"type": "http", "headers": raw}, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, body


@pytest.mark.asyncio
async def test_middleware_accepts_the_key_on_the_web_mount(monkeypatch):
    seen: dict = {}
    status, _ = await _call("/mcp/web", bearer(KEY), monkeypatch, seen)
    assert status == 200
    assert seen["user"].source == "api_key"
    assert "oauth_tried" not in seen


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["/mcp", "/mcp/finance", "/mcp/fitness", "/mcp/recipes"])
async def test_middleware_rejects_the_key_everywhere_else(resource, monkeypatch):
    seen: dict = {}
    status, body = await _call(resource, bearer(KEY), monkeypatch, seen)
    assert status == 401
    assert seen.get("oauth_tried") and "user" not in seen
    assert KEY.encode() not in body


@pytest.mark.asyncio
async def test_wrong_key_on_web_falls_through_to_oauth_and_401s(monkeypatch):
    seen: dict = {}
    status, body = await _call("/mcp/web", bearer("wsk_" + "n" * 40), monkeypatch, seen)
    assert status == 401 and seen["oauth_tried"]
    assert KEY.encode() not in body


def spec(name: str):
    return SimpleNamespace(name=name)


def test_api_key_identity_may_use_only_web_tools():
    user = keyed_identity()
    assert policy.tool_allowed(spec("system_get_current_time"), user, set())
    assert policy.tool_allowed(spec("web_search"), user, set())
    assert policy.tool_allowed(spec("web_fetch_page"), user, set())
    # Other shared tools, personal tools and even a granted name are all refused.
    assert not policy.tool_allowed(spec("finance_list_currencies"), user, set())
    assert not policy.tool_allowed(spec("recipes_list"), user, {"recipes_list"})
    assert not policy.tool_allowed(spec("fitness_list_workouts"), user, {"fitness_list_workouts"})
    # A spoofed oauth-style identity carrying the same source label still follows the web rule.
    assert not policy.tool_allowed(
        spec("telegram_send_message"), replace(user, oauth_client_id="x"), {"telegram_send_message"}
    )


@pytest.mark.asyncio
async def test_discovery_and_enforcement_for_the_key(store, monkeypatch):  # noqa: F811
    scope, alice, _ = store
    monkeypatch.setattr("gateway.db.engine.session_scope", scope)
    cfg = settings()
    token = _current_user.set(keyed_identity())
    try:
        # Internal names; the mount's alias layer (web_fetch_page -> fetch_page) is separate.
        expected = {"system_get_current_time", "web_search", "web_fetch_page"}
        web = build_mcp(cfg, product_tool_filter("web"))
        assert {t.name for t in await web.list_tools()} == expected
        # The all-tools endpoint exposes only these to this identity too.
        assert {t.name for t in await build_mcp(cfg).list_tools()} == expected
        with scope() as session:
            policy.enforce(session, alice, cfg, keyed_identity(), spec("web_search"))
            with pytest.raises(ToolError):
                policy.enforce(
                    session, alice, cfg, keyed_identity(), spec("finance_list_currencies")
                )
    finally:
        _current_user.reset(token)
