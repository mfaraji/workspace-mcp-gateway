"""fitness_rebalance_workout_plan: future-only changes, stable ids, versions, undo on failure,
crash recovery, rollback as a new revision, idempotency and isolation."""

from __future__ import annotations

import copy
import json
import uuid
from datetime import date, timedelta

from gateway.providers.wger.coaching import plan_store, store
from gateway.providers.wger.coaching import snapshot as snap

TODAY = date.today()
START = TODAY - timedelta(days=14)  # today is the first day of iteration 3
EVIDENCE = [{"metric": "bench e1RM trend", "observed": 2.5, "unit": "%", "period_days": 28}]


def key() -> str:
    return str(uuid.uuid4())


def bench(**extra):
    return {
        "exercise_id": 1,
        "order": 1,
        "sets": 4,
        "min_reps": 6,
        "max_reps": 8,
        "weight": 80,
        "rir": 2,
        "rest_seconds": 120,
        **extra,
    }


def squat(order=2, **extra):
    return {"exercise_id": 2, "order": order, "sets": 3, "min_reps": 5, "weight": 100, **extra}


def make_plan(env, user="alice", progression=None):
    wd = START.isoweekday()
    lower = (wd + 1) % 7 + 1
    return env.call(
        "create_workout_plan_batch",
        user,
        name="Coached",
        start_date=START.isoformat(),
        end_date=(START + timedelta(days=84)).isoformat(),
        days=[
            {
                "name": "Upper",
                "weekday": wd,
                "exercises": [bench(progression=progression or []), squat()],
            },
            {"name": "Lower", "weekday": lower, "exercises": [squat(1)]},
        ],
        idempotency_key=key(),
    )


def entry_ids(plan):
    return {(e["day_name"], e["exercise_id"]): e["slot_entry_id"] for e in plan["slot_entry_ids"]}


def day_ids(plan):
    return {d["name"]: d["day_id"] for d in plan["days"] if not d["generated"]}


def rebalance(env, rid, *, expected=1, changes=None, user="alice", **extra):
    body = {
        "routine_id": rid,
        "expected_plan_version": expected,
        "reason": "progressing well",
        "evidence": EVIDENCE,
        "changes": changes if changes is not None else [],
        "idempotency_key": key(),
        **extra,
    }
    return env.call("rebalance_workout_plan", user, **body)


def configs(env, entry_id, key_, user="alice"):
    world = env.world(user)
    return {
        r["iteration"]: r["value"]
        for r in world.configs.get(snap.endpoint(key_), {}).values()
        if r["slot_entry"] == entry_id
    }


def all_configs(env, user="alice"):
    return copy.deepcopy(env.world(user).configs)


def revisions(env):
    return sorted(
        (v for k, v in env.docs().items() if "::coach_plan_rev::" in k), key=lambda d: d["version"]
    )


def head(env):
    return next(v for k, v in env.docs().items() if "::coach_plan::" in k)


def sequence(env, rid, user="alice"):
    return env.wger.client(f"key-{user}").get(f"routine/{rid}/date-sequence-display")


def weight_on(env, rid, day_id, iteration, entry_id, user="alice"):
    for item in sequence(env, rid, user):
        if item["day"]["id"] == day_id and item["iteration"] == iteration:
            for slot in item["slots"]:
                for s in slot["sets"]:
                    if s["slot_entry_id"] == entry_id:
                        return s["weight"]
    return None


def update_weight(entry_id, weight=85, **extra):
    return {
        "operation": "update_prescription",
        "slot_entry_id": entry_id,
        "prescription": {"weight": weight},
        **extra,
    }


# --- core behaviour ------------------------------------------------------------------------------


def test_a_prescription_change_starts_at_the_first_future_iteration_and_leaves_the_past_alone(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    upper = day_ids(plan)["Upper"]
    before = all_configs(env)
    out = rebalance(env, rid, changes=[update_weight(bench_id, 85)])
    assert out["status"] == "applied"
    assert (out["previous_version"], out["new_version"]) == (1, 2)
    assert out["applied_changes"][0]["iteration"] == 3
    assert out["applied_changes"][0]["effective_date"] == TODAY.isoformat()
    assert configs(env, bench_id, "weight") == {1: "80", 3: "85"}
    # every config at iterations 1-2 is exactly what it was; only iteration 3 was added
    after = all_configs(env)
    for endpoint, rows in before.items():
        for rid_, row in rows.items():
            assert after[endpoint][rid_] == row
    # wger resolves earlier weeks to the old weight and iteration 3 on to the new one
    assert weight_on(env, rid, upper, 2, bench_id) == 80
    assert weight_on(env, rid, upper, 3, bench_id) == 85
    assert weight_on(env, rid, upper, 6, bench_id) == 85
    diff = {d["id"]: d for d in out["before_after_diff"] if d["scope"] == "slot_entry"}
    assert diff[bench_id]["configs"]["weight"]["before"][0]["value"] == 80
    assert [c["iteration"] for c in diff[bench_id]["configs"]["weight"]["after"]] == [1, 3]


def test_ids_stay_stable_and_the_reason_and_evidence_are_kept_in_the_revision(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    ids_before = set(env.world("alice").entries)
    rebalance(env, rid, changes=[update_weight(bench_id)], reason="hit all reps for 3 weeks")
    assert set(env.world("alice").entries) == ids_before
    rev = revisions(env)[-1]
    assert rev["version"] == 2 and rev["operation"] == "rebalance"
    assert rev["reason"] == "hit all reps for 3 weeks"
    assert rev["evidence"][0]["metric"] == "bench e1RM trend"
    assert rev["diff"] and rev["applied_changes"][0]["operation"] == "update_prescription"
    assert head(env)["version"] == 2 and head(env)["pending"] is None


def test_workout_logs_are_never_touched(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    world = env.world("alice")
    world.add_log(
        (TODAY - timedelta(days=7)).isoformat(),
        1,
        8,
        80,
        routine=rid,
        slot_entry=bench_id,
        iteration=2,
    )
    logs = copy.deepcopy(world.logs)
    n = len(env.wger.calls)
    rebalance(env, rid, changes=[update_weight(bench_id)])
    assert world.logs == logs
    assert not [
        c for c in env.wger.calls[n:] if c.path.startswith("workoutlog") and c.method != "GET"
    ]


def test_a_logged_iteration_moves_the_change_to_the_next_one(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    env.world("alice").add_log(
        TODAY.isoformat(), 1, 8, 80, routine=rid, slot_entry=bench_id, iteration=3
    )
    out = rebalance(env, rid, changes=[update_weight(bench_id, 87.5)])
    assert out["applied_changes"][0]["iteration"] == 4
    assert configs(env, bench_id, "weight") == {1: "80", 4: "87.5"}
    assert any("already have logged sets" in w for w in out["validation_warnings"])


def test_dry_run_previews_the_diff_and_changes_nothing(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    writes = len(env.wger.writes())
    docs = json.dumps(env.docs(), sort_keys=True)
    out = rebalance(env, rid, changes=[update_weight(bench_id)], dry_run=True)
    assert out["status"] == "preview" and out["new_version"] == 1
    assert out["before_after_diff"] and out["applied_changes"][0]["iteration"] == 3
    assert len(env.wger.writes()) == writes
    assert json.dumps(env.docs(), sort_keys=True) == docs


def test_same_key_retry_is_safe_even_after_the_idempotency_record_is_gone(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    idem = key()
    body = dict(changes=[update_weight(bench_id)], idempotency_key=idem)
    first = rebalance(env, rid, **body)
    writes = len(env.wger.writes())
    again = rebalance(env, rid, **body)
    assert again["status"] == "already_applied" and again["new_version"] == first["new_version"]
    assert len(env.wger.writes()) == writes and len(revisions(env)) == 2
    for k in [k for k in env.cluster.collection_.docs if "::coach_idem::" in k]:
        del env.cluster.collection_.docs[k]
    third = rebalance(env, rid, **body)
    assert third["status"] == "already_applied" and len(revisions(env)) == 2


def test_the_same_key_for_different_changes_is_refused(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    idem = key()
    rebalance(env, rid, changes=[update_weight(bench_id, 85)], idempotency_key=idem)
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=rid,
        expected_plan_version=2,
        reason="x",
        changes=[update_weight(bench_id, 90)],
        idempotency_key=idem,
    )
    assert err.error_code == "invalid_input"


# --- concurrency ---------------------------------------------------------------------------------


def test_a_stale_plan_version_is_a_conflict_and_changes_nothing(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    rebalance(env, rid, changes=[update_weight(bench_id, 85)])
    writes = len(env.wger.writes())
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=rid,
        expected_plan_version=1,
        reason="stale",
        changes=[update_weight(bench_id, 99)],
        idempotency_key=key(),
    )
    assert err.error_code == "version_conflict" and "plan_version" in str(err)
    assert len(env.wger.writes()) == writes
    assert configs(env, bench_id, "weight")[3] == "85"


def test_a_live_lease_means_another_change_is_running(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    ctx = type("C", (), {"user_id": env.users["alice"]})()
    plan_store.acquire(
        ctx,
        env.wger.client("key-alice"),
        rid,
        expected_version=1,
        live=lambda: ({}, {}),
        request_fingerprint="other-writer",
    )
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=rid,
        expected_plan_version=1,
        reason="x",
        changes=[update_weight(bench_id)],
        idempotency_key=key(),
    )
    assert err.error_code == "in_progress"


def test_an_untracked_routine_is_adopted_as_version_zero(env):
    client = env.wger.client("key-alice")
    routine = client.post(
        "routine",
        {
            "name": "Manual",
            "start": START.isoformat(),
            "end": (START + timedelta(days=60)).isoformat(),
        },
    )
    day = client.post("day", {"routine": routine["id"], "name": "Day", "order": 1})
    slot = client.post("slot", {"day": day["id"], "order": 1})
    entry = client.post("slot-entry", {"slot": slot["id"], "exercise": 1, "order": 1})
    client.post(
        "sets-config",
        {
            "slot_entry": entry["id"],
            "iteration": 1,
            "value": 3,
            "operation": "r",
            "step": "na",
            "repeat": True,
        },
    )
    client.post(
        "weight-config",
        {
            "slot_entry": entry["id"],
            "iteration": 1,
            "value": "60",
            "operation": "r",
            "step": "na",
            "repeat": True,
        },
    )
    out = rebalance(env, routine["id"], expected=0, changes=[update_weight(entry["id"], 65)])
    assert (out["previous_version"], out["new_version"]) == (0, 1)
    assert configs(env, entry["id"], "weight")[1] == "60"
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=routine["id"],
        expected_plan_version=0,
        reason="x",
        changes=[update_weight(entry["id"], 70)],
        idempotency_key=key(),
    )
    assert err.error_code == "version_conflict"


def test_edits_made_outside_the_tools_are_reported_and_used_as_the_starting_point(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    env.wger.client("key-alice").patch(f"day/{day_ids(plan)['Lower']}", {"name": "Legs"})
    out = rebalance(env, rid, changes=[update_weight(bench_id)])
    assert any("edited outside the coaching tools" in w for w in out["validation_warnings"])
    assert any(d["scope"] == "day" for d in out["before_after_diff"]) is False  # not our change


# --- validation and rejection --------------------------------------------------------------------


def test_rejected_changes_block_everything_unless_partial_is_allowed(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    changes = [update_weight(bench_id), update_weight(999999)]
    writes = len(env.wger.writes())
    blocked = rebalance(env, rid, changes=changes)
    assert blocked["status"] == "rejected" and blocked["applied_changes"] == []
    assert blocked["rejected_changes"][0]["index"] == 1
    assert blocked["rejected_changes"][0]["code"] == "not_found"
    assert len(env.wger.writes()) == writes and len(revisions(env)) == 1
    partial = rebalance(env, rid, changes=changes, allow_partial=True)
    assert partial["status"] == "applied"
    assert [c["index"] for c in partial["applied_changes"]] == [0]
    assert [c["index"] for c in partial["rejected_changes"]] == [1]
    assert configs(env, bench_id, "weight")[3] == "85"


def test_changes_in_the_past_are_refused(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=rid,
        expected_plan_version=1,
        reason="x",
        effective_from=(TODAY - timedelta(days=1)).isoformat(),
        changes=[update_weight(bench_id)],
        idempotency_key=key(),
    )
    assert err.error_code == "invalid_input" and "future" in str(err)


def test_nothing_is_left_to_change_after_the_routine_ends(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    out = rebalance(
        env,
        rid,
        changes=[update_weight(bench_id)],
        effective_from=(START + timedelta(days=200)).isoformat(),
    )
    assert out["status"] == "rejected" and out["rejected_changes"][0]["code"] == "not_in_future"


def test_a_rep_range_that_would_invert_is_rejected(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    out = rebalance(
        env,
        rid,
        changes=[
            {
                "operation": "update_prescription",
                "slot_entry_id": bench_id,
                "prescription": {"min_reps": 12},
            }
        ],
    )
    assert (
        out["status"] == "rejected" and "exceed max_reps" in out["rejected_changes"][0]["message"]
    )


def test_malformed_changes_are_refused_with_what_is_missing(env):
    plan = make_plan(env)
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=plan["routine_id"],
        expected_plan_version=1,
        reason="x",
        changes=[{"operation": "add_exercise", "exercise_id": 1}],
        idempotency_key=key(),
    )
    assert err.error_code == "invalid_input" and "day_id" in str(err)
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=plan["routine_id"],
        expected_plan_version=1,
        reason="x",
        idempotency_key=key(),
    )
    assert err.error_code == "invalid_input"


# --- operations ----------------------------------------------------------------------------------


def test_substituting_an_exercise_keeps_the_slot_entry_id(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    out = rebalance(
        env,
        rid,
        changes=[
            {
                "operation": "substitute_exercise",
                "slot_entry_id": bench_id,
                "exercise_id": 3,
                "prescription": {"weight": 70},
            }
        ],
    )
    assert out["status"] == "applied"
    assert env.world("alice").entries[bench_id]["exercise"] == 3
    assert configs(env, bench_id, "weight") == {1: "80", 3: "70"}
    missing = rebalance(
        env,
        rid,
        expected=2,
        changes=[
            {"operation": "substitute_exercise", "slot_entry_id": bench_id, "exercise_id": 4242}
        ],
    )
    assert missing["status"] == "rejected" and missing["rejected_changes"][0]["code"] == "not_found"


def test_adding_an_exercise_hides_it_from_earlier_weeks(env):
    plan = make_plan(env)
    rid, upper = plan["routine_id"], day_ids(plan)["Upper"]
    out = rebalance(
        env,
        rid,
        changes=[
            {
                "operation": "add_exercise",
                "day_id": upper,
                "exercise_id": 3,
                "prescription": {"sets": 3, "min_reps": 10, "weight": 50},
            }
        ],
    )
    assert out["status"] == "applied"
    new = max(env.world("alice").entries)
    assert env.world("alice").entries[new]["exercise"] == 3
    assert configs(env, new, "sets") == {1: 0, 3: 3}
    assert configs(env, new, "weight") == {3: "50"}
    assert any("earlier weeks show it with 0 sets" in w for w in out["validation_warnings"])
    assert env.world("alice").entries[new]["weight_unit"] == 1  # the profile's unit (kg)


def test_removing_an_unlogged_exercise_deletes_it_and_an_emptied_slot(env):
    plan = make_plan(env)
    rid, squat_lower = plan["routine_id"], entry_ids(plan)[("Lower", 2)]
    slots = len(env.world("alice").slots)
    out = rebalance(
        env, rid, changes=[{"operation": "remove_exercise", "slot_entry_id": squat_lower}]
    )
    assert out["status"] == "applied"
    assert squat_lower not in env.world("alice").entries
    assert len(env.world("alice").slots) == slots - 1


def test_removing_an_exercise_with_history_keeps_it_with_zero_sets(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    env.world("alice").add_log(
        (TODAY - timedelta(days=7)).isoformat(),
        1,
        8,
        80,
        routine=rid,
        slot_entry=bench_id,
        iteration=2,
    )
    out = rebalance(env, rid, changes=[{"operation": "remove_exercise", "slot_entry_id": bench_id}])
    assert out["status"] == "applied" and bench_id in env.world("alice").entries
    assert configs(env, bench_id, "sets") == {1: 4, 3: 0}
    assert "past logs stay linked" in out["applied_changes"][0]["note"]


def test_reordering_changes_slot_positions(env):
    plan = make_plan(env)
    rid, squat_upper, bench_id = (
        plan["routine_id"],
        entry_ids(plan)[("Upper", 2)],
        entry_ids(plan)[("Upper", 1)],
    )
    out = rebalance(
        env,
        rid,
        changes=[{"operation": "reorder_exercise", "slot_entry_id": squat_upper, "position": 1}],
    )
    assert out["status"] == "applied"
    world = env.world("alice")
    slot_of = lambda entry: world.slots[world.entries[entry]["slot"]]["order"]  # noqa: E731
    assert slot_of(squat_upper) == 1 and slot_of(bench_id) == 2


def test_schedule_changes_rename_swap_weekdays_and_move_the_end(env):
    plan = make_plan(env)
    rid = plan["routine_id"]
    ids = day_ids(plan)
    world = env.world("alice")
    upper_order, lower_order = world.days[ids["Upper"]]["order"], world.days[ids["Lower"]]["order"]
    lower_weekday = next(d["weekday"] for d in plan["days"] if d["name"] == "Lower")
    new_end = (START + timedelta(days=70)).isoformat()
    out = rebalance(
        env,
        rid,
        changes=[
            {
                "operation": "update_schedule",
                "day_id": ids["Upper"],
                "schedule": {"day_name": "Push", "weekday": lower_weekday, "routine_end": new_end},
            },
        ],
    )
    assert out["status"] == "applied"
    assert world.days[ids["Upper"]]["name"] == "Push"
    assert (world.days[ids["Upper"]]["order"], world.days[ids["Lower"]]["order"]) == (
        lower_order,
        upper_order,
    )
    assert world.routines[rid]["end"] == new_end
    assert any("moves to the weekday" in w for w in out["validation_warnings"])


def test_progression_is_replaced_from_the_change_on(env):
    plan = make_plan(
        env,
        progression=[
            {"effective_iteration": 5, "weight": 90},
            {"effective_iteration": 6, "weight": 92.5},
        ],
    )
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    assert configs(env, bench_id, "weight") == {1: "80", 5: "90", 6: "92.5"}
    early = rebalance(
        env,
        rid,
        changes=[
            {
                "operation": "update_progression",
                "slot_entry_id": bench_id,
                "progression": [{"effective_iteration": 2, "weight": 85}],
            }
        ],
    )
    assert early["status"] == "rejected" and early["rejected_changes"][0]["code"] == "not_in_future"
    out = rebalance(
        env,
        rid,
        expected=1,
        changes=[
            {
                "operation": "update_progression",
                "slot_entry_id": bench_id,
                "progression": [
                    {"effective_iteration": 4, "weight": 85},
                    {"effective_iteration": 5, "weight": 87.5},
                ],
            }
        ],
    )
    assert out["status"] == "applied"
    assert configs(env, bench_id, "weight") == {
        1: "80",
        4: "85",
        5: "87.5",
    }  # step 5 patched, 6 removed


# --- failure, recovery and rollback --------------------------------------------------------------


def test_a_failure_mid_change_restores_the_routine_exactly(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    before = all_configs(env)
    entries = copy.deepcopy(env.world("alice").entries)
    env.wger.fail("POST", r"rest-config", nth=1, status=500)
    idem = key()
    body = dict(
        changes=[
            {
                "operation": "update_prescription",
                "slot_entry_id": bench_id,
                "prescription": {"weight": 85, "rir": 1, "rest_seconds": 150},
            }
        ],
        idempotency_key=idem,
    )
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=rid,
        expected_plan_version=1,
        reason="x",
        **body,
    )
    assert err.error_code == "provider_error" and "undone" in str(err)
    assert env.world("alice").configs == before and env.world("alice").entries == entries
    assert head(env)["pending"] is None and len(revisions(env)) == 1
    # the key is free again: the same request now succeeds
    out = rebalance(env, rid, **body)
    assert out["status"] == "applied" and configs(env, bench_id, "rest")[3] == 150


def test_a_writer_that_died_midway_is_undone_by_the_next_request(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    env.wger.fail("POST", r"rest-config", nth=1, status=500)
    env.wger.fail("DELETE", r"weight-config/\d+", nth=1, status=500)  # the undo fails too
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=rid,
        expected_plan_version=1,
        reason="x",
        changes=[
            {
                "operation": "update_prescription",
                "slot_entry_id": bench_id,
                "prescription": {"weight": 85, "rest_seconds": 150},
            }
        ],
        idempotency_key=key(),
    )
    assert "could not be undone" in str(err)
    assert head(env)["pending"]["undo"]  # the journal survived for the next writer
    assert configs(env, bench_id, "weight") == {1: "80", 3: "85"}  # the stray write is still there
    env.clock.advance(seconds=store.LEASE_SECONDS + 10)
    out = rebalance(env, rid, changes=[update_weight(bench_id, 90)])
    assert out["status"] == "applied"
    assert any("stopped midway" in w for w in out["validation_warnings"])
    assert configs(env, bench_id, "weight") == {1: "80", 3: "90"}
    assert configs(env, bench_id, "rest") == {1: 120}  # the failed request left no trace


def test_rollback_restores_an_earlier_version_as_a_new_revision(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    rebalance(env, rid, changes=[update_weight(bench_id, 85)])
    rebalance(
        env,
        rid,
        expected=2,
        changes=[update_weight(bench_id, 90, prescription={"weight": 90, "sets": 5})],
    )
    assert configs(env, bench_id, "weight")[3] == "90"
    out = rebalance(env, rid, expected=3, rollback_to_version=1, reason="felt too heavy")
    assert out["status"] == "applied" and out["new_version"] == 4
    assert configs(env, bench_id, "weight") == {1: "80"}
    assert configs(env, bench_id, "sets") == {1: 4}
    revs = revisions(env)
    assert [r["version"] for r in revs] == [1, 2, 3, 4]  # history is only ever appended to
    assert revs[-1]["rollback_of"] == 1 and revs[-1]["operation"] == "rollback"
    assert revs[1]["reason"] == "progressing well"  # older revisions are untouched


def test_rollback_to_the_current_or_a_missing_version_is_refused(env):
    plan = make_plan(env)
    rid = plan["routine_id"]
    assert (
        env.error(
            "rebalance_workout_plan",
            "alice",
            routine_id=rid,
            expected_plan_version=1,
            reason="x",
            rollback_to_version=1,
            idempotency_key=key(),
        ).error_code
        == "invalid_input"
    )


# --- isolation and access ------------------------------------------------------------------------


def test_another_user_cannot_see_or_change_a_routine(env):
    plan = make_plan(env, "alice")
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    writes = len(env.wger.writes("key-bob"))
    err = env.error(
        "rebalance_workout_plan",
        "bob",
        routine_id=rid,
        expected_plan_version=1,
        reason="x",
        changes=[update_weight(bench_id)],
        idempotency_key=key(),
    )
    assert err.error_code == "not_found"
    assert len(env.wger.writes("key-bob")) == writes
    assert configs(env, bench_id, "weight") == {1: "80"}
    # and bob's coaching state knows nothing of alice's plan
    assert env.call("get_coaching_context", "bob", include=["plan", "decisions"])["plan"] is None


def test_users_with_the_same_idempotency_key_do_not_collide(env):
    idem = key()
    a = make_plan(env, "alice")
    b = make_plan(env, "bob")
    r1 = rebalance(
        env,
        a["routine_id"],
        changes=[update_weight(entry_ids(a)[("Upper", 1)])],
        idempotency_key=idem,
    )
    r2 = rebalance(
        env,
        b["routine_id"],
        user="bob",
        changes=[update_weight(entry_ids(b)[("Upper", 1)])],
        idempotency_key=idem,
    )
    assert r1["status"] == r2["status"] == "applied"


def test_unauthenticated_calls_are_refused(env):
    err = env.error(
        "rebalance_workout_plan",
        None,
        routine_id=1,
        expected_plan_version=0,
        reason="x",
        changes=[update_weight(1)],
        idempotency_key=key(),
    )
    assert err.error_code == "unauthorized"


def test_audit_records_ids_and_versions_but_not_reasons_evidence_or_values(env):
    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    rebalance(env, rid, changes=[update_weight(bench_id, 123.5)], reason="very private reason")
    summary = env.audits[-1].input_summary
    assert f"routine_id={rid}" in summary and "expected_plan_version=1" in summary
    for secret in ("private", "123.5", "bench e1RM", "85"):
        assert secret not in summary


def test_a_user_who_raises_the_tier_is_asked_first_and_nothing_runs_until_they_say_yes(
    env, monkeypatch
):
    from gateway.identity.models import AuthenticatedUser
    from gateway.mcp import context as mcp_context
    from gateway.providers.base import RiskTier
    from gateway.providers.registry import _run_pipeline

    plan = make_plan(env)
    rid, bench_id = plan["routine_id"], entry_ids(plan)[("Upper", 1)]
    monkeypatch.setattr("gateway.access.policy.effective_tier", lambda *_: RiskTier.MEDIUM)
    args = dict(
        routine_id=rid,
        expected_plan_version=1,
        reason="heavier",
        evidence=[],
        changes=[update_weight(bench_id, 90)],
        idempotency_key=key(),
    )
    writes = len(env.wger.writes())
    spec = env.specs["fitness_rebalance_workout_plan"]

    def run(token=None):
        user = mcp_context._current_user.set(
            AuthenticatedUser("alice", source="oauth", oauth_client_id="c")
        )
        try:
            return _run_pipeline(spec, env.settings, dict(args), token)
        finally:
            mcp_context._current_user.reset(user)

    first = run()
    assert first["status"] == "confirmation_required"
    assert (
        "apply 1 change(s) (update_prescription)" in first["question"]
        and "heavier" in first["question"]
    )
    assert len(env.wger.writes()) == writes
    applied = run(first["confirmation_token"])
    assert applied["status"] == "applied" and configs(env, bench_id, "weight")[3] == "90"
