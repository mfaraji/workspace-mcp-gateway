"""The 0013/0014 data migrations move grants and tier overrides between wger_* and fitness_*.

These tests run the migrations' SQL, which updates *every* row of ``client_grants`` and
``user_tool_settings``. The development database is shared with the running gateway, so each test
works inside one transaction that is always rolled back: nothing is ever committed. (An earlier
version committed, and its ``downgrade()`` renamed the real grants of a connected client.)
"""

from __future__ import annotations

import importlib.util
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from gateway.db.engine import check_database, get_sessionmaker
from gateway.db.models import ClientGrant, UserToolSetting
from gateway.identity.models import AuthenticatedUser
from gateway.identity.resolver import get_or_create_user

pytestmark = pytest.mark.skipif(
    not check_database(), reason="database not reachable; run migrations first"
)

MIGRATION = (
    Path(__file__).parent.parent
    / "migrations"
    / "versions"
    / "0013_rename_wger_tools_to_fitness.py"
)


@contextmanager
def rolled_back():
    """A session whose work is thrown away, whatever the test does."""
    session = get_sessionmaker()()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _load(session, file=MIGRATION):
    spec = importlib.util.spec_from_file_location("migration_under_test", file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = SimpleNamespace(execute=lambda sql: session.execute(text(sql)))
    return module


def _seed(session, client, tools, settings=()):
    user = get_or_create_user(session, AuthenticatedUser("itest-fitness-rename"))
    other = get_or_create_user(session, AuthenticatedUser("itest-fitness-rename-2"))
    session.add(
        ClientGrant(user_id=user.id, issuer="https://issuer.test", client_id=client, tools=tools)
    )
    session.add_all(
        UserToolSetting(user_id=(user if who == "me" else other).id, tool_name=name, tier=tier)
        for who, name, tier in settings
    )
    session.flush()
    return user, other


def _grant(session, client):
    session.expire_all()
    return sorted(session.scalars(select(ClientGrant).filter_by(client_id=client)).one().tools)


def _settings(session, user):
    return {
        s.tool_name: s.tier
        for s in session.scalars(select(UserToolSetting).filter_by(user_id=user.id))
    }


def test_grants_and_tier_overrides_follow_the_rename_and_back():
    client = "itest-fitness-rename"
    with rolled_back() as session:
        user, other = _seed(
            session,
            client,
            ["wger_log_set", "recipes_get", "wger_delete_routine", "fitness_log_set"],
            [
                ("me", "wger_delete_routine", "low"),
                ("me", "wger_log_set", "medium"),
                # Already holds an override under the new name: the new one wins.
                ("me", "fitness_log_set", "low"),
                ("other", "wger_log_set", "medium"),
            ],
        )
        migration = _load(session)

        migration.upgrade()
        assert _grant(session, client) == [
            "fitness_delete_routine",
            "fitness_log_set",
            "recipes_get",
        ]
        assert _settings(session, user) == {
            "fitness_delete_routine": "low",
            "fitness_log_set": "low",
        }
        assert _settings(session, other) == {"fitness_log_set": "medium"}

        migration.downgrade()
        assert _grant(session, client) == ["recipes_get", "wger_delete_routine", "wger_log_set"]


def test_the_repair_migration_is_idempotent_and_converges_every_legacy_name():
    client = "itest-fitness-repair"
    repair = MIGRATION.with_name("0014_refit_fitness_grants.py")
    with rolled_back() as session:
        user, _ = _seed(
            session,
            client,
            # a grant that went back to the old names, with the coaching tools renamed too,
            # one name held under both prefixes and an unrelated tool
            [
                "wger_get_coaching_context",
                "wger_log_set",
                "fitness_log_set",
                "recipes_get",
                "google_calendar_list_events",
            ],
            [("me", "wger_delete_routine", "low")],
        )
        migration = _load(session, repair)
        expected = [
            "fitness_get_coaching_context",
            "fitness_log_set",
            "google_calendar_list_events",
            "recipes_get",
        ]
        migration.upgrade()
        assert _grant(session, client) == expected
        assert _settings(session, user) == {"fitness_delete_routine": "low"}
        migration.upgrade()  # a second run changes nothing
        assert _grant(session, client) == expected
        assert _settings(session, user) == {"fitness_delete_routine": "low"}
        migration.downgrade()  # nothing to undo, and nothing broken
        assert _grant(session, client) == expected


def test_the_migration_tests_leave_no_trace_in_the_database():
    with rolled_back() as session:
        before = session.execute(text("select count(*) from client_grants")).scalar_one()
        _seed(session, "itest-trace", ["wger_log_set"])
    with rolled_back() as session:
        assert session.execute(text("select count(*) from client_grants")).scalar_one() == before
        assert not session.scalars(select(ClientGrant).filter_by(client_id="itest-trace")).all()
