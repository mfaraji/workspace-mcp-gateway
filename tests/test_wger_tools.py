"""wger tool handlers against a scripted wger server."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError

from gateway.providers.registry import ToolError
from gateway.providers.wger import (
    analytics,
    body_weight,
    common,
    exercises,
    measurements,
    nutrition,
    profile,
    routines_read,
    routines_write,
    workout_logs,
    workout_sessions,
)
from tests.wger_fakes import FakeWger, install, run

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def wger(monkeypatch) -> FakeWger:
    fake = install(monkeypatch, FakeWger())
    fake.on("GET", "userprofile", {"username": "ann", "email": "a@b.c", "weight_unit": "lb"})
    return fake


# --- common helpers -----------------------------------------------------------------------


def test_day_range_is_inclusive_of_the_last_day():
    out = common.day_range(date(2026, 3, 1), date(2026, 3, 31))
    assert out == {
        "date__gte": datetime(2026, 3, 1),
        "date__lt": datetime(2026, 4, 1),
    }
    assert common.day_range(None, None) == {}
    assert list(common.day_range(date(2026, 1, 1), None, "datetime")) == ["datetime__gte"]


def test_at_noon_pins_bare_dates_only():
    assert common.at_noon(date(2026, 1, 2)) == datetime(2026, 1, 2, 12)
    assert common.at_noon(datetime(2026, 1, 2, 7, 30)) == datetime(2026, 1, 2, 7, 30)
    assert common.at_noon(None) is None


def test_unit_ids_and_names():
    assert common.REPETITION_UNIT_IDS["seconds"] == 3
    assert common.REPETITION_UNIT_IDS["until_failure"] == 2
    assert common.weight_unit_id("lb") == 2
    assert common.weight_unit_name(1) == "kg"
    assert common.weight_unit_name(9) == 9


def test_patch_body_refuses_empty_patch():
    with pytest.raises(ToolError) as exc:
        common.patch_body(a=None, b=None)
    assert exc.value.error_code == "invalid_input"
    assert common.patch_body(a=0, b=None) == {"a": 0}


def test_profile_weight_unit_refuses_to_guess(monkeypatch):
    fake = install(monkeypatch, FakeWger())
    fake.on("GET", "userprofile", {"weight_unit": "stone"})
    with pytest.raises(ToolError, match="pass weight_unit"):
        common.profile_weight_unit(fake.client())


# --- profile & catalog --------------------------------------------------------------------


def test_get_profile_drops_email_fields(wger):
    out = run(profile.get_profile, profile.GetProfileInput())
    assert out == {"username": "ann", "weight_unit": "lb"}


def _exercise_row(i, name, lang=2):
    return {
        "id": i,
        "category": {"id": 1, "name": "Chest"},
        "muscles": [{"name": "Pectoralis", "name_en": "Chest"}],
        "muscles_secondary": [],
        "equipment": [{"name": "Barbell"}],
        "translations": [
            {"language": 99, "name": "Bankdruecken"},
            {"language": lang, "name": name},
        ],
    }


def test_search_exercises_picks_name_in_requested_language(wger):
    wger.page("language", [{"id": 2, "short_name": "en"}])
    wger.page("exerciseinfo", [_exercise_row(7, "Bench Press")])
    out = run(exercises.search_exercises, exercises.SearchExercisesInput(query="bench"))
    assert out == [
        {
            "id": 7,
            "name": "Bench Press",
            "category": "Chest",
            "muscles": ["Chest"],
            "muscles_secondary": [],
            "equipment": ["Barbell"],
        }
    ]
    call = wger.of("GET", "exerciseinfo")[0]
    assert call.params["name__search"] == "bench"
    assert call.params["language__code"] == "en"


def test_search_by_filter_needs_a_filter(wger):
    with pytest.raises(ToolError, match="at least one"):
        run(exercises.search_exercises_by_filter, exercises.SearchByFilterInput())


def test_search_by_filter_sends_ids(wger):
    wger.page("language", [{"id": 2}])
    wger.page("exerciseinfo", [])
    run(exercises.search_exercises_by_filter, exercises.SearchByFilterInput(muscle_id=3))
    assert wger.of("GET", "exerciseinfo")[0].params["muscles"] == "3"


def test_ingredient_search_returns_only_nutrition_fields(wger):
    wger.page("ingredientinfo", [{"id": 1, "name": "Oats", "energy": 380, "images": ["x"]}])
    out = run(exercises.search_ingredients, exercises.SearchIngredientsInput(query="oats"))
    assert out == [{"id": 1, "name": "Oats", "energy": 380}]


def test_batch_search_is_sequential_per_query(wger):
    wger.page("language", [{"id": 2}])
    wger.page("exerciseinfo", [_exercise_row(7, "Bench Press")])
    out = run(
        exercises.search_exercises_batch,
        exercises.SearchExercisesBatchInput(queries=["bench", "squat"]),
    )
    assert [r["query"] for r in out["results"]] == ["bench", "squat"]
    assert len(wger.of("GET", "exerciseinfo")) == 2


# --- workout logs ---------------------------------------------------------------------------


def test_log_set_follows_profile_unit_and_sends_decimals_as_strings(wger):
    wger.on("POST", "workoutlog", lambda call: {"id": UUID_A, **call.json})
    out = run(
        workout_logs.log_set,
        workout_logs.LogSetInput(exercise_id=5, reps=8, weight=135, rir=1.5),
    )
    sent = wger.of("POST", "workoutlog")[0].json
    assert sent == {
        "exercise": 5,
        "repetitions": "8",
        "weight": "135",
        "weight_unit": 2,
        "rir": "1.5",
    }
    assert out["weight_unit"] == "lb"


def test_log_set_explicit_unit_skips_profile_lookup(wger):
    wger.on("POST", "workoutlog", {"id": UUID_A, "weight_unit": 1})
    run(
        workout_logs.log_set,
        workout_logs.LogSetInput(
            exercise_id=5, reps=60, weight=0, weight_unit="kg", reps_unit="seconds"
        ),
    )
    assert not wger.of("GET", "userprofile")
    sent = wger.of("POST", "workoutlog")[0].json
    assert sent["weight_unit"] == 1
    assert sent["repetitions_unit"] == 3


def test_log_set_bare_date_lands_at_noon_and_plan_ids_pass_through(wger):
    wger.on("POST", "workoutlog", {"id": UUID_A})
    run(
        workout_logs.log_set,
        workout_logs.LogSetInput(
            exercise_id=5,
            reps=5,
            weight=100,
            weight_unit="kg",
            workout_log_date=date(2026, 2, 3),
            routine_id=9,
            slot_entry_id=4,
            iteration=2,
            session_id=UUID_B,
        ),
    )
    sent = wger.of("POST", "workoutlog")[0].json
    assert sent["date"] == "2026-02-03T12:00:00"
    assert (sent["routine"], sent["slot_entry"], sent["iteration"]) == (9, 4, 2)
    assert sent["session"] == UUID_B


def test_log_set_slot_entry_needs_routine(wger):
    with pytest.raises(ToolError, match="routine_id"):
        run(
            workout_logs.log_set,
            workout_logs.LogSetInput(
                exercise_id=5, reps=5, weight=1, weight_unit="kg", slot_entry_id=4
            ),
        )


@pytest.mark.parametrize(
    "bad",
    [
        {"rir": 1.3},
        {"rir": 5},
        {"reps": 0},
        {"weight": -1},
        {"weight_unit": "stone"},
        {"reps_unit": "furlongs"},
    ],
)
def test_log_set_input_limits(bad):
    base = {"exercise_id": 1, "reps": 5, "weight": 10}
    with pytest.raises(ValidationError):
        workout_logs.LogSetInput(**{**base, **bad})


def test_update_workout_log_sends_only_given_fields(wger):
    wger.on("PATCH", f"workoutlog/{UUID_A}", {"id": UUID_A})
    run(workout_logs.update_workout_log, workout_logs.UpdateLogInput(log_id=UUID_A, reps=9))
    assert wger.of("PATCH", f"workoutlog/{UUID_A}")[0].json == {"repetitions": "9"}


def test_update_workout_log_without_fields_is_refused(wger):
    with pytest.raises(ToolError, match="no fields"):
        run(workout_logs.update_workout_log, workout_logs.UpdateLogInput(log_id=UUID_A))


def test_list_workout_logs_filters_and_names_units(wger):
    wger.page("workoutlog", [{"id": UUID_A, "weight_unit": 2}])
    out = run(
        workout_logs.list_workout_logs,
        workout_logs.ListLogsInput(
            date_from=date(2026, 1, 1), date_to=date(2026, 1, 31), exercise_id=3
        ),
    )
    params = wger.of("GET", "workoutlog")[0].params
    assert params["date__gte"] == "2026-01-01T00:00:00"
    assert params["date__lt"] == "2026-02-01T00:00:00"
    assert params["exercise"] == "3"
    assert params["ordering"] == "-date"
    assert out[0]["weight_unit"] == "lb"


def test_delete_workout_log(wger):
    wger.on("DELETE", f"workoutlog/{UUID_A}", None, 204)
    out = run(workout_logs.delete_workout_log, workout_logs.LogIdInput(log_id=UUID_A))
    assert out == {"deleted": True, "log_id": UUID_A}


def test_workout_session_impression_roundtrip(wger):
    wger.on("POST", "workoutsession", lambda c: {"id": UUID_A, "impression": c.json["impression"]})
    out = run(
        workout_sessions.log_workout_session,
        workout_sessions.LogSessionInput(start=date(2026, 1, 5), impression="good"),
    )
    assert wger.of("POST", "workoutsession")[0].json == {
        "datetime_start": "2026-01-05T12:00:00",
        "impression": "3",
    }
    assert out["impression"] == "good"


# --- body weight & measurements -----------------------------------------------------------


def test_body_weight_log_and_history_report_the_unit(wger):
    wger.on("POST", "weightentry", lambda c: {"id": UUID_A, **c.json})
    out = run(body_weight.log_body_weight, body_weight.LogBodyWeightInput(weight=180.5))
    assert wger.of("POST", "weightentry")[0].json == {"weight": "180.5"}
    assert out["weight_unit"] == "lb"

    wger.page("weightentry", [{"id": UUID_A, "weight": "180.5"}])
    hist = run(body_weight.get_body_weight_history, body_weight.BodyWeightHistoryInput())
    assert hist["weight_unit"] == "lb"
    assert hist["entries"][0]["weight"] == "180.5"


def test_measurement_summary_is_computed_per_category(wger):
    wger.page(
        "measurement",
        [
            {"category": UUID_A, "value": 80, "date": "2026-01-01"},
            {"category": UUID_A, "value": 78, "date": "2026-01-08"},
            {"category": UUID_A, "value": 79, "date": "2026-01-15"},
        ],
    )
    wger.page("measurement-category", [{"id": UUID_A, "name": "Waist", "unit": "cm"}])
    out = run(measurements.summarize_measurements, measurements.SummarizeInput())
    [cat] = out["categories"]
    assert cat["name"] == "Waist"
    assert (cat["count"], cat["min"], cat["max"], cat["average"], cat["change"]) == (
        3,
        78.0,
        80.0,
        79.0,
        -1.0,
    )
    assert cat["first"]["value"] == 80.0
    assert cat["last"]["value"] == 79.0


def test_log_blood_pressure_creates_missing_categories_and_shares_a_timestamp(wger):
    created: list[str] = []

    def make(call):
        created.append(call.json["metric_type"])
        return {"id": f"cat-{call.json['metric_type']}", **call.json}

    wger.page("measurement-category", [])
    wger.on("POST", "measurement-category", make)
    wger.on("POST", "measurement", lambda c: {"id": "m", **c.json})
    out = run(
        measurements.log_blood_pressure,
        measurements.LogBloodPressureInput(systolic=120, diastolic=80, when=date(2026, 1, 2)),
    )
    assert created == ["blood_pressure", "blood_pressure_systolic", "blood_pressure_diastolic"]
    rows = [c.json for c in wger.of("POST", "measurement")]
    assert {r["date"] for r in rows} == {"2026-01-02T12:00:00"}
    assert [r["value"] for r in rows] == [120, 80]
    assert out["systolic"] == 120


def test_blood_pressure_history_never_creates_categories(wger):
    wger.page("measurement-category", [])
    out = run(measurements.get_blood_pressure_history, measurements.BloodPressureHistoryInput())
    assert out["readings"] == []
    assert not wger.of("POST", "measurement-category")


def test_blood_pressure_history_pairs_readings(wger):
    def cats(call):
        kind = call.params.get("metric_type")
        return {"count": 1, "results": [{"id": f"id-{kind}", "metric_type": kind}]}

    def values(call):
        return {
            "count": 2,
            "results": [{"date": "d2", "value": 118}, {"date": "d1", "value": 120}],
        }

    wger.on("GET", "measurement-category", cats)
    wger.on("GET", "measurement", values)
    out = run(measurements.get_blood_pressure_history, measurements.BloodPressureHistoryInput())
    assert [r["date"] for r in out["readings"]] == ["d2", "d1"]
    assert out["readings"][0] == {"date": "d2", "systolic": 118.0, "diastolic": 118.0}


# --- nutrition ------------------------------------------------------------------------------


def test_nutrition_summary_converts_portion_units_to_grams(wger):
    wger.page(
        "nutritiondiary",
        [
            {"ingredient": 1, "amount": "200", "weight_unit": None},
            {"ingredient": 1, "amount": "2", "weight_unit": 5},
        ],
    )
    wger.on(
        "GET",
        "ingredientinfo/1",
        {"energy": 400, "protein": 10, "carbohydrates": 50, "fat": 5, "fiber": 4},
    )
    wger.on("GET", "ingredientweightunit/5", {"id": 5, "gram": 30})
    out = run(
        nutrition.get_nutrition_summary, nutrition.NutritionSummaryInput(when=date(2026, 1, 2))
    )
    # 200 g + 2 x 30 g = 260 g -> 2.6 x per-100g values
    assert out["totals"] == {
        "energy_kcal": 1040,
        "protein_g": 26.0,
        "carbohydrates_g": 130.0,
        "fat_g": 13.0,
        "fiber_g": 10.4,
    }
    params = wger.of("GET", "nutritiondiary")[0].params
    assert params["datetime__gte"] == "2026-01-02T00:00:00"
    assert params["datetime__lt"] == "2026-01-03T00:00:00"
    assert len(wger.of("GET", "ingredientinfo/1")) == 1  # cached per ingredient


def test_calculate_daily_calories_uses_profile_for_missing_inputs(wger):
    born = date.today().replace(year=date.today().year - 30)
    wger.on(
        "GET",
        "userprofile",
        {"weight_unit": "kg", "height": 180, "birthdate": born.isoformat(), "gender": "1"},
    )
    wger.page("weightentry", [{"weight": "80"}])
    out = run(nutrition.calculate_daily_calories, nutrition.CalculateCaloriesInput())
    # Mifflin-St Jeor male: 10*80 + 6.25*180 - 5*30 + 5 = 1780
    assert out["bmr_kcal"] == 1780
    assert out["maintenance_kcal"] == round(1780 * 1.55)
    assert out["inputs"]["age"] == 30
    assert not wger.of("PATCH", "userprofile")  # it never saves


def test_calculate_daily_calories_names_what_is_missing(wger):
    wger.on("GET", "userprofile", {"weight_unit": "kg"})
    wger.page("weightentry", [])
    with pytest.raises(ToolError, match="weight_kg, height_cm, age, sex"):
        run(nutrition.calculate_daily_calories, nutrition.CalculateCaloriesInput())


def test_update_user_profile_maps_enums_to_wger_codes(wger):
    wger.on("PATCH", "userprofile", {"username": "ann", "email": "x"})
    out = run(
        nutrition.update_user_profile,
        nutrition.UpdateUserProfileInput(gender="female", work_intensity="high", calories=2200),
    )
    assert wger.of("PATCH", "userprofile")[0].json == {
        "calories": 2200,
        "gender": "2",
        "work_intensity": "3",
    }
    assert "email" not in out


# --- routines -------------------------------------------------------------------------------


def test_get_workout_for_date_lists_one_entry_per_set_with_names(wger):
    today = date.today().isoformat()
    sets = [
        {"slot_entry_id": 4, "exercise": 7, "repetitions": "5", "weight": "100", "weight_unit": 1}
        for _ in range(3)
    ]
    wger.on(
        "GET",
        "routine/9/date-sequence-gym",
        [
            {
                "date": today,
                "iteration": 2,
                "label": "Week 2",
                "day": {"id": 3, "name": "Push", "description": "5-8 reps", "is_rest": False},
                "slots": [{"sets": sets}],
            }
        ],
    )
    wger.page("language", [{"id": 2}])
    wger.page("exerciseinfo", [_exercise_row(7, "Bench Press")])
    out = run(routines_read.get_workout_for_date, routines_read.WorkoutForDateInput(routine_id=9))
    assert out["day_name"] == "Push"
    assert out["day_description"] == "5-8 reps"
    assert out["iteration"] == 2
    assert out["is_rest_day"] is False
    assert len(out["planned"]) == 3
    assert out["planned"][0]["exercise_name"] == "Bench Press"
    assert out["planned"][0]["weight_unit"] == "kg"
    assert out["planned"][0]["slot_entry_id"] == 4


def test_get_workout_for_date_rest_and_outside_routine(wger):
    today = date.today().isoformat()
    wger.on(
        "GET",
        "routine/9/date-sequence-gym",
        [{"date": today, "iteration": 1, "label": None, "day": None, "slots": []}],
    )
    rest = run(routines_read.get_workout_for_date, routines_read.WorkoutForDateInput(routine_id=9))
    assert rest["is_rest_day"] is True
    assert rest["planned"] == []
    other = run(
        routines_read.get_workout_for_date,
        routines_read.WorkoutForDateInput(routine_id=9, workout_date=date(2000, 1, 1)),
    )
    assert other["in_routine"] is False


def test_create_routine_defaults_dates(wger):
    wger.on("POST", "routine", lambda c: {"id": 1, **c.json})
    run(routines_write.create_routine, routines_write.CreateRoutineInput(name="PPL"))
    sent = wger.of("POST", "routine")[0].json
    start = date.today()
    assert sent["start"] == start.isoformat()
    assert sent["end"] == (start + timedelta(weeks=12)).isoformat()


def test_config_values_are_ints_for_sets_and_rest_strings_otherwise(wger):
    wger.on("POST", "sets-config", {"id": 1})
    wger.on("POST", "max-repetitions-config", {"id": 2})
    run(
        routines_write.set_slot_entry_config,
        routines_write.SetConfigInput(slot_entry_id=4, kind="sets", value=3),
    )
    run(
        routines_write.set_slot_entry_config,
        routines_write.SetConfigInput(
            slot_entry_id=4, kind="repetitions", value=12.5, maximum=True
        ),
    )
    assert wger.of("POST", "sets-config")[0].json == {
        "slot_entry": 4,
        "iteration": 1,
        "value": 3,
        "operation": "r",
        "step": "na",
        "repeat": True,
    }
    assert wger.of("POST", "max-repetitions-config")[0].json["value"] == "12.5"


def test_whole_number_configs_reject_fractions(wger):
    with pytest.raises(ToolError, match="whole number"):
        run(
            routines_write.set_slot_entry_config,
            routines_write.SetConfigInput(slot_entry_id=4, kind="rest", value=90.5),
        )


def _build_routes(wger):
    wger.page("slot", [{"id": 1}])
    wger.on("POST", "slot", {"id": 50})
    wger.on("POST", "slot-entry", {"id": 60})
    for kind in ("sets", "repetitions", "max-repetitions", "weight", "rir", "rest"):
        wger.on("POST", f"{kind}-config", {"id": 1})


def test_add_exercise_with_sets_builds_slot_entry_and_configs(wger):
    _build_routes(wger)
    out = run(
        routines_write.add_exercise_with_sets,
        routines_write.AddExerciseWithSetsInput(
            day_id=3, exercise_id=7, sets=4, reps=8, max_reps=12, weight=60, rir=2, rest=90
        ),
    )
    assert out == {"slot_id": 50, "slot_entry_id": 60, "configs": 6}
    assert wger.of("POST", "slot")[0].json == {"day": 3, "order": 2}
    entry = wger.of("POST", "slot-entry")[0].json
    assert entry["weight_unit"] == 2  # follows the lb profile
    assert wger.of("POST", "weight-config")[0].json["value"] == "60"
    assert wger.of("POST", "rest-config")[0].json["value"] == 90


def test_add_exercise_with_sets_removes_the_slot_when_a_step_fails(wger):
    _build_routes(wger)
    wger.on("POST", "repetitions-config", {"detail": "bad"}, 400)
    wger.on("DELETE", "slot/50", None, 204)
    with pytest.raises(ToolError):
        run(
            routines_write.add_exercise_with_sets,
            routines_write.AddExerciseWithSetsInput(day_id=3, exercise_id=7, sets=3, reps=8),
        )
    assert wger.of("DELETE", "slot/50")


def test_list_slot_entry_configs_reads_every_kind_and_max(wger):
    for kind in ("sets", "repetitions", "weight", "rir", "rest"):
        wger.page(f"{kind}-config", [])
        wger.page(f"max-{kind}-config", [])
    out = run(
        routines_read.list_slot_entry_configs, routines_read.ListConfigsInput(slot_entry_id=4)
    )
    assert set(out) == {
        *("sets", "repetitions", "weight", "rir", "rest"),
        *(f"max_{k}" for k in ("sets", "repetitions", "weight", "rir", "rest")),
    }


# --- analytics ------------------------------------------------------------------------------


def _log(days_ago, reps, weight, exercise=7, unit=1, reps_unit=None):
    when = (date.today() - timedelta(days=days_ago)).isoformat() + "T12:00:00Z"
    return {
        "exercise": exercise,
        "date": when,
        "repetitions": str(reps),
        "weight": str(weight),
        "weight_unit": unit,
        "repetitions_unit": reps_unit,
    }


def test_weekly_summary_totals_and_unit_conversion(wger):
    wger.page(
        "workoutlog",
        [
            _log(0, 5, 100),
            _log(0, 5, 100),
            _log(1, 10, 100, unit=2),  # pounds
            _log(1, 60, 0, reps_unit=3),  # seconds: a set, but no reps or volume
        ],
    )
    wger.page("language", [{"id": 2}])
    wger.page("exerciseinfo", [_exercise_row(7, "Bench Press")])
    out = run(analytics.get_weekly_summary, analytics.WeeklySummaryInput())
    assert out["training_days"] == 2
    assert out["totals"]["sets"] == 4
    assert out["totals"]["reps"] == 20
    assert out["totals"]["volume_kg"] == round(1000 + 1000 * 0.45359237, 1)
    assert out["exercises"][0]["exercise_name"] == "Bench Press"
    assert out["exercises"][0]["max_weight_kg"] == 100.0


def test_personal_records_use_epley_and_skip_non_rep_sets(wger):
    wger.page(
        "workoutlog",
        [_log(10, 5, 100), _log(5, 1, 120), _log(2, 60, 200, reps_unit=3)],
    )
    wger.page("language", [{"id": 2}])
    wger.page("exerciseinfo", [])
    out = run(analytics.get_personal_records, analytics.PersonalRecordsInput())
    [record] = out["records"]
    assert record["max_weight_kg"] == 120.0
    assert record["estimated_1rm_kg"] == 124.0  # 120 kg x 1 beats 100 kg x 5 (116.7)
    assert record["max_reps"] == 5


def test_compare_periods_windows_do_not_overlap(wger):
    wger.page(
        "workoutlog",
        [_log(10, 10, 50), _log(8, 10, 50), _log(2, 10, 100), _log(0, 10, 100)],
    )
    out = run(analytics.compare_periods, analytics.ComparePeriodsInput(window_days=7))
    assert out["current"]["sets"] == 2
    assert out["previous"]["sets"] == 2
    assert out["current"]["volume_kg"] == 2000.0
    assert out["previous"]["volume_kg"] == 1000.0
    assert out["change"]["volume_kg"] == {"delta": 1000.0, "percent": 100.0}
    assert out["previous"]["to"] == (date.today() - timedelta(days=7)).isoformat()


def test_volume_trend_buckets_by_week(wger):
    wger.page("workoutlog", [_log(0, 5, 100), _log(1, 5, 100), _log(30, 5, 100)])
    out = run(
        analytics.get_volume_trend, analytics.VolumeTrendInput(bucket="month", metrics=["sets"])
    )
    assert all(set(p) == {"period_start", "sets"} for p in out["points"])
    assert sum(p["sets"] for p in out["points"]) == 3
