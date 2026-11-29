"""Training analytics computed from the user's wger workout logs.

wger has no analytics endpoint for these questions, so they are derived here from logged
sets. Volume is reps x weight in kilograms (pounds are converted); sets counted in other
units (seconds, plates, ...) count toward ``sets`` only. Never let the model add these up
itself: the totals below are the answer.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.exercises import exercise_summary, language_or_default

_LB_TO_KG = 0.45359237
_MAX_LOGS = 5000
Metric = Literal["volume_kg", "sets", "reps"]
Bucket = Literal["day", "week", "month"]
_DEFAULT_METRICS: tuple[Metric, ...] = ("volume_kg", "sets")


class WeeklySummaryInput(BaseModel):
    days: int = Field(7, ge=1, le=90, description="Look back this many days.")


class ExerciseHistoryInput(BaseModel):
    exercise_id: int = Field(..., ge=1, description="Exercise id from fitness_search_exercises.")
    days: int = Field(90, ge=1, le=730, description="Look back this many days.")
    limit: int = c.limit_field(500, 2000, "sets")


class PersonalRecordsInput(BaseModel):
    exercise_id: int | None = Field(None, ge=1, description="One exercise; omit for all.")
    days: int = Field(730, ge=1, le=3650, description="Look back this many days.")


class VolumeTrendInput(BaseModel):
    days: int = Field(60, ge=1, le=730, description="Look back this many days.")
    bucket: Bucket = Field("week", description="Group by day, week (Monday start) or month.")
    metrics: list[Metric] | None = Field(None, description="Defaults to volume_kg and sets.")


class ComparePeriodsInput(BaseModel):
    window_days: Annotated[int, Field(ge=1, le=365)] = Field(
        7, description="Length of each period in days."
    )
    gap_days: Annotated[int, Field(ge=0, le=365)] = Field(
        0, description="Days skipped between the earlier period and the current one."
    )
    metrics: list[Metric] | None = Field(None, description="Defaults to volume_kg, sets and reps.")


def _logs(
    w: WgerClient, first: date, last: date | None = None, exercise_id: int | None = None
) -> list[dict[str, Any]]:
    return w.paginate(
        "workoutlog",
        _MAX_LOGS,
        exercise=exercise_id,
        ordering="date",
        **c.day_range(first, last or date.today()),
    )


def _kg(row: dict[str, Any]) -> float | None:
    if row.get("weight") is None:
        return None
    weight = float(row["weight"])
    unit = row.get("weight_unit")
    if unit == c.WEIGHT_UNIT_IDS["kg"]:
        return weight
    if unit == c.WEIGHT_UNIT_IDS["lb"]:
        return weight * _LB_TO_KG
    return None


def _reps(row: dict[str, Any]) -> float | None:
    """Repetitions only: a set counted in seconds or metres has no rep count."""
    unit = row.get("repetitions_unit")
    if row.get("repetitions") is None or unit not in (None, c.REPETITION_UNIT_IDS["repetitions"]):
        return None
    return float(row["repetitions"])


def _day(row: dict[str, Any]) -> str:
    return str(row.get("date"))[:10]


def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    reps = volume = 0.0
    for row in rows:
        r, kg = _reps(row), _kg(row)
        reps += r or 0
        volume += (r or 0) * (kg or 0)
    return {"sets": len(rows), "reps": round(reps, 1), "volume_kg": round(volume, 1)}


def _names(w: WgerClient, ids: set[int]) -> dict[int, str | None]:
    if not ids:
        return {}
    language = language_or_default(None)
    lang_id = c.language_id(w, language)
    rows = w.paginate("exerciseinfo", len(ids), id__in=sorted(ids), language__code=language)
    return {r["id"]: exercise_summary(r, lang_id)["name"] for r in rows if "id" in r}


def _epley(weight: float, reps: float) -> float:
    return weight * (1 + reps / 30)


def get_weekly_summary(args: WeeklySummaryInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    first = date.today() - timedelta(days=args.days - 1)
    rows = _logs(w, first)
    by_exercise: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if isinstance(row.get("exercise"), int):
            by_exercise[row["exercise"]].append(row)
    names = _names(w, set(by_exercise))
    exercises = []
    for exercise_id, group in by_exercise.items():
        weights = [kg for kg in map(_kg, group) if kg is not None]
        exercises.append(
            {
                "exercise_id": exercise_id,
                "exercise_name": names.get(exercise_id),
                **_totals(group),
                "max_weight_kg": round(max(weights), 1) if weights else None,
            }
        )
    exercises.sort(key=lambda e: e["volume_kg"], reverse=True)
    return {
        "from": first.isoformat(),
        "to": date.today().isoformat(),
        "training_days": len({_day(r) for r in rows}),
        "totals": _totals(rows),
        "exercises": exercises,
        "truncated": len(rows) >= _MAX_LOGS,
    }


def get_exercise_history(args: ExerciseHistoryInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    first = date.today() - timedelta(days=args.days - 1)
    rows = _logs(w, first, exercise_id=args.exercise_id)[-args.limit :]
    days: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        days[_day(row)].append(row)
    sessions = []
    for day, group in sorted(days.items(), reverse=True):
        heaviest = max(group, key=lambda r: _kg(r) or 0)
        sessions.append(
            {
                "date": day,
                **_totals(group),
                "top_set": {
                    "reps": heaviest.get("repetitions"),
                    "weight": heaviest.get("weight"),
                    "weight_unit": c.weight_unit_name(heaviest.get("weight_unit")),
                    "rir": heaviest.get("rir"),
                },
            }
        )
    return {"exercise_id": args.exercise_id, "from": first.isoformat(), "sessions": sessions}


def get_personal_records(args: PersonalRecordsInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    first = date.today() - timedelta(days=args.days - 1)
    rows = _logs(w, first, exercise_id=args.exercise_id)
    best: dict[int, dict[str, Any]] = {}
    for row in rows:
        exercise_id, kg, reps = row.get("exercise"), _kg(row), _reps(row)
        if not isinstance(exercise_id, int) or kg is None or reps is None or kg <= 0:
            continue
        record = best.setdefault(exercise_id, {})
        if kg > record.get("max_weight_kg", 0):
            record.update(
                max_weight_kg=round(kg, 1), max_weight_reps=reps, max_weight_date=_day(row)
            )
        estimate = _epley(kg, reps)
        if estimate > record.get("estimated_1rm_kg", 0):
            record.update(estimated_1rm_kg=round(estimate, 1), estimated_1rm_date=_day(row))
        if reps > record.get("max_reps", 0):
            record.update(max_reps=reps, max_reps_weight_kg=round(kg, 1), max_reps_date=_day(row))
    names = _names(w, set(best))
    return {
        "from": first.isoformat(),
        "estimate": "estimated_1rm_kg uses the Epley formula: weight x (1 + reps / 30)",
        "records": [
            {"exercise_id": i, "exercise_name": names.get(i), **record}
            for i, record in sorted(best.items())
        ],
    }


def _bucket_key(day: str, bucket: str) -> str:
    d = date.fromisoformat(day)
    if bucket == "week":
        return (d - timedelta(days=d.weekday())).isoformat()
    if bucket == "month":
        return d.replace(day=1).isoformat()
    return day


def _pick(totals: dict[str, Any], metrics: list[str]) -> dict[str, Any]:
    return {m: totals[m] for m in metrics}


def get_volume_trend(args: VolumeTrendInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    metrics = list(args.metrics or _DEFAULT_METRICS)
    first = date.today() - timedelta(days=args.days - 1)
    rows = _logs(w, first)
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        buckets[_bucket_key(_day(row), args.bucket)].append(row)
    return {
        "bucket": args.bucket,
        "from": first.isoformat(),
        "points": [
            {"period_start": key, **_pick(_totals(group), metrics)}
            for key, group in sorted(buckets.items())
        ],
        "truncated": len(rows) >= _MAX_LOGS,
    }


def compare_periods(args: ComparePeriodsInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    metrics = list(args.metrics or ("volume_kg", "sets", "reps"))
    today = date.today()
    cur_first = today - timedelta(days=args.window_days - 1)
    prev_last = cur_first - timedelta(days=1 + args.gap_days)
    prev_first = prev_last - timedelta(days=args.window_days - 1)
    rows = _logs(w, prev_first, today)
    current = _pick(_totals([r for r in rows if _day(r) >= cur_first.isoformat()]), metrics)
    previous = _pick(
        _totals([r for r in rows if prev_first.isoformat() <= _day(r) <= prev_last.isoformat()]),
        metrics,
    )
    change = {
        m: {
            "delta": round(current[m] - previous[m], 1),
            "percent": round((current[m] - previous[m]) / previous[m] * 100, 1)
            if previous[m]
            else None,
        }
        for m in metrics
    }
    return {
        "current": {"from": cur_first.isoformat(), "to": today.isoformat(), **current},
        "previous": {"from": prev_first.isoformat(), "to": prev_last.isoformat(), **previous},
        "change": change,
    }


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "get_weekly_summary",
        "Training totals for the last N days (default 7): sets, reps and volume overall and "
        "per exercise, training days and the heaviest weight. Volume is reps x weight in kg. "
        "Report these numbers as given instead of adding sets up yourself.",
        WeeklySummaryInput,
        get_weekly_summary,
    )
    add(
        registry,
        "get_exercise_history",
        "Per-day history of one exercise: sets, reps, volume and the top set of each day, "
        "newest first.",
        ExerciseHistoryInput,
        get_exercise_history,
    )
    add(
        registry,
        "get_personal_records",
        "Personal records per exercise: heaviest weight, best estimated one-rep max (Epley) "
        "and most reps, each with its date.",
        PersonalRecordsInput,
        get_personal_records,
    )
    add(
        registry,
        "get_volume_trend",
        "Volume, sets and/or reps grouped by day, week or month over the last N days, for "
        "charting progress.",
        VolumeTrendInput,
        get_volume_trend,
    )
    add(
        registry,
        "compare_periods",
        "Compare the last N days with the N days before them (optionally with a gap): totals "
        "of each period and the change in absolute and percent terms.",
        ComparePeriodsInput,
        compare_periods,
    )
