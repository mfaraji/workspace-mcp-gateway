"""fitness_get_coaching_context: deterministic aggregates, missing-vs-zero, staleness, partial
availability and isolation."""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest

from gateway.providers.registry import ToolError
from gateway.providers.wger import common

TODAY = date.today()
START = TODAY - timedelta(days=14)


def key() -> str:
    return str(uuid.uuid4())


def day(offset: int) -> str:
    return (TODAY - timedelta(days=offset)).isoformat()


def seed(env, user="alice"):
    """A strategy, a plan, training logs, weights, diary and check-ins with known numbers."""
    strategy = env.call(
        "save_coaching_strategy",
        user,
        expected_version=0,
        idempotency_key=key(),
        reason="start",
        assessment={"experience": {"level": "intermediate"}},
        goals=[
            {"metric": "body_weight", "baseline": 90, "target": 82, "unit": "kg", "priority": 1},
            {"metric": "exercise_e1rm", "exercise_id": 1, "target": 120, "unit": "kg"},
        ],
        nutrition_strategy={"calories_kcal": 2400, "protein_g": 180},
        review_frequency_days=28,
    )
    wd = START.isoweekday()
    plan = env.call(
        "create_workout_plan_batch",
        user,
        name="Coached",
        start_date=START.isoformat(),
        end_date=(START + timedelta(days=84)).isoformat(),
        strategy_id=strategy["strategy_id"],
        strategy_version=1,
        days=[
            {
                "name": "Upper",
                "weekday": wd,
                "exercises": [
                    {
                        "exercise_id": 1,
                        "order": 1,
                        "sets": 4,
                        "min_reps": 6,
                        "max_reps": 8,
                        "weight": 80,
                        "rir": 2,
                    },
                    {"exercise_id": 2, "order": 2, "sets": 3, "min_reps": 5, "weight": 100},
                ],
            },
            {
                "name": "Lower",
                "weekday": (wd + 1) % 7 + 1,
                "exercises": [
                    {"exercise_id": 2, "order": 1, "sets": 3, "min_reps": 5, "weight": 100}
                ],
            },
        ],
        idempotency_key=key(),
    )
    world = env.world(user)
    rid = plan["routine_id"]
    # trained on two planned Upper days and one planned Lower day; skipped Lower on day -12
    world.add_log(day(14), 1, 8, 80, rir="2", routine=rid, iteration=1)
    world.add_log(day(7), 1, 8, 85, rir="1", routine=rid, iteration=2)
    world.add_log(day(5), 2, 5, 100, routine=rid, iteration=2)
    for when, kg in ((20, 90.0), (10, 89.0), (2, 88.0)):
        world.add_weight(day(when), kg)
    world.ingredients[1] = {"energy": 400, "protein": 10, "carbohydrates": 50, "fat": 5, "fiber": 4}
    world.diary += [
        {"datetime": f"{day(1)}T12:00:00", "ingredient": 1, "amount": "200", "weight_unit": None},
        {"datetime": f"{day(2)}T12:00:00", "ingredient": 1, "amount": "300", "weight_unit": None},
    ]
    for offset, sleep, stress in ((3, 6, 2), (2, 7, 4), (1, 8, None)):
        values = {"day": day(offset), "sleep_hours": sleep}
        if stress is not None:
            values["stress"] = stress
        env.call("log_checkin", user, **values)
    return plan


def test_every_number_is_computed_deterministically_from_the_records(env):
    plan = seed(env)
    ctx = env.call("get_coaching_context", "alice")
    assert ctx["window"] == {
        "start": day(27),
        "end": TODAY.isoformat(),
        "lookback_days": 28,
        "weight_unit": "kg",
        "timezone": "UTC",
        "timezone_source": "default",
    }
    perf = ctx["performance"]
    assert perf["training_days"] == 3
    assert perf["totals"] == {"sets": 3, "reps": 21.0, "volume_kg": 1820.0}  # 8x80 + 8x85 + 5x100
    bench = next(e for e in perf["exercises"] if e["exercise_id"] == 1)
    assert bench["exercise_name"] == "Bench Press" and bench["sessions"] == 2
    assert bench["first_session_best"]["estimated_1rm_kg"] == 101.33  # 80 x (1 + 8/30)
    assert bench["last_session_best"]["estimated_1rm_kg"] == 107.67
    assert bench["average_rir"] == 1.5 and bench["rir_logged_sets"] == 2
    squat = next(e for e in perf["exercises"] if e["exercise_id"] == 2)
    assert squat["average_rir"] is None and squat["rir_logged_sets"] == 0  # never logged: not 0

    body = ctx["body"]["weight"]
    assert (body["first"]["value"], body["last"]["value"], body["change"]) == (90.0, 88.0, -2.0)
    assert body["trend_per_week"] == -0.77 and body["average_last_7_days"] == 88.0

    food = ctx["nutrition"]
    assert food["days_logged"] == 2
    assert food["average_per_logged_day"]["energy_kcal"] == 1000.0  # (800 + 1200) / 2
    assert food["targets"]["energy_kcal"] == 2400.0
    assert food["difference_from_target"]["energy_kcal"] == -1400.0
    assert food["difference_from_target"]["protein_g"] == -155.0  # 25 vs 180
    assert food["difference_from_target"]["fat_g"] is None  # no target: unknown, not 0

    rec = ctx["recovery"]
    assert rec["days_recorded"] == 3
    assert rec["average"]["sleep_hours"] == 7.0 and rec["average"]["stress"] == 3.0
    assert rec["average"]["soreness"] is None

    adherence = ctx["adherence"]
    counts = adherence["counts"]
    # today's Upper day is still pending: it is scheduled but not due, so it is not in the rate
    assert counts["pending"] == 1 and counts["eligible"] == 4 and counts["due"] == 4
    assert (counts["completed"], counts["partially_completed"], counts["missed"]) == (0, 3, 1)
    # a recorded zero (4 days were due, none had every set logged), unlike null for "nothing due"
    assert adherence["completion_rate"] == 0.0
    assert adherence["set_completion_rate"] == 0.15  # 3 of the 20 prescribed sets were logged
    assert adherence["missed_dates"] == [day(12)]
    assert adherence["unplanned_training_days"] == []

    goals = {g["metric"]: g for g in ctx["goals"]}
    assert goals["body_weight"]["current"] == 88.0 and goals["body_weight"]["remaining"] == -6.0
    assert (
        goals["exercise_e1rm"]["current"] == 107.67 and goals["exercise_e1rm"]["remaining"] == 12.33
    )

    plan_section = ctx["plan"]
    assert plan_section["routine_id"] == plan["routine_id"] and plan_section["plan_version"] == 1
    assert plan_section["tracked"] is True and plan_section["strategy_version"] == 1
    assert plan_section["current_iteration"] == 3
    upper = next(d for d in plan_section["days"] if d["name"] == "Upper")
    assert upper["next_date"] == TODAY.isoformat()
    bench_entry = next(e for e in upper["exercises"] if e["exercise_id"] == 1)
    assert bench_entry["prescription"]["weight"] == 80 and bench_entry["prescription"]["sets"] == 4

    assert ctx["strategy"]["version"] == 1 and ctx["strategy"]["review_overdue"] is False
    assert ctx["profile"]["experience"]["level"] == "intermediate"
    assert len(ctx["decisions"]["strategy_versions"]) == 1
    assert len(ctx["decisions"]["plan_revisions"]) == 1
    assert {s: q["status"] for s, q in ctx["data_quality"].items()} == dict.fromkeys(
        [
            "profile",
            "goals",
            "strategy",
            "plan",
            "adherence",
            "performance",
            "body",
            "nutrition",
            "recovery",
            "decisions",
        ],
        "ok",
    )


def test_the_same_data_gives_the_same_answer_twice(env):
    seed(env)
    first = env.call("get_coaching_context", "alice")
    second = env.call("get_coaching_context", "alice")
    for volatile in ("as_of",):
        first.pop(volatile), second.pop(volatile)
    assert first == second


def test_a_new_user_gets_missing_data_not_zeros(env):
    ctx = env.call("get_coaching_context", "bob")
    for section in (
        "profile",
        "goals",
        "strategy",
        "plan",
        "adherence",
        "performance",
        "body",
        "nutrition",
        "recovery",
        "decisions",
    ):
        assert ctx[section] is None, section
        assert ctx["data_quality"][section]["status"] == "missing", section
    assert ctx["window"]["weight_unit"] == "kg"


def test_sections_can_be_chosen(env):
    seed(env)
    ctx = env.call("get_coaching_context", "alice", include=["performance"])
    assert ctx["performance"] is not None and ctx["body"] is None
    assert ctx["data_quality"]["body"]["status"] == "not_requested"
    assert ctx["data_quality"]["performance"]["status"] == "ok"


def test_old_records_are_reported_stale_with_their_age(env):
    world = env.world("alice")
    world.add_weight(day(20), 91.0)
    world.add_log(day(25), 1, 5, 60)
    ctx = env.call("get_coaching_context", "alice", include=["body", "performance"])
    assert ctx["data_quality"]["body"]["status"] == "stale"
    assert ctx["data_quality"]["body"]["age_days"] == 20
    assert ctx["data_quality"]["performance"]["status"] == "stale"
    assert ctx["body"]["weight"]["last"]["value"] == 91.0  # still returned


def test_an_overdue_strategy_review_is_flagged(env):
    seed(env)
    ctx = env.call(
        "get_coaching_context",
        "alice",
        include=["strategy"],
        as_of=(store_now() + timedelta(days=40)).isoformat(),
    )
    assert ctx["strategy"]["review_overdue"] is True
    assert ctx["data_quality"]["strategy"]["status"] == "stale"


def store_now():
    from gateway.providers.wger.coaching import store

    return store.now()


def test_the_strategy_in_effect_follows_as_of(env):
    seed(env)
    ctx = env.call(
        "get_coaching_context",
        "alice",
        include=["strategy", "goals"],
        as_of=(store_now() - timedelta(days=2)).isoformat(),
    )
    assert ctx["strategy"] is None and ctx["goals"] is None  # it had not started yet
    assert ctx["data_quality"]["strategy"]["status"] == "missing"


def test_a_zero_that_was_recorded_stays_a_zero(env):
    env.call("log_checkin", "alice", day=day(1), steps=0, stress=1)
    ctx = env.call("get_coaching_context", "alice", include=["recovery"])
    assert (
        ctx["recovery"]["average"]["steps"] == 0.0
        and ctx["recovery"]["values_recorded"]["steps"] == 1
    )


def test_without_capella_wger_sections_still_work_and_the_rest_say_unavailable(env_without_capella):
    env = env_without_capella
    world = env.world("alice")
    world.add_weight(day(1), 80.0)
    world.add_log(day(2), 1, 5, 100)
    ctx = env.call("get_coaching_context", "alice")
    assert ctx["body"]["weight"]["last"]["value"] == 80.0
    assert ctx["performance"]["totals"]["sets"] == 1
    for section in ("profile", "goals", "strategy", "recovery", "decisions"):
        assert ctx["data_quality"][section]["status"] == "unavailable", section
        assert "storage_not_configured" in ctx["data_quality"][section]["reason"]
    assert ctx["data_quality"]["body"]["status"] == "ok"


def test_a_missing_wger_key_fails_the_whole_call_because_the_user_has_to_act(env, monkeypatch):
    def refuse(_ctx, _session):
        raise ToolError("not_connected", "connect wger")

    monkeypatch.setattr(common, "api", refuse)
    assert env.error("get_coaching_context", "alice").error_code == "not_connected"


def test_one_failing_wger_source_marks_only_its_section(env):
    seed(env)
    env.wger.fail("GET", r"nutritiondiary", nth=1, status=500)
    ctx = env.call("get_coaching_context", "alice")
    assert ctx["data_quality"]["nutrition"]["status"] == "unavailable"
    assert ctx["nutrition"] is None
    assert ctx["performance"] is not None and ctx["data_quality"]["performance"]["status"] == "ok"


def test_users_only_ever_see_their_own_data(env):
    seed(env, "alice")
    ctx = env.call("get_coaching_context", "bob")
    assert all(
        ctx[s] is None
        for s in (
            "profile",
            "strategy",
            "plan",
            "performance",
            "body",
            "nutrition",
            "recovery",
            "decisions",
        )
    )


def test_lookback_is_bounded(env):
    assert env.error("get_coaching_context", "alice", lookback_days=3).error_code == "invalid_input"
    assert (
        env.error("get_coaching_context", "alice", lookback_days=500).error_code == "invalid_input"
    )


def test_the_context_is_read_only(env):
    seed(env)
    writes = len(env.wger.writes())
    docs = len(env.docs())
    env.call("get_coaching_context", "alice")
    assert len(env.wger.writes()) == writes and len(env.docs()) == docs


def test_it_is_a_read_tool_and_audits_only_its_options(env):
    assert env.specs["fitness_get_coaching_context"].risk.value == "read"
    seed(env)
    env.call("get_coaching_context", "alice", lookback_days=14, include=["body"])
    assert env.audits[-1].input_summary == "include=['body'], lookback_days=14"


@pytest.mark.parametrize("tool", ["get_coaching_context"])
def test_unauthenticated_calls_are_refused(env, tool):
    assert env.error(tool, None).error_code == "unauthorized"


def test_another_users_public_routine_in_wger_s_list_is_skipped(env, monkeypatch):
    from gateway.providers.wger.coaching import snapshot as snap

    plan = seed(env)
    # wger also lists other users' public routines; their days are not listed to us
    env.world("alice").routines[999] = {
        "id": 999,
        "name": "Someone else's",
        "start": START.isoformat(),
        "end": (TODAY + timedelta(days=30)).isoformat(),
        "is_template": False,
        "created": "2099-01-01T00:00:00Z",
    }
    real = snap.fetch_structure

    def fetch(w, routine_id):
        if routine_id == 999:
            raise ToolError("not_found", "routine 999 was not found")
        return real(w, routine_id)

    monkeypatch.setattr(snap, "fetch_structure", fetch)
    ctx = env.call("get_coaching_context", "alice", include=["plan"])
    assert ctx["plan"]["routine_id"] == plan["routine_id"]
    assert ctx["data_quality"]["plan"]["status"] == "ok"
