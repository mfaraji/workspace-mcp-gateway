"""The admin-only /api/web-search routes and the daily usage report."""

from __future__ import annotations

import contextlib
import logging
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.access.admin import is_admin
from gateway.api import web_search as api
from gateway.identity.models import AuthenticatedUser
from gateway.providers.registry import ToolError
from gateway.providers.websearch import admin as service
from gateway.providers.websearch.pool import TokenPool
from gateway.providers.websearch.report import log_daily_usage
from gateway.providers.websearch.store import MemoryStateStore, TokenState
from gateway.providers.websearch.tokens import PoolToken
from tests.test_web_search import T0, FakeAdapter, make, tok

USER_ID = uuid.uuid4()


def user(sub):
    return AuthenticatedUser(external_user_id="u", source="oauth", clerk_subject=sub)


def test_is_admin_matches_listed_clerk_subjects_only():
    cfg = SimpleNamespace(gateway_admin_subjects=" user_a , user_b ")
    assert is_admin(user("user_a"), cfg) and is_admin(user("user_b"), cfg)
    assert not is_admin(user("user_c"), cfg)
    assert not is_admin(user(None), SimpleNamespace(gateway_admin_subjects=""))


@pytest.fixture
def client(monkeypatch):
    state = SimpleNamespace(sub="admin", tokens=[tok("tavily", "env1")], added=[], deleted=[])
    cfg = SimpleNamespace(gateway_admin_subjects="admin")
    router, adapters, store, _ = make([])
    monkeypatch.setattr(api, "request_user", lambda request: user(state.sub))
    monkeypatch.setattr(api, "get_settings", lambda: cfg)
    monkeypatch.setattr(api, "get_router", lambda: router)
    monkeypatch.setattr(api, "session_scope", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(api, "get_or_create_user", lambda s, a: SimpleNamespace(id=USER_ID))
    monkeypatch.setattr(service, "load_tokens", lambda settings: state.tokens)
    monkeypatch.setattr(service, "ui_token_count", lambda: 0, raising=False)

    def add(settings, rt, uid, provider, nickname, secret):
        if any(t.key == (provider, nickname) for t in state.tokens):
            raise ToolError("duplicate", "exists")
        state.tokens.append(PoolToken(provider, nickname, secret, source="ui"))
        state.added.append((provider, nickname))

    monkeypatch.setattr(api.admin, "add_token", add)
    app = FastAPI()
    app.include_router(api.router)
    test_client = TestClient(app)
    test_client.state = state
    test_client.store = store
    return test_client


def test_non_admin_is_forbidden_everywhere(client):
    client.state.sub = "someone"
    assert client.get("/api/web-search/tokens").status_code == 403
    body = {"provider": "tavily", "nickname": "n1", "token": "tvly-0123456789"}
    assert client.post("/api/web-search/tokens", json=body).status_code == 403
    assert client.delete("/api/web-search/tokens/tavily/env1").status_code == 403
    assert client.post("/api/web-search/tokens/tavily/env1/reset").status_code == 403


def test_list_never_contains_secrets(client):
    response = client.get("/api/web-search/tokens")
    assert response.status_code == 200
    row = response.json()["tokens"][0]
    assert row["nickname"] == "env1" and row["status"] == "working" and row["source"] == "env"
    assert "secret" not in response.text and "fingerprint" not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_add_then_duplicate_conflicts_and_secret_is_not_echoed(client):
    body = {"provider": "exa", "nickname": "new-one", "token": "exa-super-secret-1"}
    response = client.post("/api/web-search/tokens", json=body)
    assert response.status_code == 201 and "exa-super-secret-1" not in response.text
    assert client.post("/api/web-search/tokens", json=body).status_code == 409
    listed = client.get("/api/web-search/tokens").json()["tokens"]
    assert {r["nickname"] for r in listed} == {"env1", "new-one"}
    assert "exa-super-secret-1" not in str(listed)


def test_env_token_cannot_be_deleted_and_unknown_is_404(client):
    assert client.delete("/api/web-search/tokens/tavily/env1").status_code == 409
    assert client.delete("/api/web-search/tokens/tavily/nope").status_code == 404


def test_reset_clears_an_invalid_state(client):
    token = client.state.tokens[0]
    client.store.set_state("tavily", "env1", TokenState("invalid", token.fingerprint))
    assert client.get("/api/web-search/tokens").json()["tokens"][0]["status"] == "invalid"
    assert client.post("/api/web-search/tokens/tavily/env1/reset").status_code == 200
    assert client.get("/api/web-search/tokens").json()["tokens"][0]["status"] == "working"


def test_add_validation_rejects_bad_provider_and_nickname():
    router, *_ = make([])
    cfg = SimpleNamespace()
    for provider, nickname in (("bing", "ok-name"), ("exa", "Bad Name")):
        with pytest.raises(ToolError) as caught:
            service.add_token(cfg, router, USER_ID, provider, nickname, "x" * 12)
        assert caught.value.error_code == "invalid_input"


def test_daily_usage_report_logs_once_per_day_by_nickname(caplog):
    store = MemoryStateStore()
    pool = TokenPool(store, 60, lambda: T0)
    a = tok("tavily", "main", limit=1000)
    pool.record_success(a, 12)
    with caplog.at_level(logging.INFO, logger="gateway.web_search"):
        assert log_daily_usage(store, [a], T0) is True
        assert log_daily_usage(store, [a], T0) is False
    lines = [r.getMessage() for r in caplog.records if "web_search.usage" in r.getMessage()]
    assert len(lines) == 1
    assert "token=main" in lines[0] and "used=12 " in lines[0] and "limit=1000 " in lines[0]
    assert a.secret not in caplog.text


def test_fake_adapter_is_unused_import_guard():
    assert FakeAdapter("x").name == "x"
