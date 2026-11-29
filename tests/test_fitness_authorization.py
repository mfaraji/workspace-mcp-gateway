"""Fitness client authorization, end to end through the MCP HTTP transport.

Every request goes ``TestClient -> IdentityMiddleware -> MCPServer -> pipeline``: the bearer token
is verified (the Clerk check is replaced by a table of fake tokens), the OAuth client id is read
from it, the client grant is read from a database (SQLite here), and ``tools/list`` and
``tools/call`` apply the same policy. wger and Capella are the in-memory fakes of the coaching
tests, so no real user record is ever read or written.

Regression: the ChatGPT client lost every Fitness tool after a deployment. Its grant had been
renamed back to ``wger_*`` (the 0013 migration test committed its ``downgrade()`` against the
shared database), so ``tools/list`` returned only ``system_get_current_time`` and every call was
``permission_denied``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from gateway.app import create_app
from gateway.config import get_settings
from gateway.db.models import ClientGrant, OAuthIdentityLink, User, UserToolSetting
from gateway.identity.models import IdentityError
from gateway.providers import registry as registry_mod
from gateway.providers.wger import common
from tests import coaching_harness

ISSUER = "https://clerk.example.test"
CHATGPT = "https://chatgpt.com/oauth/client.json"
OTHER = "https://claude.ai/oauth/mcp-oauth-client-metadata"
COACHING = [
    "fitness_get_coaching_context",
    "fitness_save_coaching_strategy",
    "fitness_create_workout_plan_batch",
    "fitness_rebalance_workout_plan",
    "fitness_log_checkin",
]
SYSTEM = "system_get_current_time"
HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def external_id(subject: str) -> str:
    return "oauth:" + hashlib.sha256(f"{ISSUER}\0{subject}".encode()).hexdigest()


class Gateway:
    """The real ASGI app over a SQLite store, with fake tokens and fake wger/Capella."""

    def __init__(self, monkeypatch, env, engine) -> None:
        self.monkeypatch, self.env, self.engine = monkeypatch, env, engine
        self.settings = env.settings.model_copy(update={"clerk_issuer": ISSUER})
        self.tokens: dict[str, dict] = {}
        self.audits = env.audits

    @contextmanager
    def scope(self):
        with Session(self.engine, expire_on_commit=False) as session:
            yield session
            session.commit()

    def token(self, subject: str, client: str | None = CHATGPT) -> str:
        name = f"tok-{subject}-{client}"
        self.tokens[name] = {"sub": subject, **({"client_id": client} if client else {})}
        return name

    def user_id(self, subject: str):
        with self.scope() as session:
            user = session.query(User).filter_by(external_user_id=external_id(subject)).first()
            if user is None:
                user = User(external_user_id=external_id(subject))
                session.add(user)
                session.flush()
            return user.id

    def grant(self, subject: str, client: str, tools: list[str], *, revoked: bool = False):
        user_id = self.user_id(subject)
        with self.scope() as session:
            row = session.query(ClientGrant).filter_by(
                user_id=user_id, client_id=client
            ).first() or ClientGrant(user_id=user_id, issuer=ISSUER, client_id=client)
            row.tools, row.revoked = sorted(tools), revoked
            session.add(row)

    def app(self) -> TestClient:
        get_settings.cache_clear()
        self.monkeypatch.setattr("gateway.app.get_settings", lambda: self.settings)
        return TestClient(create_app(), base_url="http://localhost:8000")

    def rpc(self, client: TestClient, mount: str, token: str | None, method: str, params=None):
        headers = dict(HEADERS)
        if token:
            headers["authorization"] = f"Bearer {token}"
        response = client.post(
            f"/mcp/{mount}/",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )
        if response.status_code != 200:
            return response, None
        body = response.text
        data = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
        return response, json.loads(data[-1] if data else body)

    def tools(self, client, mount, token) -> set[str]:
        response, payload = self.rpc(client, mount, token, "tools/list")
        assert response.status_code == 200, response.text
        return {t["name"] for t in payload["result"]["tools"]}

    def call(self, client, mount, token, tool: str, **arguments):
        response, payload = self.rpc(
            client, mount, token, "tools/call", {"name": tool, "arguments": arguments}
        )
        return response, payload


@pytest.fixture
def gateway(monkeypatch):
    from gateway.access import policy

    real_grant_for = policy.grant_for
    env = coaching_harness.make_env(monkeypatch)
    # The coaching harness grants every tool; this suite exercises the real grant policy.
    monkeypatch.setattr(policy, "grant_for", real_grant_for)
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    for table in (User, OAuthIdentityLink, ClientGrant, UserToolSetting):
        table.__table__.create(engine)
    gw = Gateway(monkeypatch, env, engine)

    def verify(token, _settings, _resource):
        if token == "expired":
            raise IdentityError("token expired")
        if token not in gw.tokens:
            raise IdentityError("invalid token")
        return gw.tokens[token]

    monkeypatch.setattr("gateway.oauth.clerk.verify_access_claims", verify)
    for module in ("gateway.db.engine", "gateway.identity.resolver", registry_mod.__name__):
        monkeypatch.setattr(f"{module}.session_scope", gw.scope)
    # Real user rows; the coaching fakes then key wger and Capella data by the real user id.
    from gateway.identity.resolver import get_or_create_user

    monkeypatch.setattr(registry_mod, "get_or_create_user", get_or_create_user)

    def api(ctx, _settings):
        key = f"key-{ctx.user_id}"
        env.wger.world(key)
        return env.wger.client(key)

    monkeypatch.setattr(common, "api", api)
    yield gw
    coaching_harness.client_mod.set_client(None)
    get_settings.cache_clear()


def seed_world(gateway, subject: str, calories: float):
    """A wger nutrition plan for ``subject`` (a fake wger world keyed by their gateway user id)."""
    from datetime import UTC, datetime, timedelta

    world = gateway.env.wger.world(f"key-{gateway.user_id(subject)}")
    today = datetime.now(UTC).date()
    world.add_nutrition_plan(
        (today - timedelta(days=5)).isoformat(), None, goal_energy=calories, goal_protein=150
    )


# --- discovery -----------------------------------------------------------------------------


def test_an_authorized_client_discovers_every_granted_fitness_tool_including_coaching(gateway):
    names = sorted(gateway.env.specs)
    gateway.grant("alice", CHATGPT, names)
    with gateway.app() as client:
        listed = gateway.tools(client, "fitness", gateway.token("alice"))
        alias = gateway.tools(client, "wger", gateway.token("alice"))
    assert listed == set(names) | {SYSTEM}
    assert set(COACHING) <= listed
    assert alias == listed  # the hidden /mcp/wger mount serves the same authorized tools


def test_discovery_and_calls_use_one_policy_for_a_partial_grant(gateway):
    gateway.grant("alice", CHATGPT, ["fitness_get_coaching_context", "fitness_log_checkin"])
    with gateway.app() as client:
        token = gateway.token("alice")
        listed = gateway.tools(client, "fitness", token)
        assert listed == {SYSTEM, "fitness_get_coaching_context", "fitness_log_checkin"}
        valid = {  # well-formed input, so the answer can only come from authorization
            "fitness_get_coaching_context": {},
            "fitness_log_checkin": {"sleep_hours": 7},
            "fitness_save_coaching_strategy": {
                "expected_version": 0,
                "idempotency_key": "k1",
                "reason": "x",
            },
            "fitness_rebalance_workout_plan": {
                "routine_id": 1,
                "expected_plan_version": 0,
                "idempotency_key": "k2",
                "reason": "x",
                "adopt_existing": True,
                "dry_run": True,
            },
        }
        for tool, arguments in valid.items():
            _, payload = gateway.call(client, "fitness", token, tool, **arguments)
            denied = "no permission to call this tool" in json.dumps(payload)
            assert denied == (tool not in listed), (tool, payload)  # listed <=> not denied


def test_new_tools_are_denied_until_the_client_is_granted_them(gateway):
    old = [n for n in gateway.env.specs if n not in COACHING]
    gateway.grant("alice", CHATGPT, old)  # a grant made before the coaching tools existed
    with gateway.app() as client:
        token = gateway.token("alice")
        listed = gateway.tools(client, "fitness", token)
        assert not set(COACHING) & listed and listed >= set(old)
        _, payload = gateway.call(client, "fitness", token, "fitness_get_coaching_context")
        assert "no permission to call this tool" in json.dumps(payload)
        gateway.grant("alice", CHATGPT, list(gateway.env.specs))  # the user picks them on /access
        assert set(COACHING) <= gateway.tools(
            client, "fitness", token
        )  # no restart, no stale cache
        _, payload = gateway.call(client, "fitness", token, "fitness_get_coaching_context")
        assert "no permission" not in json.dumps(payload)


def test_unrelated_services_are_not_discoverable_or_callable(gateway):
    gateway.grant("alice", CHATGPT, ["fitness_get_coaching_context", "google_calendar_list_events"])
    with gateway.app() as client:
        token = gateway.token("alice")
        assert gateway.tools(client, "fitness", token) == {SYSTEM, "fitness_get_coaching_context"}
        assert gateway.tools(client, "recipes", token) == {SYSTEM}
        # a granted tool of another connector is still not part of this mount
        _, payload = gateway.call(client, "fitness", token, "google_calendar_list_events")
        assert payload["result"]["isError"] or "error" in payload


def test_grants_belong_to_the_client_not_the_user(gateway):
    gateway.grant("alice", CHATGPT, list(gateway.env.specs))
    gateway.grant("alice", OTHER, ["fitness_get_profile"])
    with gateway.app() as client:
        assert COACHING[0] in gateway.tools(client, "fitness", gateway.token("alice", CHATGPT))
        assert gateway.tools(client, "fitness", gateway.token("alice", OTHER)) == {
            SYSTEM,
            "fitness_get_profile",
        }


# --- execution -------------------------------------------------------------------------------


def test_the_authorized_client_runs_the_coaching_context_over_the_transport(gateway):
    gateway.grant("alice", CHATGPT, list(gateway.env.specs))
    seed_world(gateway, "alice", 2300)
    with gateway.app() as client:
        response, payload = gateway.call(
            client,
            "fitness",
            gateway.token("alice"),
            "fitness_get_coaching_context",
            include=["nutrition"],
        )
    assert response.status_code == 200
    assert not payload["result"].get("isError"), payload
    context = json.loads(payload["result"]["content"][0]["text"])
    assert context["nutrition"]["targets"]["energy_kcal"] == 2300.0


def test_users_never_see_each_others_data_even_with_the_same_grant(gateway):
    for subject in ("alice", "bob"):
        gateway.grant(subject, CHATGPT, list(gateway.env.specs))
    seed_world(gateway, "alice", 2300)
    seed_world(gateway, "bob", 1800)
    with gateway.app() as client:
        seen = {}
        for subject in ("alice", "bob"):
            _, payload = gateway.call(
                client,
                "fitness",
                gateway.token(subject),
                "fitness_get_coaching_context",
                include=["nutrition"],
            )
            seen[subject] = json.loads(payload["result"]["content"][0]["text"])["nutrition"]
    assert seen["alice"]["targets"]["energy_kcal"] == 2300.0
    assert seen["bob"]["targets"]["energy_kcal"] == 1800.0


def test_tool_permission_does_not_open_another_users_data(gateway):
    gateway.grant("alice", CHATGPT, [])  # no tools at all
    gateway.grant("bob", CHATGPT, list(gateway.env.specs))
    seed_world(gateway, "alice", 2300)
    with gateway.app() as client:
        _, payload = gateway.call(
            client, "fitness", gateway.token("alice"), "fitness_get_coaching_context"
        )
    assert "no permission" in json.dumps(payload)


def test_a_denied_call_writes_nothing_and_is_audited(gateway):
    gateway.grant("alice", CHATGPT, ["fitness_get_coaching_context"])
    with gateway.app() as client:
        _, payload = gateway.call(
            client,
            "fitness",
            gateway.token("alice"),
            "fitness_save_coaching_strategy",
            expected_version=0,
            idempotency_key="k",
            reason="x",
        )
    assert "no permission" in json.dumps(payload)
    assert gateway.audits and gateway.audits[-1].error_code == "permission_denied"
    assert not gateway.env.docs()  # nothing reached Capella


# --- authentication versus authorization -----------------------------------------------------


def test_bad_tokens_are_authentication_failures_not_permission_errors(gateway):
    gateway.grant("alice", CHATGPT, list(gateway.env.specs))
    with gateway.app() as client:
        for token in (None, "expired", "garbage"):
            response, _ = gateway.rpc(client, "fitness", token, "tools/list")
            assert response.status_code == 401
            assert "permission" not in response.text
        # a valid token without a client identifier cannot be matched to any grant
        response, _ = gateway.rpc(client, "fitness", gateway.token("alice", None), "tools/list")
        assert response.status_code == 401 and "client identifier" in response.text


def test_a_valid_client_without_a_grant_fails_closed_with_setup_instructions(gateway, caplog):
    gateway.user_id("carol")
    caplog.set_level(logging.INFO, logger="gateway.access")
    with gateway.app() as client:
        token = gateway.token("carol", "brand-new-client")
        assert gateway.tools(client, "fitness", token) == {SYSTEM}
        _, payload = gateway.call(client, "fitness", token, "fitness_get_coaching_context")
    text = json.dumps(payload)
    assert "Choose client permissions" in text and "/access?ticket=" in text
    assert gateway.audits[-1].error_code == "access_setup_required"
    assert "reason=no_grant_for_client" in caplog.text
    assert "client_id=brand-new-client" in caplog.text


def test_a_revoked_grant_hides_everything_and_denies_calls(gateway):
    gateway.grant("alice", CHATGPT, list(gateway.env.specs), revoked=True)
    with gateway.app() as client:
        token = gateway.token("alice")
        assert gateway.tools(client, "fitness", token) == {SYSTEM}
        _, payload = gateway.call(client, "fitness", token, "fitness_get_coaching_context")
    assert "no permission" in json.dumps(payload)


# --- the regression itself, restarts and migrations -------------------------------------------


def test_a_grant_on_the_retired_wger_names_matches_nothing_and_the_log_says_why(gateway, caplog):
    legacy = [n.replace("fitness_", "wger_", 1) for n in gateway.env.specs]
    gateway.grant("alice", CHATGPT, legacy)
    caplog.set_level(logging.INFO, logger="gateway.access")
    with gateway.app() as client:
        token = gateway.token("alice")
        assert gateway.tools(client, "fitness", token) == {SYSTEM}  # what ChatGPT saw
        _, payload = gateway.call(client, "fitness", token, "fitness_get_coaching_context")
    assert "no permission to call this tool" in json.dumps(payload)  # what ChatGPT got first
    discovery = next(r.message for r in caplog.records if r.message.startswith("authz.discovery"))
    assert (
        f"granted_total={len(legacy)}" in discovery and f"unrecognized={len(legacy)}" in discovery
    )
    assert "authorized=1" in discovery and "source=client_grants" in discovery
    denied = next(r.message for r in caplog.records if r.message.startswith("authz.denied"))
    assert "reason=tool_not_granted" in denied and "tool=fitness_get_coaching_context" in denied


def test_permissions_survive_a_gateway_restart_and_a_second_deployment(gateway):
    gateway.grant("alice", CHATGPT, list(gateway.env.specs))
    token = gateway.token("alice")
    with gateway.app() as first:
        before = gateway.tools(first, "fitness", token)
    with gateway.app() as restarted:  # a new app (and MCP servers) over the same store
        after = gateway.tools(restarted, "fitness", token)
    assert before == after and set(COACHING) <= after


def test_discovery_diagnostics_never_contain_tokens_or_user_data(gateway, caplog):
    gateway.grant("alice", CHATGPT, list(gateway.env.specs))
    seed_world(gateway, "alice", 2300)
    caplog.set_level(logging.DEBUG, logger="gateway")
    with gateway.app() as client:
        token = gateway.token("alice")
        gateway.tools(client, "fitness", token)
        gateway.call(client, "fitness", token, "fitness_get_coaching_context")
    authz = "\n".join(r.message for r in caplog.records if r.message.startswith("authz."))
    assert "registered=" in authz and "authorized=" in authz and "filtered=" in authz
    assert "policy_version=" in authz and "cache=none" in authz
    assert token not in caplog.text and "2300" not in authz and "alice" not in authz
