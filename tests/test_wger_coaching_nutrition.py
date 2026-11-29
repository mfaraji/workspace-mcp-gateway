"""Coaching context, nutrition: which wger plan is in force, strategy-vs-plan precedence,
time zones, and missing diary entries versus recorded zeros."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

TODAY = datetime.now(UTC).date()


def key() -> str:
    return str(uuid.uuid4())


def d(offset: int) -> str:
    return (TODAY + timedelta(days=offset)).isoformat()


def nutrition(env, user="alice", **args):
    return env.call("get_coaching_context", user, include=["nutrition"], **args)


def save_strategy(env, nutrition_strategy, **extra):
    return env.call(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="targets",
        nutrition_strategy=nutrition_strategy,
        **extra,
    )


def test_an_existing_wger_plan_supplies_targets_without_any_strategy_or_diary(env):
    world = env.world("alice")
    plan_id = world.add_nutrition_plan(
        d(-10),
        d(20),
        goal_energy=2300,
        goal_protein=170,
        goal_carbohydrates=250,
        goal_fat=70,
        goal_fiber=30,
    )
    ctx = nutrition(env)
    food = ctx["nutrition"]
    assert food["targets"] == {
        "energy_kcal": 2300.0,
        "protein_g": 170.0,
        "carbohydrates_g": 250.0,
        "fat_g": 70.0,
        "fiber_g": 30.0,
    }
    assert food["targets_source"] == "wger_plan"
    assert food["wger_plan"]["plan_id"] == plan_id and food["wger_plan"]["state"] == "active"
    # no food was logged: unknown intake is null, and the day count says so
    assert food["diary_status"] == "no_entries"
    assert food["days_logged"] == 0 and food["days_without_entries"] == 28
    assert food["average_per_logged_day"]["energy_kcal"] is None
    assert food["difference_from_target"]["energy_kcal"] is None
    quality = ctx["data_quality"]["nutrition"]
    assert quality["status"] == "missing" and "targets known" in quality["reason"]


def test_only_an_active_plan_applies_future_and_expired_ones_are_listed(env):
    world = env.world("alice")
    expired = world.add_nutrition_plan(d(-60), d(-31), goal_energy=3000)
    future = world.add_nutrition_plan(d(5), None, goal_energy=1800)
    food = nutrition(env)["nutrition"]
    assert food is None or all(v is None for v in food["targets"].values())
    ctx = nutrition(env)
    assert ctx["nutrition"] is None
    reason = ctx["data_quality"]["nutrition"]["reason"]
    assert "none is active" in reason

    active = world.add_nutrition_plan(d(-30), d(4), goal_energy=2100)
    food = nutrition(env)["nutrition"]
    assert food["targets"]["energy_kcal"] == 2100.0
    assert food["wger_plan"]["plan_id"] == active
    others = {p["plan_id"]: p["state"] for p in food["other_wger_plans"]}
    assert others == {expired: "expired", future: "future"}


def test_plan_dates_are_inclusive_and_an_open_end_stays_active(env):
    world = env.world("alice")
    world.add_nutrition_plan(d(-3), d(0), goal_energy=2000)  # last day is today
    assert nutrition(env)["nutrition"]["targets"]["energy_kcal"] == 2000.0
    food = nutrition(env, as_of=f"{d(1)}T12:00:00Z")["nutrition"]
    assert food is None  # expired the day after its end date
    open_ended = env.world("bob").add_nutrition_plan(d(0), None, goal_energy=1900)
    assert open_ended
    bob = nutrition(env, "bob")["nutrition"]
    assert bob["targets"]["energy_kcal"] == 1900.0  # starts today, no end


def test_overlapping_plans_pick_one_deterministically_and_say_so(env):
    world = env.world("alice")
    older = world.add_nutrition_plan(d(-40), d(10), goal_energy=2000)
    newer = world.add_nutrition_plan(d(-5), d(10), goal_energy=2200)
    empty = world.add_nutrition_plan(d(-1), d(10))  # newest start but sets no goal
    food = nutrition(env)["nutrition"]
    assert food["wger_plan"]["plan_id"] == newer  # latest start among plans that set a goal
    assert food["targets"]["energy_kcal"] == 2200.0
    warning = food["warnings"][0]
    assert "3 nutrition plans are active" in warning
    assert older in warning and empty in warning
    assert food == nutrition(env)["nutrition"]  # same answer every time


def test_the_plan_a_strategy_references_wins_an_overlap(env):
    world = env.world("alice")
    world.add_nutrition_plan(d(-5), None, goal_energy=2200)
    chosen = world.add_nutrition_plan(d(-40), None, goal_energy=1950)
    save_strategy(env, {"wger_nutrition_plan_id": chosen})
    food = nutrition(env)["nutrition"]
    assert food["wger_plan"]["plan_id"] == chosen
    assert food["targets"]["energy_kcal"] == 1950.0


def test_a_referenced_plan_that_is_not_active_is_reported_not_used(env):
    world = env.world("alice")
    lapsed = world.add_nutrition_plan(d(-60), d(-30), goal_energy=1500)
    current = world.add_nutrition_plan(d(-20), None, goal_energy=2100)
    save_strategy(env, {"wger_nutrition_plan_id": lapsed})
    food = nutrition(env)["nutrition"]
    assert food["wger_plan"]["plan_id"] == current
    assert any(lapsed in w and "not active" in w for w in food["warnings"])


def test_strategy_targets_win_per_macro_and_the_plan_fills_the_gaps(env):
    world = env.world("alice")
    world.add_nutrition_plan(
        d(-10), None, goal_energy=2300, goal_protein=170, goal_fat=70, goal_fiber=30
    )
    save_strategy(env, {"calories_kcal": 2400, "protein_g": 170})
    food = nutrition(env)["nutrition"]
    assert food["targets"]["energy_kcal"] == 2400.0  # strategy wins over the plan's 2300
    assert food["targets"]["protein_g"] == 170.0
    assert food["targets"]["fat_g"] == 70.0 and food["targets"]["fiber_g"] == 30.0
    assert food["targets"]["carbohydrates_g"] is None  # nobody set it: unknown, not 0
    assert food["target_sources"] == {
        "energy_kcal": "strategy",
        "protein_g": "strategy",
        "carbohydrates_g": None,
        "fat_g": "wger_plan",
        "fiber_g": "wger_plan",
    }
    assert food["targets_source"] == "mixed"
    # only a real disagreement is a conflict: protein agrees, energy does not
    assert food["target_conflicts"] == [
        {"macro": "energy_kcal", "strategy": 2400.0, "wger_plan": 2300.0}
    ]


def test_strategy_alone_still_works_when_wger_has_no_plan(env):
    save_strategy(env, {"calories_kcal": 2000})
    food = nutrition(env)["nutrition"]
    assert food["targets"]["energy_kcal"] == 2000.0
    assert food["targets_source"] == "strategy" and food["wger_plan"] is None


def test_the_users_time_zone_decides_which_plan_is_current(env):
    world = env.world("alice")
    world.add_nutrition_plan(d(0), None, goal_energy=2000)  # starts today (UTC date)
    early = f"{d(0)}T02:00:00Z"  # still yesterday in Los Angeles
    utc = nutrition(env, as_of=early)
    assert utc["nutrition"]["targets"]["energy_kcal"] == 2000.0
    assert utc["window"]["timezone"] == "UTC" and utc["window"]["timezone_source"] == "default"
    la = nutrition(env, as_of=early, timezone="America/Los_Angeles")
    assert la["window"]["end"] == d(-1)
    assert la["window"]["timezone_source"] == "input"
    assert la["nutrition"] is None  # the plan has not started on the user's calendar yet
    assert "none is active" in la["data_quality"]["nutrition"]["reason"]


def test_the_saved_assessment_time_zone_is_the_default(env):
    world = env.world("alice")
    world.add_nutrition_plan(d(0), None, goal_energy=2000)
    save_strategy(
        env,
        {"calories_kcal": 2100},
        assessment={"lifestyle": {"timezone": "Pacific/Auckland"}},
    )
    evening = f"{d(1)}T20:00:00Z"  # after the strategy took effect; already tomorrow in Auckland
    ctx = nutrition(env, as_of=evening)
    assert ctx["window"]["timezone"] == "Pacific/Auckland"
    assert ctx["window"]["timezone_source"] == "assessment"
    assert ctx["window"]["end"] == d(2)
    utc = nutrition(env, as_of=evening, timezone="UTC")
    assert utc["window"]["timezone_source"] == "input" and utc["window"]["end"] == d(1)


def test_an_unknown_time_zone_is_rejected(env):
    assert env.error("get_coaching_context", "alice", timezone="Mars/Olympus").error_code == (
        "invalid_input"
    )
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="x",
        assessment={"lifestyle": {"timezone": "Nowhere/Land"}},
    )
    assert err.error_code == "invalid_input"


def test_a_day_without_entries_is_missing_but_a_logged_zero_is_a_zero(env):
    world = env.world("alice")
    world.add_nutrition_plan(d(-30), None, goal_energy=2000)
    world.ingredients[1] = {"energy": 400, "protein": 10, "carbohydrates": 50, "fat": 5, "fiber": 4}
    world.ingredients[2] = {"energy": 0, "protein": 0, "carbohydrates": 0, "fat": 0, "fiber": 0}
    world.diary += [
        {"datetime": f"{d(-1)}T12:00:00", "ingredient": 1, "amount": "500", "weight_unit": None},
        {"datetime": f"{d(-2)}T12:00:00", "ingredient": 2, "amount": "300", "weight_unit": None},
    ]
    food = nutrition(env)["nutrition"]
    assert food["diary_status"] == "logged"
    assert food["days_logged"] == 2 and food["days_without_entries"] == 26
    # day -1 = 2000 kcal, day -2 = a recorded 0 kcal (water): the mean is over logged days only
    assert food["average_per_logged_day"]["energy_kcal"] == 1000.0
    assert food["difference_from_target"]["energy_kcal"] == -1000.0


def test_the_diary_counts_whatever_plan_the_entries_were_logged_against(env):
    world = env.world("alice")
    world.add_nutrition_plan(d(-30), None, goal_energy=2000)
    world.ingredients[1] = {"energy": 400, "protein": 10, "carbohydrates": 50, "fat": 5, "fiber": 4}
    world.diary.append(
        {
            "datetime": f"{d(-1)}T12:00:00",
            "ingredient": 1,
            "amount": "100",
            "weight_unit": None,
            "plan": "some-other-plan",
        }
    )
    assert nutrition(env)["nutrition"]["days_logged"] == 1


def test_plans_are_per_user(env):
    env.world("bob").add_nutrition_plan(d(-10), None, goal_energy=2600)
    assert nutrition(env, "alice")["nutrition"] is None
    assert nutrition(env, "bob")["nutrition"]["targets"]["energy_kcal"] == 2600.0


def test_as_of_selects_the_plan_in_force_at_that_time(env):
    world = env.world("alice")
    world.add_nutrition_plan(d(-60), d(-31), goal_energy=2500)
    world.add_nutrition_plan(d(-30), None, goal_energy=2100)
    past = nutrition(env, as_of=f"{d(-45)}T12:00:00Z")["nutrition"]
    assert past["targets"]["energy_kcal"] == 2500.0
    assert nutrition(env)["nutrition"]["targets"]["energy_kcal"] == 2100.0
    assert isinstance(date.fromisoformat(d(0)), date)
