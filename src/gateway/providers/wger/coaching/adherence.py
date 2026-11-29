"""Workout adherence: one status per scheduled training day, and rates over elapsed days only.

A routine schedules workouts on dates (``date-sequence-gym``). Each scheduled training day is
classified against what the user logged, using the user's *local* calendar (``today`` is a local
date, see ``context.resolve_timezone``):

==================== ===========================================================================
``upcoming``         the date is after today
``pending``          today, nothing logged yet (the user still has the day to do it)
``in_progress``      today, some sets logged (fewer than prescribed) or a session was opened
``completed``        every prescribed set has a logged set that day (no prescription: any logged
                     set or session counts)
``partially_completed`` an earlier day with some, but not all, of the prescribed sets logged (a
                     session with no sets logged counts here too)
``missed``           an earlier day with no logged set and no session
==================== ===========================================================================

``excused`` is not supported: wger has no way to excuse a workout, so a skipped day is ``missed``.

Counts: ``scheduled`` (everything listed), ``upcoming``, ``pending``, ``in_progress``, ``due``
(scheduled before today: their opportunity has elapsed), ``completed``, ``partially_completed``,
``missed`` and ``eligible`` (``due`` plus today's workout once it is ``completed``). The rates use
``eligible`` only, so a workout that is not yet due can never lower them; with nothing eligible the
rates are ``null``, never 0.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any

from gateway.providers.wger import metrics

UPCOMING_DAYS = 7  # how far ahead the scheduled list looks (they never count toward the rates)


def _rate(numerator: float, denominator: float) -> float | None:
    return round(numerator / denominator, 2) if denominator else None


def _session_day(session: dict[str, Any]) -> str:
    return str(session.get("date") or session.get("datetime_start") or "")[:10]


def _session_open(session: dict[str, Any]) -> bool:
    started = session.get("time_start") or session.get("datetime_start")
    ended = session.get("time_end") or session.get("datetime_end")
    return bool(started) and not ended


def _planned_sets(item: dict[str, Any]) -> int:
    """Prescribed sets of one scheduled day.

    wger's gym-mode sequence lists one entry per set; an entry that instead carries a ``sets``
    count (display mode) is counted by that number. Both give the same total.
    """
    per_entry: dict[Any, list[dict[str, Any]]] = defaultdict(list)
    for slot in item.get("slots") or []:
        for index, entry in enumerate(slot.get("sets") or []):
            per_entry[entry.get("slot_entry_id", (id(slot), index))].append(entry)
    total = 0
    for entries in per_entry.values():
        counted = entries[0].get("sets")
        total += len(entries) if len(entries) > 1 or not isinstance(counted, int) else counted
    return total


def classify(
    sequence: list[dict[str, Any]],
    logs: list[dict[str, Any]],
    sessions: list[dict[str, Any]],
    *,
    routine_id: int,
    first: date,
    today: date,
) -> dict[str, Any]:
    """Classify every scheduled training day in ``[first, today + UPCOMING_DAYS]``."""
    last = today + timedelta(days=UPCOMING_DAYS)
    logged_sets: dict[str, int] = defaultdict(int)
    for row in logs:
        if row.get("routine") in (None, routine_id):
            logged_sets[metrics.day_of(row)] += 1
    session_days: dict[str, bool] = {}
    for session in sessions:
        day = _session_day(session)
        if day:
            session_days[day] = session_days.get(day, False) or _session_open(session)
    # a day with logged sets counts as trained even without a session record
    trained = {d for d, n in logged_sets.items() if n} | set(session_days)

    workouts: list[dict[str, Any]] = []
    scheduled_dates: set[str] = set()
    for item in sequence:
        day = item.get("day")
        when = str(item.get("date"))[:10]
        if not day or day.get("is_rest") or not first.isoformat() <= when <= last.isoformat():
            continue
        scheduled_dates.add(when)
        planned = _planned_sets(item)
        logged = logged_sets.get(when, 0)
        has_session = when in session_days
        if when > today.isoformat():
            status = "upcoming"
        elif (planned and logged >= planned) or (not planned and (logged or has_session)):
            status = "completed"
        elif logged or has_session:
            status = "in_progress" if when == today.isoformat() else "partially_completed"
        else:
            status = "pending" if when == today.isoformat() else "missed"
        workouts.append(
            {
                "date": when,
                "day_id": day.get("id"),
                "day_name": day.get("name"),
                "iteration": item.get("iteration"),
                "status": status,
                "planned_sets": planned if planned else None,
                "logged_sets": logged,
            }
        )
    workouts.sort(key=lambda w: (w["date"], w["day_id"] or 0))

    def count(status: str) -> int:
        return sum(1 for w in workouts if w["status"] == status)

    today_iso = today.isoformat()
    due = [w for w in workouts if w["date"] < today_iso]
    eligible = due + [w for w in workouts if w["date"] == today_iso and w["status"] == "completed"]
    completed = [w for w in eligible if w["status"] == "completed"]
    with_plan = [w for w in eligible if w["planned_sets"]]
    weeks: dict[str, dict[str, int]] = defaultdict(lambda: {"eligible": 0, "completed": 0})
    for w in eligible:
        bucket = weeks[metrics.bucket_key(w["date"], "week")]
        bucket["eligible"] += 1
        bucket["completed"] += 1 if w["status"] == "completed" else 0
    return {
        "counts": {
            "scheduled": len(workouts),
            "upcoming": count("upcoming"),
            "pending": count("pending"),
            "in_progress": count("in_progress"),
            "due": len(due),
            "eligible": len(eligible),
            "completed": len(completed),
            "partially_completed": count("partially_completed"),
            "missed": count("missed"),
        },
        "completion_rate": _rate(len(completed), len(eligible)),
        "set_completion_rate": _rate(
            sum(min(w["logged_sets"], w["planned_sets"]) for w in with_plan),
            sum(w["planned_sets"] for w in with_plan),
        ),
        "missed_dates": [w["date"] for w in due if w["status"] == "missed"],
        "unplanned_training_days": sorted(
            d for d in trained if d not in scheduled_dates and first.isoformat() <= d <= today_iso
        ),
        "weekly": [{"week_start": k, **v} for k, v in sorted(weeks.items())],
        "workouts": workouts,
    }
