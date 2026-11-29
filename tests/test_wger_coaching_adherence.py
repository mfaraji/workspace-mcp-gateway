"""Workout adherence: statuses per scheduled day, rates over elapsed days only, null not 0."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

from gateway.providers.wger.coaching import adherence

TODAY = datetime.now(UTC).date()


def key() -> str:
    return str(uuid.uuid4())


def d(offset: int) -> str:
    return (TODAY + timedelta(days=offset)).isoformat()


def scheduled(offset: int, sets: int = 3, *, rest: bool = False, day_id: int = 1):
    """One date-sequence-gym item: ``sets`` entries for one slot entry (one per set)."""
    return {
        "date": d(offset),
        "iteration": 1,
        "day": {"id": day_id, "name": f"Day {day_id}", "is_rest": rest},
        "slots": [] if rest else [{"sets": [{"slot_entry_id": 7} for _ in range(sets)]}],
    }


def logs(offset: int, n: int, routine: int | None = 1):
    return [
        {"date": f"{d(offset)}T12:00:00", "routine": routine, "exercise": 1, "repetitions": "5"}
        for _ in range(n)
    ]


def run(sequence, log_rows=(), sessions=(), first=-28):
    return adherence.classify(
        sequence,
        list(log_rows),
        list(sessions),
        routine_id=1,
        first=TODAY + timedelta(days=first),
        today=TODAY,
    )


def status(result, offset):
    return next(w["status"] for w in result["workouts"] if w["date"] == d(offset))


def test_every_status_and_the_counts_that_follow_from_them():
    sequence = [scheduled(o) for o in (-6, -5, -4, -3, 0, 1)] + [scheduled(-2, rest=True)]
    rows = logs(-6, 3) + logs(-5, 1) + logs(-3, 0)
    sessions = [{"date": d(-4)}]  # a session was opened but no set was logged
    result = run(sequence, rows, sessions)
    assert [status(result, o) for o in (-6, -5, -4, -3, 0, 1)] == [
        "completed",
        "partially_completed",
        "partially_completed",  # session, zero sets
        "missed",
        "pending",
        "upcoming",
    ]
    assert result["counts"] == {
        "scheduled": 6,
        "upcoming": 1,
        "pending": 1,
        "in_progress": 0,
        "due": 4,
        "eligible": 4,
        "completed": 1,
        "partially_completed": 2,
        "missed": 1,
    }
    assert result["completion_rate"] == 0.25
    assert result["set_completion_rate"] == 0.33  # 4 of the 12 prescribed sets
    assert result["missed_dates"] == [d(-3)]


def test_todays_workout_is_not_due_until_it_is_done():
    result = run([scheduled(-1), scheduled(0)], logs(-1, 3))
    assert status(result, 0) == "pending"
    assert result["counts"]["eligible"] == 1 and result["completion_rate"] == 1.0
    # the same day once the user has trained: it counts, and counts as completed
    result = run([scheduled(-1), scheduled(0)], logs(-1, 3) + logs(0, 3))
    assert status(result, 0) == "completed"
    assert result["counts"]["eligible"] == 2 and result["completion_rate"] == 1.0


def test_a_workout_under_way_today_is_in_progress_and_not_held_against_the_user():
    result = run([scheduled(0)], logs(0, 1))
    assert status(result, 0) == "in_progress"
    assert result["counts"]["in_progress"] == 1 and result["counts"]["eligible"] == 0
    assert result["completion_rate"] is None
    open_session = [{"date": d(0), "time_start": "10:00:00", "time_end": None}]
    assert status(run([scheduled(0)], (), open_session), 0) == "in_progress"


def test_with_nothing_eligible_the_rates_are_null_not_zero():
    result = run([scheduled(0), scheduled(1), scheduled(2)])
    assert result["counts"]["scheduled"] == 3 and result["counts"]["eligible"] == 0
    assert result["completion_rate"] is None and result["set_completion_rate"] is None
    assert result["weekly"] == []
    # a recorded zero is still a zero: due, none done
    assert run([scheduled(-2)])["completion_rate"] == 0.0


def test_a_day_with_no_prescription_counts_as_done_when_anything_was_logged():
    bare = {**scheduled(-1), "slots": []}
    assert status(run([bare], logs(-1, 1)), -1) == "completed"
    assert status(run([bare]), -1) == "missed"
    assert run([bare], logs(-1, 1))["set_completion_rate"] is None  # nothing was prescribed


def test_one_entry_with_a_sets_count_and_one_entry_per_set_agree():
    counted = {**scheduled(-1), "slots": [{"sets": [{"slot_entry_id": 7, "sets": 3}]}]}
    per_set = scheduled(-1, 3)
    for item in (counted, per_set):
        assert run([item], logs(-1, 2))["workouts"][0]["planned_sets"] == 3
        assert status(run([item], logs(-1, 3)), -1) == "completed"


def test_logs_of_another_routine_do_not_complete_this_one():
    assert status(run([scheduled(-1)], logs(-1, 3, routine=99)), -1) == "missed"
    assert status(run([scheduled(-1)], logs(-1, 3, routine=None)), -1) == "completed"


def test_training_on_an_unscheduled_day_is_reported_separately():
    result = run([scheduled(-3)], logs(-3, 3) + logs(-2, 2))
    assert result["unplanned_training_days"] == [d(-2)]
    assert result["counts"]["eligible"] == 1  # the extra day neither helps nor hurts the rate


def test_weekly_figures_only_include_elapsed_workouts():
    result = run([scheduled(-9), scheduled(-2), scheduled(0), scheduled(3)], logs(-9, 3))
    assert sum(w["eligible"] for w in result["weekly"]) == 2
    assert sum(w["completed"] for w in result["weekly"]) == 1


def test_the_context_reports_todays_workout_as_pending_not_missed(env):
    start = TODAY - timedelta(days=14)  # day 1 of iteration 3 falls on today
    env.call(
        "create_workout_plan_batch",
        "alice",
        name="Adherence",
        start_date=start.isoformat(),
        end_date=(start + timedelta(days=84)).isoformat(),
        days=[
            {
                "name": "Upper",
                "weekday": start.isoweekday(),
                "exercises": [
                    {"exercise_id": 1, "order": 1, "sets": 3, "min_reps": 5, "weight": 80}
                ],
            }
        ],
        idempotency_key=key(),
    )
    world = env.world("alice")
    rid = next(iter(world.routines))
    for offset in (14, 7):  # the two earlier Upper days were fully done
        for _ in range(3):
            world.add_log(d(-offset), 1, 5, 80, routine=rid)
    ctx = env.call("get_coaching_context", "alice", include=["adherence"])
    a = ctx["adherence"]
    assert (a["counts"]["scheduled"], a["counts"]["pending"], a["counts"]["upcoming"]) == (4, 1, 1)
    assert a["counts"]["eligible"] == 2 and a["counts"]["completed"] == 2
    assert a["completion_rate"] == 1.0 and a["missed_dates"] == []
    assert a["as_of_date"] == date.today().isoformat() or a["as_of_date"] == d(0)
    # train today and it counts
    for _ in range(3):
        world.add_log(d(0), 1, 5, 80, routine=rid)
    a = env.call("get_coaching_context", "alice", include=["adherence"])["adherence"]
    assert a["counts"]["completed"] == 3 and a["counts"]["pending"] == 0
