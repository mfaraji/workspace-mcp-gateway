"""The 0013 data migration moves grants and tier overrides from wger_* to fitness_*."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from gateway.db.engine import check_database, session_scope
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


def _load(session):
    spec = importlib.util.spec_from_file_location("migration_0013", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = SimpleNamespace(execute=lambda sql: session.execute(text(sql)))
    return module


def test_grants_and_tier_overrides_follow_the_rename_and_back():
    issuer, client = "https://issuer.test", "itest-fitness-rename"
    with session_scope() as session:
        user = get_or_create_user(session, AuthenticatedUser("itest-fitness-rename"))
        other = get_or_create_user(session, AuthenticatedUser("itest-fitness-rename-2"))
        session.query(ClientGrant).filter_by(client_id=client).delete()
        session.query(UserToolSetting).filter(
            UserToolSetting.user_id.in_([user.id, other.id])
        ).delete()
        session.add(
            ClientGrant(
                user_id=user.id,
                issuer=issuer,
                client_id=client,
                tools=["wger_log_set", "recipes_get", "wger_delete_routine", "fitness_log_set"],
            )
        )
        session.add_all(
            [
                UserToolSetting(user_id=user.id, tool_name="wger_delete_routine", tier="low"),
                UserToolSetting(user_id=user.id, tool_name="wger_log_set", tier="medium"),
                # Already holds an override under the new name: the new one wins.
                UserToolSetting(user_id=user.id, tool_name="fitness_log_set", tier="low"),
                UserToolSetting(user_id=other.id, tool_name="wger_log_set", tier="medium"),
            ]
        )
        session.flush()
        migration = _load(session)

        migration.upgrade()
        session.expire_all()
        grant = session.scalars(select(ClientGrant).filter_by(client_id=client)).one()
        assert sorted(grant.tools) == ["fitness_delete_routine", "fitness_log_set", "recipes_get"]
        mine = {
            s.tool_name: s.tier
            for s in session.scalars(select(UserToolSetting).filter_by(user_id=user.id))
        }
        assert mine == {"fitness_delete_routine": "low", "fitness_log_set": "low"}
        theirs = session.scalars(select(UserToolSetting).filter_by(user_id=other.id)).one()
        assert (theirs.tool_name, theirs.tier) == ("fitness_log_set", "medium")

        migration.downgrade()
        session.expire_all()
        grant = session.scalars(select(ClientGrant).filter_by(client_id=client)).one()
        assert sorted(grant.tools) == ["recipes_get", "wger_delete_routine", "wger_log_set"]

        session.query(ClientGrant).filter_by(client_id=client).delete()
        session.query(UserToolSetting).filter(
            UserToolSetting.user_id.in_([user.id, other.id])
        ).delete()
