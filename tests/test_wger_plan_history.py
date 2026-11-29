"""Rebalancing never rewrites the past: for every operation the persisted state is checked.

A routine with logged sets is changed in each supported way, then wger's own schedule is read
back: every week before the first changed one must show exactly the prescription it showed before,
and the logged sets must be untouched and still point at what they were logged against.
"""

from __future__ import annotations

import copy
from datetime import timedelta

import pytest

from tests.test_wger_plan_rebalance import (
    EVIDENCE,
    START,
    TODAY,
    all_configs,
    bench,
    configs,
    entry_ids,
    key,
    make_plan,
    rebalance,
    revisions,
    sequence,
    squat,
    update_weight,
)


def prescribed(env, rid, *, before=None, from_date=None):
    """What wger prescribes per date: ``{date: (day_id, [(entry, exercise, sets, ...)])}``.

    Entries with 0 sets are left out: they are "not part of that workout".
    """
    out = {}
    for item in sequence(env, rid):
        if before is not None and item["date"] >= before:
            continue
        if from_date is not None and item["date"] < from_date:
            continue
        rows = sorted(
            (s["slot_entry_id"], s["exercise"], s["sets"], s["weight"], s["repetitions"], s["rir"])
            for slot in item["slots"]
            for s in slot["sets"]
            if s["sets"]
        )
        out[item["date"]] = (item["day"]["id"], rows)
    return out


def log_history(env, rid, plan):
    """Two weeks of completed Upper days (bench) and one Lower day, as real linked logs."""
    ids = entry_ids(plan)
    world = env.world("alice")
    for offset, iteration in ((14, 1), (7, 2), (0, 3)):
        when = (TODAY - timedelta(days=offset)).isoformat()
        world.add_log(
            when, 1, 8, 80, routine=rid, slot_entry=ids[("Upper", 1)], iteration=iteration
        )
        world.add_log(
            when, 2, 5, 100, routine=rid, slot_entry=ids[("Upper", 2)], iteration=iteration
        )
    return ids


def progression_plan(env):
    plan = make_plan(
        env,
        progression=[
            {"effective_iteration": 5, "sets": 5, "weight": 90},
            {"effective_iteration": 7, "weight": 95},
        ],
    )
    return plan


CHANGES = {
    "update_prescription": lambda ids, d: [update_weight(ids[("Upper", 1)], 85)],
    "update_progression": lambda ids, d: [
        {
            "operation": "update_progression",
            "slot_entry_id": ids[("Upper", 1)],
            "progression": [{"effective_iteration": 6, "weight": 92.5}],
        }
    ],
    "substitute_exercise": lambda ids, d: [
        {
            "operation": "substitute_exercise",
            "slot_entry_id": ids[("Upper", 1)],
            "exercise_id": 3,
            "prescription": {"weight": 60},
        }
    ],
    "add_exercise": lambda ids, d: [
        {
            "operation": "add_exercise",
            "day_id": d["Upper"],
            "exercise_id": 3,
            "prescription": {"sets": 3, "min_reps": 10, "weight": 50},
        }
    ],
    "remove_exercise": lambda ids, d: [
        {"operation": "remove_exercise", "slot_entry_id": ids[("Upper", 2)]}
    ],
    "reorder_exercise": lambda ids, d: [
        {"operation": "reorder_exercise", "slot_entry_id": ids[("Upper", 2)], "position": 1}
    ],
    "update_schedule": lambda ids, d: [
        {
            "operation": "update_schedule",
            "day_id": d["Upper"],
            "schedule": {"day_name": "Push"},
        }
    ],
}


@pytest.mark.parametrize("operation", sorted(CHANGES))
def test_past_weeks_and_logs_are_identical_after_every_operation(env, operation):
    plan = progression_plan(env)
    rid = plan["routine_id"]
    ids = log_history(env, rid, plan)
    days = {d["name"]: d["day_id"] for d in plan["days"] if not d["generated"]}
    world = env.world("alice")
    logs = copy.deepcopy(world.logs)
    past = prescribed(env, rid, before=TODAY.isoformat())
    today_and_before = prescribed(env, rid, before=(TODAY + timedelta(days=1)).isoformat())
    assert past and any(rows for _day, rows in past.values())

    out = rebalance(env, rid, changes=CHANGES[operation](ids, days))

    assert out["status"] == "applied", out
    assert prescribed(env, rid, before=TODAY.isoformat()) == past
    # today's workout already has logged sets: it is history too, the change starts after it
    assert prescribed(env, rid, before=(TODAY + timedelta(days=1)).isoformat()) == today_and_before
    assert all(a["iteration"] >= 4 for a in out["applied_changes"] if a["iteration"])
    assert world.logs == logs  # every logged set is exactly as it was
    assert {log["slot_entry"] for log in world.logs} <= set(world.entries)  # none orphaned


def test_substituting_a_logged_exercise_keeps_the_old_entry_for_its_history(env):
    plan = make_plan(env)
    rid = plan["routine_id"]
    ids = log_history(env, rid, plan)
    old = ids[("Upper", 1)]
    world = env.world("alice")
    future = TODAY + timedelta(days=7)  # iteration 4 of the Upper day
    before_future = prescribed(env, rid, from_date=future.isoformat())

    out = rebalance(
        env,
        rid,
        changes=[
            {
                "operation": "substitute_exercise",
                "slot_entry_id": old,
                "exercise_id": 3,
                "prescription": {"weight": 60},
            }
        ],
    )
    applied = out["applied_changes"][0]
    new = applied["slot_entry_id"]
    assert applied["replaces_slot_entry_id"] == old and new != old
    assert world.entries[old]["exercise"] == 1  # the old entry still means what it meant
    assert world.entries[new]["exercise"] == 3
    assert world.entries[new]["slot"] == world.entries[old]["slot"]  # same slot: a superset stays
    assert {log["slot_entry"] for log in world.logs if log["exercise"] == 1} == {old}
    assert configs(env, old, "sets")[4] == 0  # retired from the first changed week
    assert configs(env, new, "sets") == {1: 0, 4: 4}  # hidden before, then the same 4 sets
    assert configs(env, new, "weight") == {4: "60"}
    assert configs(env, new, "repetitions") == {4: "6"} and configs(env, new, "rir") == {4: "2"}

    after = prescribed(env, rid, from_date=future.isoformat())
    day_id, rows = after[future.isoformat()]
    assert {(r[0], r[1]) for r in rows} == {(new, 3), (ids[("Upper", 2)], 2)}
    assert before_future[future.isoformat()][1][0][1] == 1  # it was exercise 1 before
    assert any("keeps its exercise up to iteration 3" in w for w in out["validation_warnings"])


def test_substituting_without_history_edits_the_entry_in_place(env):
    plan = make_plan(env)  # nothing logged
    rid, old = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    out = rebalance(
        env,
        rid,
        changes=[{"operation": "substitute_exercise", "slot_entry_id": old, "exercise_id": 3}],
    )
    assert out["applied_changes"][0]["slot_entry_id"] == old
    assert out["applied_changes"][0]["replaces_slot_entry_id"] is None
    assert env.world("alice").entries[old]["exercise"] == 3


def test_a_retired_entry_is_not_brought_back_by_a_later_progression_step(env):
    plan = progression_plan(env)
    rid = plan["routine_id"]
    ids = log_history(env, rid, plan)
    bench_id = ids[("Upper", 1)]
    assert configs(env, bench_id, "sets") == {1: 4, 5: 5}
    out = rebalance(env, rid, changes=[{"operation": "remove_exercise", "slot_entry_id": bench_id}])
    assert out["status"] == "applied"
    assert configs(env, bench_id, "sets") == {1: 4, 4: 0}  # the step at 5 is gone too
    for date_, (_day, rows) in prescribed(env, rid, from_date=TODAY.isoformat()).items():
        if date_ > TODAY.isoformat():
            assert bench_id not in {r[0] for r in rows}, date_


def test_the_change_starts_at_effective_from_not_before(env):
    plan = make_plan(env)
    rid = plan["routine_id"]
    ids = log_history(env, rid, plan)
    past = prescribed(env, rid, before=(TODAY + timedelta(days=14)).isoformat())
    out = rebalance(
        env,
        rid,
        effective_from=(TODAY + timedelta(days=14)).isoformat(),
        changes=[
            {
                "operation": "substitute_exercise",
                "slot_entry_id": ids[("Upper", 1)],
                "exercise_id": 3,
            }
        ],
    )
    assert out["applied_changes"][0]["iteration"] == 5
    assert prescribed(env, rid, before=(TODAY + timedelta(days=14)).isoformat()) == past


def test_a_failure_while_substituting_leaves_wger_exactly_as_it_was(env):
    plan = make_plan(env)
    rid = plan["routine_id"]
    ids = log_history(env, rid, plan)
    world = env.world("alice")
    before = (copy.deepcopy(world.entries), all_configs(env), copy.deepcopy(world.logs))
    env.wger.fail("POST", r"weight-config", nth=1, status=500)  # the new entry's weight
    with pytest.raises(Exception) as exc:
        rebalance(
            env,
            rid,
            changes=[
                {
                    "operation": "substitute_exercise",
                    "slot_entry_id": ids[("Upper", 1)],
                    "exercise_id": 3,
                    "prescription": {"weight": 60},
                }
            ],
        )
    assert "undone" in str(exc.value)
    assert (world.entries, all_configs(env), world.logs) == before
    assert len(revisions(env)) == 1  # no revision was committed


def test_rolling_back_a_history_preserving_substitution_restores_the_plan(env):
    plan = make_plan(env)
    rid = plan["routine_id"]
    ids = log_history(env, rid, plan)
    world = env.world("alice")
    original = prescribed(env, rid, from_date=TODAY.isoformat())
    logs = copy.deepcopy(world.logs)
    rebalance(
        env,
        rid,
        changes=[
            {
                "operation": "substitute_exercise",
                "slot_entry_id": ids[("Upper", 1)],
                "exercise_id": 3,
            }
        ],
    )
    out = rebalance(env, rid, expected=2, rollback_to_version=1, reason="back to bench")
    assert out["status"] == "applied" and out["new_version"] == 3
    assert prescribed(env, rid, from_date=TODAY.isoformat()) == original
    assert world.logs == logs
    assert world.entries[ids[("Upper", 1)]]["exercise"] == 1
    assert [r["version"] for r in revisions(env)] == [1, 2, 3]


def test_the_revision_records_why_what_and_the_evidence_for_a_structural_change(env):
    plan = make_plan(env)
    rid = plan["routine_id"]
    ids = log_history(env, rid, plan)
    rebalance(
        env,
        rid,
        reason="shoulder pain on bench",
        changes=[
            {
                "operation": "substitute_exercise",
                "slot_entry_id": ids[("Upper", 1)],
                "exercise_id": 3,
                "reason": "pain",
            }
        ],
    )
    revision = revisions(env)[-1]
    assert revision["reason"] == "shoulder pain on bench"
    assert revision["evidence"] == [
        {
            "metric": "bench e1RM trend",
            "observed": 2.5,
            "unit": "%",
            "period_days": 28,
            "exercise_id": None,
            "note": None,
        }
    ]
    assert revision["applied_changes"][0]["replaces_slot_entry_id"] == ids[("Upper", 1)]
    assert revision["previous_version"] == 1 and revision["operation"] == "rebalance"
    assert key() and START and bench and squat and EVIDENCE  # imported helpers stay in use
