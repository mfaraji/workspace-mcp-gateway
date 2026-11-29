"""The coaching tools over a real MCP invocation: advertised schema == what is enforced.

These go through ``MCPServer.call_tool`` (argument validation, then the pipeline), not the
pipeline alone: the MCP layer builds its own argument model, and that is where an optional field
once became required. Omitted, ``null`` and empty values are covered for every optional field.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager

import pytest
from mcp.server.mcpserver.exceptions import ToolError as McpToolError

from gateway.identity.models import AuthenticatedUser
from gateway.mcp import context as mcp_context
from gateway.mcp.server import build_mcp, product_tool_filter
from tests.test_wger_plan_rebalance import bench, make_plan

COACHING = (
    "fitness_get_coaching_context",
    "fitness_save_coaching_strategy",
    "fitness_log_checkin",
    "fitness_create_workout_plan_batch",
    "fitness_rebalance_workout_plan",
)


def key() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def mcp(env):
    return build_mcp(env.settings, product_tool_filter("fitness"))


@contextmanager
def as_user(name="alice"):
    token = mcp_context._current_user.set(
        AuthenticatedUser(name, source="oauth", oauth_client_id="test-client")
    )
    try:
        yield
    finally:
        mcp_context._current_user.reset(token)


async def call(mcp, tool, args, user="alice"):
    with as_user(user):
        result = await mcp.call_tool(tool, args)
    assert not result.is_error
    return json.loads(result.content[0].text)


async def refused(mcp, tool, args, user="alice") -> str:
    with as_user(user), pytest.raises(McpToolError) as exc:
        await mcp.call_tool(tool, args)
    return str(exc.value)


# --- the advertised schema is what MCP enforces ---------------------------------------------------


async def test_every_fitness_tool_requires_exactly_what_its_schema_says(mcp):
    """No tool may enforce a required field its schema calls optional (or the reverse)."""
    tools = mcp._tool_manager._tools  # the whole mount, whatever this user is granted
    assert len(tools) > 90
    mismatched = {}
    for name, tool in tools.items():
        enforced = {
            n for n, f in tool.fn_metadata.arg_model.model_fields.items() if f.is_required()
        }
        advertised = set(tool.parameters.get("required") or [])
        if enforced != advertised:
            mismatched[name] = {"enforced": sorted(enforced), "advertised": sorted(advertised)}
    assert mismatched == {}


async def test_the_new_tools_advertise_the_optional_collections_as_optional(mcp):
    tools = mcp._tool_manager._tools
    strategy = tools["fitness_save_coaching_strategy"].parameters
    assert "clear_sections" in strategy["properties"]
    assert "clear_sections" not in strategy["required"]
    rebalance = tools["fitness_rebalance_workout_plan"].parameters
    assert "evidence" in rebalance["properties"] and "evidence" not in rebalance["required"]
    assert set(rebalance["required"]) == {
        "routine_id",
        "expected_plan_version",
        "reason",
        "idempotency_key",
    }
    assert set(strategy["required"]) == {"expected_version", "reason", "idempotency_key"}
    for name in COACHING:
        assert "confirmation_token" not in tools[name].parameters.get("required", [])


# --- omitted, null and empty mean the same thing --------------------------------------------------


async def test_strategy_without_the_optional_collections(env, mcp):
    first = await call(
        mcp,
        "fitness_save_coaching_strategy",
        {
            "expected_version": 0,
            "reason": "start",
            "idempotency_key": key(),
            "training_strategy": {"frequency_per_week": 3},
        },
    )
    assert (first["version"], first["status"]) == ("1", "created") or first["version"] == 1


async def test_strategy_null_empty_and_omitted_are_the_same_request(env, mcp):
    base = {"reason": "start", "training_strategy": {"frequency_per_week": 3}}
    nulls = {
        "clear_sections": None,
        "goals": None,
        "assessment": None,
        "adjustment_rules": None,
        "effective_from": None,
        "review_frequency_days": None,
        "cardio_strategy": None,
        "nutrition_strategy": None,
        "recovery_strategy": None,
        "confirmation_token": None,
    }
    for version, extra in enumerate(({}, nulls, {"clear_sections": []})):
        out = await call(
            mcp,
            "fitness_save_coaching_strategy",
            {**base, "expected_version": min(version, 1), "idempotency_key": key(), **extra},
        )
        # an identical request changes nothing, whichever way "no value" is spelled
        assert out["changed_sections"] == ([] if version else ["training_strategy"])
        assert out["status"] == ("unchanged" if version else "created")


async def test_strategy_null_for_a_section_means_leave_it_alone_not_clear_it(env, mcp):
    await call(
        mcp,
        "fitness_save_coaching_strategy",
        {
            "expected_version": 0,
            "reason": "start",
            "idempotency_key": key(),
            "training_strategy": {"frequency_per_week": 3},
            "recovery_strategy": {"sleep_hours": 8},
        },
    )
    out = await call(
        mcp,
        "fitness_save_coaching_strategy",
        {
            "expected_version": 1,
            "reason": "tweak",
            "idempotency_key": key(),
            "recovery_strategy": None,
            "training_strategy": {"frequency_per_week": 4},
        },
    )
    assert out["changed_sections"] == ["training_strategy"]
    ctx = await call(mcp, "fitness_get_coaching_context", {"include": ["strategy"]})
    assert ctx["strategy"]["recovery_strategy"]["sleep_hours"] == 8.0
    cleared = await call(
        mcp,
        "fitness_save_coaching_strategy",
        {
            "expected_version": 2,
            "reason": "drop it",
            "idempotency_key": key(),
            "clear_sections": ["recovery_strategy"],
        },
    )
    assert cleared["changed_sections"] == ["recovery_strategy"]


async def test_a_required_field_sent_as_null_is_still_refused(env, mcp):
    message = await refused(
        mcp,
        "fitness_save_coaching_strategy",
        {"expected_version": None, "reason": "x", "idempotency_key": key()},
    )
    assert "expected_version" in message
    message = await refused(
        mcp, "fitness_save_coaching_strategy", {"expected_version": 0, "idempotency_key": key()}
    )
    assert "reason" in message


async def test_rebalance_evidence_is_optional_whether_omitted_or_null(env, mcp):
    plan = make_plan(env)
    base = {
        "routine_id": plan["routine_id"],
        "expected_plan_version": 1,
        "reason": "bump",
        "dry_run": True,
        "changes": [
            {
                "operation": "update_prescription",
                "slot_entry_id": plan["slot_entry_ids"][0]["exercises"][0]["slot_entry_id"]
                if "exercises" in plan["slot_entry_ids"][0]
                else plan["slot_entry_ids"][0]["slot_entry_id"],
                "prescription": {"weight": 85},
            }
        ],
    }
    omitted = await call(mcp, "fitness_rebalance_workout_plan", {**base, "idempotency_key": key()})
    nulls = await call(
        mcp,
        "fitness_rebalance_workout_plan",
        {
            **base,
            "idempotency_key": key(),
            "evidence": None,
            "effective_from": None,
            "strategy_version": None,
            "rollback_to_version": None,
            "allow_partial": None,
        },
    )
    empty = await call(
        mcp,
        "fitness_rebalance_workout_plan",
        {**base, "idempotency_key": key(), "evidence": []},
    )
    assert omitted["status"] == nulls["status"] == empty["status"] == "preview"
    assert omitted["before_after_diff"] == nulls["before_after_diff"] == empty["before_after_diff"]


async def test_rebalance_still_needs_a_mode(env, mcp):
    plan = make_plan(env)
    message = await refused(
        mcp,
        "fitness_rebalance_workout_plan",
        {
            "routine_id": plan["routine_id"],
            "expected_plan_version": 1,
            "reason": "x",
            "idempotency_key": key(),
            "changes": None,
        },
    )
    assert "pass changes, rollback_to_version or adopt_existing" in message


async def test_create_plan_optional_fields_omitted_and_null(env, mcp):
    days = [{"name": "A", "exercises": [bench()], "weekday": None, "description": None}]
    omitted = await call(
        mcp,
        "fitness_create_workout_plan_batch",
        {
            "name": "Plan",
            "days": [{"name": "A", "exercises": [bench()]}],
            "dry_run": True,
            "idempotency_key": key(),
        },
    )
    nulls = await call(
        mcp,
        "fitness_create_workout_plan_batch",
        {
            "name": "Plan",
            "days": days,
            "dry_run": True,
            "idempotency_key": key(),
            "description": None,
            "strategy_id": None,
            "strategy_version": None,
            "start_date": None,
            "end_date": None,
        },
    )
    assert omitted["status"] == nulls["status"] == "preview"
    assert omitted["total_workouts"] == nulls["total_workouts"]


async def test_checkin_and_context_optionals_accept_null(env, mcp):
    out = await call(
        mcp,
        "fitness_log_checkin",
        {"sleep_hours": 7, "day": None, "stress": None, "notes": None, "clear_fields": None},
    )
    assert out["sleep_hours"] == 7.0 and out["created"] is True
    ctx = await call(
        mcp,
        "fitness_get_coaching_context",
        {"lookback_days": None, "include": None, "as_of": None, "timezone": None},
    )
    assert ctx["window"]["lookback_days"] == 28
    assert ctx["recovery"]["days_recorded"] == 1


async def test_a_smuggled_owner_never_reaches_the_tool_over_mcp(env, mcp):
    """MCPServer drops unknown fields, and the owner always comes from the caller's identity."""
    await call(mcp, "fitness_log_checkin", {"sleep_hours": 6}, user="bob")
    bob = str(env.users["bob"])
    ctx = await call(
        mcp,
        "fitness_get_coaching_context",
        {"include": ["recovery"], "owner_user_id": bob, "user_id": bob},
    )
    assert ctx["recovery"] is None  # alice sees none of bob's check-ins
    err = env.error("get_coaching_context", "alice", owner_user_id=bob)  # the pipeline refuses it
    assert err.error_code == "invalid_input"


async def test_a_null_inside_a_section_leaves_that_field_alone(env, mcp):
    await call(
        mcp,
        "fitness_save_coaching_strategy",
        {
            "expected_version": 0,
            "reason": "start",
            "idempotency_key": key(),
            "recovery_strategy": {"sleep_hours": 8, "notes": "wind down at 10"},
        },
    )
    out = await call(
        mcp,
        "fitness_save_coaching_strategy",
        {
            "expected_version": 1,
            "reason": "sleep",
            "idempotency_key": key(),
            "recovery_strategy": {"sleep_hours": 7.5, "notes": None, "deload_every_weeks": None},
        },
    )
    assert out["changed_sections"] == ["recovery_strategy"]
    ctx = await call(mcp, "fitness_get_coaching_context", {"include": ["strategy"]})
    recovery = ctx["strategy"]["recovery_strategy"]
    assert recovery["sleep_hours"] == 7.5 and recovery["notes"] == "wind down at 10"
