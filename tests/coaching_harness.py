"""Shared fixture for the coaching tests: the real tool pipeline over in-memory fakes.

Identity, input validation, policy and audit run unmodified; only PostgreSQL (``session_scope``,
user resolution), wger (a stateful in-memory server, one world per user) and Capella (the fake
cluster) are replaced. ``call(tool, user, **args)`` runs a tool as a named user. ``clock`` moves
the time the coaching store sees, for lease-expiry tests.
"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest

from gateway.audit.log import AuditRecord
from gateway.crypto.tokens import TokenCipher
from gateway.identity.models import AuthenticatedUser
from gateway.mcp import context as mcp_context
from gateway.providers import registry as registry_mod
from gateway.providers.registry import ToolError, ToolRegistry, _run_pipeline
from gateway.providers.wger import coaching as coaching_pkg
from gateway.providers.wger import common, exercises
from gateway.providers.wger.coaching import store
from gateway.storage.capella import client as client_mod
from tests.capella_fakes import capella_settings, fake_client
from tests.wger_fakes import settings as wger_settings
from tests.wger_routine_fake import RoutineWger

EXERCISES = {
    "e1": "Bench Press",
    "e2": "Squat",
    "e3": "Barbell Row",
    "e4": "Plank",
    "e5": "Cycling",
}


class Clock:
    def __init__(self) -> None:
        self.shift = timedelta(0)

    def advance(self, **kwargs: float) -> None:
        self.shift += timedelta(**kwargs)


class _Session:
    def scalar(self, *_a, **_k):
        return None


def make_env(monkeypatch, *, capella: bool = True):
    settings = capella_settings(**({} if capella else {"capella_connection_string": None}))
    client, cluster = fake_client(settings)
    client_mod.set_client(client if capella else None)
    monkeypatch.setattr(store, "get_settings", lambda: settings)
    monkeypatch.setattr(store, "get_cipher", lambda: TokenCipher("x" * 43 + "="))
    monkeypatch.setattr(exercises, "get_settings", wger_settings)
    common._LANGUAGE_IDS.clear()

    clock = Clock()
    real_now = store.now
    monkeypatch.setattr(store, "now", lambda: real_now() + clock.shift)

    wger = RoutineWger()
    users: dict[str, uuid.UUID] = {}
    keys: dict[uuid.UUID, str] = {}
    audits: list[AuditRecord] = []

    def get_or_create_user(_session, auth):
        user_id = users.setdefault(auth.external_user_id, uuid.uuid4())
        keys[user_id] = f"key-{auth.external_user_id}"
        return SimpleNamespace(id=user_id)

    @contextmanager
    def session_scope():
        yield _Session()

    monkeypatch.setattr(registry_mod, "session_scope", session_scope)
    monkeypatch.setattr(registry_mod, "record_audit", audits.append)
    monkeypatch.setattr(registry_mod, "get_or_create_user", get_or_create_user)
    monkeypatch.setattr(common, "api", lambda ctx, _s: wger.client(keys[ctx.user_id]))

    registry = ToolRegistry()
    coaching_pkg.register(registry)
    specs = {spec.name: spec for spec in registry._specs}
    monkeypatch.setattr(
        "gateway.access.policy.grant_for",
        lambda *_: SimpleNamespace(tools=list(specs), revoked=False),
    )

    def world(user: str):
        users.setdefault(user, uuid.uuid4())
        keys[users[user]] = f"key-{user}"
        w = wger.world(f"key-{user}")
        w.exercises.update({int(k[1:]): v for k, v in EXERCISES.items()})
        return w

    def call(tool: str, user: str | None, **args):
        name = tool if tool.startswith("fitness_") else f"fitness_{tool}"
        token = None
        if user is not None:
            token = mcp_context._current_user.set(
                AuthenticatedUser(user, source="oauth", oauth_client_id="test-client")
            )
        try:
            return _run_pipeline(specs[name], settings, args, None)
        finally:
            if token is not None:
                mcp_context._current_user.reset(token)

    def error(tool: str, user: str | None, **args) -> ToolError:
        with pytest.raises(ToolError) as exc:
            call(tool, user, **args)
        return exc.value

    return SimpleNamespace(
        call=call,
        error=error,
        wger=wger,
        world=world,
        cluster=cluster,
        audits=audits,
        users=users,
        clock=clock,
        specs=specs,
        settings=settings,
        docs=lambda: {k: v[0] for k, v in cluster.collection_.docs.items()},
    )


@pytest.fixture
def env(monkeypatch):
    environment = make_env(monkeypatch)
    for user in ("alice", "bob"):
        environment.world(user)
    yield environment
    client_mod.set_client(None)


@pytest.fixture
def env_without_capella(monkeypatch):
    environment = make_env(monkeypatch, capella=False)
    environment.world("alice")
    yield environment
    client_mod.set_client(None)
