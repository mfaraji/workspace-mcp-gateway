"""The private /api/wger routes and the connect service behind them."""

from __future__ import annotations

import contextlib
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.api import wger as wger_api
from gateway.identity.models import IdentityError
from gateway.providers.registry import ToolError
from gateway.providers.wger import service
from tests.wger_fakes import KEY, FakeWger, settings

USER_ID = uuid.uuid4()


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(wger_api, "request_user", lambda request: SimpleNamespace())
    monkeypatch.setattr(
        wger_api, "get_or_create_user", lambda session, auth: SimpleNamespace(id=USER_ID)
    )
    monkeypatch.setattr(wger_api, "session_scope", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(wger_api, "get_settings", settings)
    app = FastAPI()
    app.include_router(wger_api.router)
    return TestClient(app)


def test_put_connection_stores_key_and_never_echoes_it(api, monkeypatch):
    seen = {}

    def fake_connect(session, user_id, api_key, cfg):
        seen.update(user_id=user_id, api_key=api_key)
        return {"username": "ann", "weight_unit": "kg"}

    monkeypatch.setattr(wger_api, "connect_key", fake_connect)
    response = api.put("/api/wger/connection", json={"api_key": KEY})
    assert response.status_code == 200
    assert response.json() == {
        "connected": True,
        "account": {"username": "ann", "weight_unit": "kg"},
    }
    assert response.headers["cache-control"] == "no-store"
    assert KEY not in response.text
    assert seen == {"user_id": USER_ID, "api_key": KEY}


@pytest.mark.parametrize(
    ("code", "status"),
    [
        ("unauthorized", 401),
        ("provider_timeout", 504),
        ("provider_error", 502),
        ("invalid_input", 400),
    ],
)
def test_put_connection_maps_errors(api, monkeypatch, code, status):
    def boom(*args):
        raise ToolError(code, "nope")

    monkeypatch.setattr(wger_api, "connect_key", boom)
    response = api.put("/api/wger/connection", json={"api_key": KEY})
    assert response.status_code == status
    assert response.json()["error"] == code
    assert KEY not in response.text


def test_short_key_is_rejected_before_any_upstream_call(api, monkeypatch):
    monkeypatch.setattr(wger_api, "connect_key", lambda *a: pytest.fail("called wger"))
    assert api.put("/api/wger/connection", json={"api_key": "short"}).status_code == 422


def test_routes_require_a_signed_in_browser_session(api, monkeypatch):
    def refuse(request):
        raise IdentityError("Browser sign-in required")

    monkeypatch.setattr(wger_api, "request_user", refuse)
    assert api.get("/api/wger/status").status_code == 401
    assert api.put("/api/wger/connection", json={"api_key": KEY}).status_code == 401
    assert api.delete("/api/wger/connection").status_code == 401


def test_status_and_delete(api, monkeypatch):
    conn = SimpleNamespace(connection_metadata={"username": "ann"})
    monkeypatch.setattr(wger_api, "get_connection", lambda session, user_id: conn)
    assert api.get("/api/wger/status").json() == {"connected": True, "account": {"username": "ann"}}
    monkeypatch.setattr(wger_api, "get_connection", lambda session, user_id: None)
    assert api.get("/api/wger/status").json() == {"connected": False, "account": None}

    removed = []
    monkeypatch.setattr(wger_api, "disconnect", lambda session, user_id: removed.append(user_id))
    assert api.delete("/api/wger/connection").json() == {"connected": False}
    assert removed == [USER_ID]


# --- service ---------------------------------------------------------------------------


class _Session:
    def flush(self):
        pass


def _patch_wger(monkeypatch, fake):
    monkeypatch.setattr(
        service,
        "WgerClient",
        lambda base_url, key: fake.client() if key == KEY else pytest.fail("wrong key"),
    )


def test_connect_key_validates_against_wger_then_stores_encrypted(monkeypatch):
    fake = FakeWger()
    fake.on("GET", "userprofile", {"username": "ann", "weight_unit": "lb", "email": "a@b.c"})
    _patch_wger(monkeypatch, fake)
    stored = SimpleNamespace(connection_metadata=None)
    calls = []

    def fake_store(session, user_id, provider, key):
        calls.append((user_id, provider, key))
        return stored

    monkeypatch.setattr(service, "store_api_key", fake_store)
    out = service.connect_key(_Session(), USER_ID, f"  {KEY}  ", settings())
    assert out == {"username": "ann", "weight_unit": "lb"}
    assert calls == [(USER_ID, "wger", KEY)]
    assert "email" not in stored.connection_metadata


def test_rejected_key_is_not_stored(monkeypatch):
    fake = FakeWger()
    fake.on("GET", "userprofile", {"detail": "Invalid token."}, status=401)
    _patch_wger(monkeypatch, fake)
    monkeypatch.setattr(service, "store_api_key", lambda *a: pytest.fail("stored a bad key"))
    with pytest.raises(ToolError) as exc:
        service.connect_key(_Session(), USER_ID, KEY, settings())
    assert exc.value.error_code == "unauthorized"


def test_unreachable_wger_is_reported_not_stored(monkeypatch):
    fake = FakeWger()
    fake.on("GET", "userprofile", {"detail": "boom"}, status=503)
    _patch_wger(monkeypatch, fake)
    monkeypatch.setattr(service, "store_api_key", lambda *a: pytest.fail("stored"))
    with pytest.raises(ToolError) as exc:
        service.connect_key(_Session(), USER_ID, KEY, settings())
    assert exc.value.error_code == "provider_error"
