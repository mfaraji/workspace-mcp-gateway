"""Shared helpers over wger workout logs: fetching, unit handling and deterministic totals.

Used by the analytics tools and the coaching context. Volume is reps x weight in kilograms
(pounds are converted); a set counted in seconds or metres has no rep count and adds to
``sets`` only. Missing values stay ``None``: they are never turned into zero here.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.exercises import exercise_summary, language_or_default

LB_TO_KG = 0.45359237
MAX_LOGS = 5000


def logs(
    w: WgerClient, first: date, last: date | None = None, exercise_id: int | None = None
) -> list[dict[str, Any]]:
    return w.paginate(
        "workoutlog",
        MAX_LOGS,
        exercise=exercise_id,
        ordering="date",
        **c.day_range(first, last or date.today()),
    )


def kg(row: dict[str, Any]) -> float | None:
    if row.get("weight") is None:
        return None
    weight = float(row["weight"])
    unit = row.get("weight_unit")
    if unit == c.WEIGHT_UNIT_IDS["kg"]:
        return weight
    if unit == c.WEIGHT_UNIT_IDS["lb"]:
        return weight * LB_TO_KG
    return None


def reps(row: dict[str, Any]) -> float | None:
    """Repetitions only: a set counted in seconds or metres has no rep count."""
    unit = row.get("repetitions_unit")
    if row.get("repetitions") is None or unit not in (None, c.REPETITION_UNIT_IDS["repetitions"]):
        return None
    return float(row["repetitions"])


def day_of(row: dict[str, Any]) -> str:
    return str(row.get("date"))[:10]


def totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total_reps = volume = 0.0
    for row in rows:
        r, weight = reps(row), kg(row)
        total_reps += r or 0
        volume += (r or 0) * (weight or 0)
    return {"sets": len(rows), "reps": round(total_reps, 1), "volume_kg": round(volume, 1)}


def names(w: WgerClient, ids: set[int]) -> dict[int, str | None]:
    if not ids:
        return {}
    language = language_or_default(None)
    lang_id = c.language_id(w, language)
    rows = w.paginate("exerciseinfo", len(ids), id__in=sorted(ids), language__code=language)
    return {r["id"]: exercise_summary(r, lang_id)["name"] for r in rows if "id" in r}


def epley(weight: float, reps: float) -> float:
    return weight * (1 + reps / 30)


def bucket_key(day: str, bucket: str) -> str:
    d = date.fromisoformat(day)
    if bucket == "week":
        return (d - timedelta(days=d.weekday())).isoformat()
    if bucket == "month":
        return d.replace(day=1).isoformat()
    return day
