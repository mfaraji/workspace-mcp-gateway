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
from gateway.providers.wger import metrics as m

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


def get_weekly_summary(args: WeeklySummaryInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    first = date.today() - timedelta(days=args.days - 1)
    rows = m.logs(w, first)
    by_exercise: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if isinstance(row.get("exercise"), int):
            by_exercise[row["exercise"]].append(row)
    names = m.names(w, set(by_exercise))
    exercises = []
    for exercise_id, group in by_exercise.items():
        weights = [kg for kg in map(m.kg, group) if kg is not None]
        exercises.append(
            {
                "exercise_id": exercise_id,
                "exercise_name": names.get(exercise_id),
                **m.totals(group),
                "max_weight_kg": round(max(weights), 1) if weights else None,
            }
        )
    exercises.sort(key=lambda e: e["volume_kg"], reverse=True)
    return {
        "from": first.isoformat(),
        "to": date.today().isoformat(),
        "training_days": len({m.day_of(r) for r in rows}),
        "totals": m.totals(rows),
        "exercises": exercises,
        "truncated": len(rows) >= m.MAX_LOGS,
    }


def get_exercise_history(args: ExerciseHistoryInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    first = date.today() - timedelta(days=args.days - 1)
    rows = m.logs(w, first, exercise_id=args.exercise_id)[-args.limit :]
    days: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        days[m.day_of(row)].append(row)
    sessions = []
    for day, group in sorted(days.items(), reverse=True):
        heaviest = max(group, key=lambda r: m.kg(r) or 0)
        sessions.append(
            {
                "date": day,
                **m.totals(group),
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
    rows = m.logs(w, first, exercise_id=args.exercise_id)
    best: dict[int, dict[str, Any]] = {}
    for row in rows:
        exercise_id, kg, reps = row.get("exercise"), m.kg(row), m.reps(row)
        if not isinstance(exercise_id, int) or kg is None or reps is None or kg <= 0:
            continue
        record = best.setdefault(exercise_id, {})
        if kg > record.get("max_weight_kg", 0):
            record.update(
                max_weight_kg=round(kg, 1), max_weight_reps=reps, max_weight_date=m.day_of(row)
            )
        estimate = m.epley(kg, reps)
        if estimate > record.get("estimated_1rm_kg", 0):
            record.update(estimated_1rm_kg=round(estimate, 1), estimated_1rm_date=m.day_of(row))
        if reps > record.get("max_reps", 0):
            record.update(
                max_reps=reps, max_reps_weight_kg=round(kg, 1), max_reps_date=m.day_of(row)
            )
    names = m.names(w, set(best))
    return {
        "from": first.isoformat(),
        "estimate": "estimated_1rm_kg uses the Epley formula: weight x (1 + reps / 30)",
        "records": [
            {"exercise_id": i, "exercise_name": names.get(i), **record}
            for i, record in sorted(best.items())
        ],
    }


def _pick(totals: dict[str, Any], metrics: list[str]) -> dict[str, Any]:
    return {m: totals[m] for m in metrics}


def get_volume_trend(args: VolumeTrendInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    metrics = list(args.metrics or _DEFAULT_METRICS)
    first = date.today() - timedelta(days=args.days - 1)
    rows = m.logs(w, first)
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        buckets[m.bucket_key(m.day_of(row), args.bucket)].append(row)
    return {
        "bucket": args.bucket,
        "from": first.isoformat(),
        "points": [
            {"period_start": key, **_pick(m.totals(group), metrics)}
            for key, group in sorted(buckets.items())
        ],
        "truncated": len(rows) >= m.MAX_LOGS,
    }


def compare_periods(args: ComparePeriodsInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    metrics = list(args.metrics or ("volume_kg", "sets", "reps"))
    today = date.today()
    cur_first = today - timedelta(days=args.window_days - 1)
    prev_last = cur_first - timedelta(days=1 + args.gap_days)
    prev_first = prev_last - timedelta(days=args.window_days - 1)
    rows = m.logs(w, prev_first, today)
    current = _pick(m.totals([r for r in rows if m.day_of(r) >= cur_first.isoformat()]), metrics)
    previous = _pick(
        m.totals(
            [r for r in rows if prev_first.isoformat() <= m.day_of(r) <= prev_last.isoformat()]
        ),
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
