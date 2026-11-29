"""fitness_create_workout_plan_batch: validation first, atomic-looking creation on top of a
non-transactional API, compensation, idempotency and isolation."""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta

from gateway.providers.wger.coaching import snapshot as snap


def key() -> str:
    return str(uuid.uuid4())


def bench(order=1, **extra):
    return {
        "exercise_id": 1,
        "order": order,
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


def plan(**over):
    start = date.today()
    base = {
        "name": "Upper Lower",
        "start_date": start.isoformat(),
        "end_date": (start + timedelta(days=27)).isoformat(),
        "days": [
            {"name": "Upper", "exercises": [bench(), squat()]},
            {"name": "Rest", "is_rest": True},
            {"name": "Lower", "exercises": [squat(1)]},
        ],
        "idempotency_key": key(),
    }
    base.update(over)
    return base


def create(env, user="alice", **over):
    return env.call("create_workout_plan_batch", user, **plan(**over))


def test_dry_run_validates_and_previews_without_writing_anything(env):
    out = create(env, dry_run=True)
    assert out["status"] == "preview" and out["routine_id"] is None
    assert out["total_workouts"] == 19  # 9 full 3-day cycles (2 training each) + 1 training day
    assert [d["name"] for d in out["days"]] == ["Upper", "Rest", "Lower"]
    assert env.wger.writes() == []
    assert not [k for k in env.docs() if "coach_" in k]


def test_creates_the_whole_routine_privately_in_one_call(env):
    out = create(env)
    assert out["status"] == "created" and out["plan_version"] == 1
    rid = out["routine_id"]
    world = env.world("alice")
    routine = world.routines[rid]
    assert routine["is_public"] is False and routine["is_template"] is False
    assert len(world.days) == 3 and len(world.entries) == 3
    assert len(out["day_ids"]) == 3 and len(out["slot_entry_ids"]) == 3
    entry = next(e for e in out["slot_entry_ids"] if e["exercise_id"] == 1)
    configs = {
        key_: sorted(
            r["value"]
            for r in world.configs.get(snap.endpoint(key_), {}).values()
            if r["slot_entry"] == entry["slot_entry_id"]
        )
        for key_ in snap.CONFIG_KEYS
    }
    assert (
        configs["sets"] == [4]
        and configs["repetitions"] == ["6"]
        and configs["max_repetitions"] == ["8"]
    )
    assert configs["weight"] == ["80"] and configs["rir"] == ["2"] and configs["rest"] == [120]
    # the plan is recorded as version 1 with its strategy link
    assert any("coach_plan_rev" in k for k in env.docs())


def test_retry_with_the_same_key_never_creates_a_second_routine(env):
    body = plan()
    first = env.call("create_workout_plan_batch", "alice", **body)
    writes = len(env.wger.writes())
    again = env.call("create_workout_plan_batch", "alice", **body)
    assert again["status"] == "already_applied"
    assert again["routine_id"] == first["routine_id"]
    assert len(env.wger.writes()) == writes
    assert len(env.world("alice").routines) == 1


def test_the_same_key_for_a_different_plan_is_refused(env):
    idem = key()
    create(env, idempotency_key=idem)
    err = env.error(
        "create_workout_plan_batch", "alice", **plan(idempotency_key=idem, name="Other")
    )
    assert err.error_code == "invalid_input"


def test_every_problem_is_reported_and_nothing_is_written(env):
    bad = plan(
        days=[
            {"name": "Upper", "exercises": [bench(order=1), bench(order=1, exercise_id=999)]},
            {"name": "Rest day", "is_rest": True, "exercises": [squat()]},
            {"name": "Empty"},
            {
                "name": "Timed",
                "exercises": [{"exercise_id": 4, "order": 1, "sets": 3, "reps_unit": "seconds"}],
            },
        ],
    )
    err = env.error("create_workout_plan_batch", "alice", **bad)
    assert err.error_code == "invalid_input"
    message = str(err)
    for needle in (
        "same order",
        "rest day cannot have exercises",
        "has no exercises",
        "min_reps is required",
    ):
        assert needle in message, message
    assert env.wger.writes() == []
    assert not [k for k in env.docs() if "coach_" in k]


def test_unknown_exercise_ids_are_named(env):
    err = env.error(
        "create_workout_plan_batch",
        "alice",
        **plan(days=[{"name": "A", "exercises": [bench(exercise_id=777)]}]),
    )
    assert "777" in str(err) and "catalog" in str(err)
    assert env.wger.writes() == []


def test_schedule_limits_and_progression_arithmetic_are_checked_up_front(env):
    start = date.today()
    err = env.error(
        "create_workout_plan_batch",
        "alice",
        **plan(end_date=(start + timedelta(days=200)).isoformat()),
    )
    assert "at most 120 days" in str(err)
    err = env.error(
        "create_workout_plan_batch",
        "alice",
        **plan(
            days=[
                {
                    "name": "A",
                    "exercises": [bench(progression=[{"effective_iteration": 3, "min_reps": 10}])],
                }
            ]
        ),
    )
    assert "would exceed max_reps" in str(err)  # min 10 > max 8 at iteration 3
    assert env.wger.writes() == []


def test_weekdays_become_a_rotated_seven_day_cycle_with_rest_days(env):
    start = date.today()
    wd = start.isoweekday()
    mon, thu = wd, (wd + 1) % 7 + 1  # the start weekday and the day two days later
    out = create(
        env,
        days=[
            {"name": "Push", "weekday": mon, "exercises": [bench()]},
            {"name": "Legs", "weekday": thu, "exercises": [squat(1)]},
        ],
    )
    names = [d["name"] for d in out["days"]]
    assert names == ["Push", "Rest", "Legs", "Rest", "Rest", "Rest", "Rest"]
    assert out["days"][0]["weekday"] == mon
    assert [d["generated"] for d in out["days"]].count(True) == 5
    assert out["total_workouts"] == 8  # 28 days = 4 full weeks x 2
    assert len(env.world("alice").days) == 7


def test_supersets_unilateral_timed_cardio_and_bodyweight(env):
    out = create(
        env,
        days=[
            {
                "name": "Mixed",
                "exercises": [
                    bench(1, superset_group="A"),
                    {
                        "exercise_id": 3,
                        "order": 2,
                        "sets": 3,
                        "min_reps": 10,
                        "superset_group": "A",
                        "unilateral": True,
                    },
                    {
                        "exercise_id": 4,
                        "order": 3,
                        "sets": 3,
                        "min_reps": 45,
                        "reps_unit": "seconds",
                    },
                    {
                        "exercise_id": 5,
                        "order": 4,
                        "sets": 1,
                        "min_reps": 20,
                        "reps_unit": "minutes",
                        "rest_seconds": 0,
                    },
                    {
                        "exercise_id": 3,
                        "order": 5,
                        "sets": 3,
                        "min_reps": 12,
                    },  # bodyweight: no weight
                ],
            }
        ],
    )
    world = env.world("alice")
    slots_of = {}
    for entry in world.entries.values():
        slots_of.setdefault(entry["slot"], []).append(entry)
    assert sorted(len(v) for v in slots_of.values()) == [1, 1, 1, 2]  # one superset slot
    superset = next(v for v in slots_of.values() if len(v) == 2)
    assert {e["exercise"] for e in superset} == {1, 3}
    assert any("per side" in e.get("comment", "") for e in superset)
    timed = next(e for e in world.entries.values() if e["exercise"] == 4)
    assert timed["repetition_unit"] == 3  # seconds
    cardio = next(e for e in world.entries.values() if e["exercise"] == 5)
    assert cardio["repetition_unit"] == 4  # minutes
    bodyweight = [e for e in world.entries.values() if e["exercise"] == 3 and e["order"] == 1]
    weight_rows = {r["slot_entry"] for r in world.configs.get("weight-config", {}).values()}
    assert not any(
        e["id"] in weight_rows for e in bodyweight if "per side" not in e.get("comment", "")
    )
    assert out["status"] == "created"


def test_progression_steps_are_written_at_their_iteration(env):
    out = create(
        env,
        days=[
            {
                "name": "A",
                "exercises": [
                    bench(
                        progression=[
                            {"effective_iteration": 2, "weight": 82.5},
                            {"effective_iteration": 4, "weight": 85, "sets": 5},
                        ]
                    )
                ],
            }
        ],
    )
    world = env.world("alice")
    entry_id = out["slot_entry_ids"][0]["slot_entry_id"]
    weights = {
        r["iteration"]: r["value"]
        for r in world.configs["weight-config"].values()
        if r["slot_entry"] == entry_id
    }
    assert weights == {1: "80", 2: "82.5", 4: "85"}
    sets = {r["iteration"]: r["value"] for r in world.configs["sets-config"].values()}
    assert sets == {1: 4, 4: 5}
    assert all(r["repeat"] for r in world.configs["weight-config"].values())


def test_a_failure_part_way_removes_the_partial_routine_and_the_key_is_reusable(env):
    body = plan()
    env.wger.fail("POST", r"slot-entry", nth=2, status=500)
    err = env.error("create_workout_plan_batch", "alice", **body)
    assert err.error_code == "provider_error"
    assert "was removed" in str(err)
    world = env.world("alice")
    assert world.routines == {} and world.days == {} and world.entries == {}
    assert not [k for k in env.docs() if "coach_plan" in k]
    # nothing is left blocking: the same request now succeeds
    out = env.call("create_workout_plan_batch", "alice", **body)
    assert out["status"] == "created" and len(world.routines) == 1


def test_a_failed_cleanup_is_finished_by_the_retry(env):
    body = plan()
    env.wger.fail("POST", r"rest-config|rir-config", nth=1, status=500)
    env.wger.fail("DELETE", r"routine/\d+", nth=1, status=500)  # cleanup fails too
    err = env.error("create_workout_plan_batch", "alice", **body)
    assert "could not be removed" in str(err)
    world = env.world("alice")
    assert len(world.routines) == 1  # the orphan
    out = env.call("create_workout_plan_batch", "alice", **body)  # same key
    assert out["status"] == "created"
    assert len(world.routines) == 1  # orphan deleted, one good routine
    assert list(world.routines)[0] == out["routine_id"]


def test_a_request_still_running_is_not_started_twice(env):
    from gateway.providers.wger.coaching import store

    body = plan()
    ctx = type("C", (), {"user_id": env.users["alice"]})()
    fingerprint = store.fingerprint(
        {k: v for k, v in json.loads(json.dumps(body)).items() if k not in ("idempotency_key",)}
    )
    # take the key as another worker would (a live lease), with the same request
    from gateway.providers.wger.coaching import plan_create
    from gateway.providers.wger.coaching.plan_models import CreatePlanInput

    args = CreatePlanInput(**body)
    request = args.model_dump(mode="json", exclude={"idempotency_key", "dry_run"})
    store.claim(ctx, plan_create.TOOL, body["idempotency_key"], store.fingerprint(request))
    err = env.error("create_workout_plan_batch", "alice", **body)
    assert err.error_code == "in_progress"
    assert env.wger.writes() == []
    env.clock.advance(seconds=store.LEASE_SECONDS + 5)  # the other worker died
    out = env.call("create_workout_plan_batch", "alice", **body)
    assert out["status"] == "created"
    assert fingerprint


def test_the_strategy_link_must_exist_and_belongs_to_the_caller(env):
    strategy = env.call(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="r",
        goals=[{"metric": "weekly_sessions", "target": 3}],
    )
    err = env.error(
        "create_workout_plan_batch",
        "alice",
        **plan(strategy_id=strategy["strategy_id"], strategy_version=9),
    )
    assert "was not found" in str(err)
    ok = create(env, strategy_id=strategy["strategy_id"], strategy_version=1)
    assert ok["status"] == "created"
    # bob cannot link alice's strategy (his own lineage has another id)
    err = env.error(
        "create_workout_plan_batch",
        "bob",
        **plan(strategy_id=strategy["strategy_id"], strategy_version=1),
    )
    assert "was not found" in str(err)


def test_plans_are_private_to_their_owner(env):
    a = create(env, "alice")
    b = create(env, "bob", name="Bobs")
    assert a["routine_id"] != 0 and b["routine_id"] != 0
    assert set(env.world("alice").routines) and set(env.world("bob").routines)
    assert all(r["name"] != "Bobs" for r in env.world("alice").routines.values())
    ctx = env.call("get_coaching_context", "bob", include=["plan"])
    assert ctx["plan"]["name"] == "Bobs"


def test_audit_records_ids_and_flags_only(env):
    create(env, description="my private plan notes", dry_run=True)
    summary = env.audits[-1].input_summary
    assert "dry_run=True" in summary
    assert "private" not in summary and "Upper" not in summary


def test_unauthenticated_calls_are_refused(env):
    assert env.error("create_workout_plan_batch", None, **plan()).error_code == "unauthorized"
