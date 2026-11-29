"""``fitness_get_coaching_context``: everything needed to judge progress, in one read.

Returns structured data only, never advice. All numbers are computed here deterministically
(rounded to two decimals) from wger records and the coaching documents in Capella. Data that
does not exist is ``null`` with a ``missing`` status in ``data_quality``; ``0`` appears only when
a zero was recorded or counted. Each section is fetched on its own, so one failing source marks
that section ``unavailable`` instead of failing the call (except a missing or rejected wger key,
which the user has to fix).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.wger import common as c
from gateway.providers.wger import metrics, nutrition
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.coaching import (
    adherence,
    checkins,
    nutrition_plan,
    plan_store,
    store,
    strategy,
)
from gateway.providers.wger.coaching import snapshot as snap
from gateway.providers.wger.coaching.models import IanaZone, Strict
from gateway.storage.capella import errors as storage

TOOL = "get_coaching_context"
SectionName = Literal[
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
]
SECTIONS: tuple[str, ...] = (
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
)
# How old the latest record may be before the section is reported as stale.
STALE_DAYS = {"performance": 14, "body": 14, "nutrition": 7, "recovery": 7}
_USER_ACTION = {"not_connected", "reauth_required"}
_MACROS = ("energy_kcal", "protein_g", "carbohydrates_g", "fat_g", "fiber_g")
_TARGET_KEYS = {
    "energy_kcal": "calories_kcal",
    "protein_g": "protein_g",
    "carbohydrates_g": "carbohydrates_g",
    "fat_g": "fat_g",
    "fiber_g": "fibre_g",
}


class ContextInput(Strict):
    lookback_days: int = Field(28, ge=7, le=180, description="Days of history to summarise.")
    include: list[SectionName] | None = Field(
        None, description="Sections to return; all of them by default."
    )
    as_of: datetime | None = Field(None, description="Evaluate as of this time; default now (UTC).")
    timezone: IanaZone | None = Field(
        None,
        description="IANA timezone deciding which calendar date 'today' is. Defaults to the "
        "timezone saved in the strategy assessment, else UTC.",
    )


class DataQuality(BaseModel):
    status: Literal["ok", "missing", "stale", "unavailable", "not_requested"]
    last_recorded: str | None = None
    age_days: int | None = None
    reason: str | None = None


class Window(BaseModel):
    start: str
    end: str
    lookback_days: int
    weight_unit: str | None
    timezone: str = "UTC"
    timezone_source: Literal["input", "assessment", "default"] = "default"


class CoachingContext(BaseModel):
    as_of: str
    window: Window
    profile: dict[str, Any] | None = None
    goals: list[dict[str, Any]] | None = None
    strategy: dict[str, Any] | None = None
    plan: dict[str, Any] | None = None
    adherence: dict[str, Any] | None = None
    performance: dict[str, Any] | None = None
    body: dict[str, Any] | None = None
    nutrition: dict[str, Any] | None = None
    recovery: dict[str, Any] | None = None
    decisions: dict[str, Any] | None = None
    data_quality: dict[str, DataQuality]


def _r(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def _mean(values: list[float]) -> float | None:
    return _r(sum(values) / len(values)) if values else None


def _slope_per_week(points: list[tuple[date, float]]) -> float | None:
    """Least-squares slope in units per week; ``None`` below two distinct days."""
    if len({d for d, _v in points}) < 2:
        return None
    origin = points[0][0]
    xs = [(d - origin).days for d, _v in points]
    ys = [v for _d, v in points]
    mean_x, mean_y = sum(xs) / len(xs), sum(ys) / len(ys)
    denominator = sum((x - mean_x) ** 2 for x in xs)
    if denominator == 0:
        return None
    return _r(
        7 * sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / denominator
    )


def _quality(
    last: str | None, today: date, stale_after: int | None, *, reason: str | None = None
) -> DataQuality:
    if last is None:
        return DataQuality(status="missing", reason=reason or "nothing recorded in this window")
    age = (today - date.fromisoformat(last[:10])).days
    stale = stale_after is not None and age > stale_after
    return DataQuality(
        status="stale" if stale else "ok",
        last_recorded=last[:10],
        age_days=age,
        reason=f"latest record is {age} days old" if stale else reason,
    )


class _Run:
    """One context computation: shared lookups (fetched once) and per-section quality."""

    def __init__(self, w: WgerClient, ctx: CallContext, args: ContextInput) -> None:
        self.w, self.ctx, self.args = w, ctx, args
        self.as_of = (args.as_of or store.now()).astimezone(UTC)
        self._cache: dict[str, Any] = {}
        self.tz, self.tz_source = self._resolve_timezone()
        self.today = self.as_of.astimezone(self.tz).date()
        self.start = self.today - timedelta(days=args.lookback_days - 1)
        self.quality: dict[str, DataQuality] = {}
        self.wanted = set(args.include or SECTIONS)

    def _resolve_timezone(self) -> tuple[ZoneInfo, Literal["input", "assessment", "default"]]:
        return self.cached(
            "timezone",
            lambda: strategy.resolve_timezone(self.ctx, self.args.timezone, self.as_of),
        )

    def cached(self, key: str, build: Callable[[], Any]) -> Any:
        if key not in self._cache:
            self._cache[key] = build()
        return self._cache[key]

    def section(self, name: str, build: Callable[[], tuple[Any, DataQuality]]) -> Any:
        if name not in self.wanted:
            self.quality[name] = DataQuality(status="not_requested")
            return None
        try:
            data, quality = build()
        except ToolError as exc:
            if exc.error_code in _USER_ACTION:
                raise
            self.quality[name] = DataQuality(
                status="unavailable", reason=f"{exc.error_code}: {exc}"
            )
            return None
        except storage.StorageError as exc:
            self.quality[name] = DataQuality(
                status="unavailable", reason=f"{exc.error_code}: {exc}"
            )
            return None
        self.quality[name] = quality
        return data

    # -- shared lookups -------------------------------------------------------------------------

    def strategy_doc(self) -> dict[str, Any] | None:
        return self.cached("strategy", lambda: strategy.strategy_at(self.ctx, self.as_of))

    def strategy_content(self) -> dict[str, Any] | None:
        doc = self.strategy_doc()
        return None if doc is None else strategy.open_content(doc)

    def weight_unit(self) -> str | None:
        return self.cached("unit", lambda: c.read_weight_unit(self.w))

    def logs(self) -> list[dict[str, Any]]:
        return self.cached("logs", lambda: metrics.logs(self.w, self.start, self.today))

    def routine(self) -> dict[str, Any] | None:
        """The active routine: one the coaching tools track wins, else the newest in range."""

        def find() -> dict[str, Any] | None:
            rows = self.w.paginate("routine", 100, is_template=False, ordering="-created")
            active = [
                r
                for r in rows
                if str(r.get("start") or "")[:10]
                <= self.today.isoformat()
                <= str(r.get("end") or "9999")[:10]
            ]
            if not active:
                return None
            try:
                tracked: dict[int, dict[str, Any]] | None = plan_store.tracked_routines(
                    self.ctx, [r["id"] for r in active]
                )
            except (storage.StorageError, ToolError):
                tracked = None  # coaching storage is down: the wger routine is still known
            known = tracked or {}
            # wger also lists other users' public routines: take the first one that is ours.
            ordered = [r for r in active if r["id"] in known] + [
                r for r in active if r["id"] not in known
            ]
            for row in ordered[:5]:
                try:
                    structure = snap.fetch_structure(self.w, row["id"])
                except ToolError as exc:
                    if exc.error_code == "not_found":
                        continue
                    raise
                return {
                    "row": row,
                    "head": known.get(row["id"]),
                    "versions_known": tracked is not None,
                    "structure": structure,
                }
            return None

        return self.cached("routine", find)

    def sequence(self, routine_id: int) -> list[dict[str, Any]]:
        return self.cached(f"seq{routine_id}", lambda: snap.fetch_sequence(self.w, routine_id))

    def names(self, ids: set[int]) -> dict[int, str | None]:
        return metrics.names(self.w, ids) if ids else {}


# --- sections ------------------------------------------------------------------------------------


def _profile(run: _Run) -> tuple[Any, DataQuality]:
    content = run.strategy_content()
    if content is None or content.get("assessment") is None:
        return None, DataQuality(status="missing", reason="no assessment saved yet")
    doc = run.strategy_doc()
    return content["assessment"], _quality(doc["effective_from"], run.today, None)


def _goal_progress(run: _Run, goal: dict[str, Any]) -> float | None:
    """The current value of a goal's metric, when it can be computed exactly."""
    metric = goal["metric"]
    if metric == "body_weight":
        rows = run.w.paginate("weightentry", 1, ordering="-date")
        return _r(float(rows[0]["weight"])) if rows and rows[0].get("weight") is not None else None
    if metric in ("exercise_e1rm", "exercise_weight"):
        best = None
        for row in run.logs():
            if row.get("exercise") != goal.get("exercise_id"):
                continue
            kg, reps = metrics.kg(row), metrics.reps(row)
            if kg is None or reps is None or kg <= 0:
                continue
            value = metrics.epley(kg, reps) if metric == "exercise_e1rm" else kg
            best = value if best is None else max(best, value)
        return _r(best)
    if metric == "weekly_sessions":
        days = {metrics.day_of(r) for r in run.logs()}
        weeks = run.args.lookback_days / 7
        return _r(len(days) / weeks) if run.logs() else None
    if metric == "weekly_volume":
        if not run.logs():
            return None
        return _r(metrics.totals(run.logs())["volume_kg"] / (run.args.lookback_days / 7))
    return None


def _goals(run: _Run) -> tuple[Any, DataQuality]:
    content = run.strategy_content()
    if content is None or not content["goals"]:
        return None, DataQuality(status="missing", reason="no goals saved yet")
    out = []
    for goal in content["goals"]:
        current = _goal_progress(run, goal)
        target_date = goal.get("target_date")
        out.append(
            {
                **goal,
                "current": current,
                "remaining": _r(goal["target"] - current) if current is not None else None,
                "days_to_target_date": (date.fromisoformat(target_date) - run.today).days
                if target_date
                else None,
                "current_note": (
                    "kg, from logged sets (Epley estimate for e1RM)"
                    if goal["metric"].startswith("exercise_")
                    else None
                ),
            }
        )
    return out, DataQuality(status="ok")


def _strategy(run: _Run) -> tuple[Any, DataQuality]:
    doc = run.strategy_doc()
    if doc is None:
        return None, DataQuality(status="missing", reason="no strategy in effect at this time")
    content = strategy.open_content(doc)
    review = content.get("review_frequency_days")
    effective = store.parse_iso(doc["effective_from"])
    due = (effective + timedelta(days=review)) if review else None
    overdue = bool(due and due < run.as_of)
    data = {
        "strategy_id": str(strategy.head_id(run.ctx)),
        "version": doc.get("version", doc.get("current_version")),
        "effective_from": doc["effective_from"],
        "reason": doc.get("reason"),
        "review_frequency_days": review,
        "next_review_due": None if due is None else store.iso(due),
        "review_overdue": overdue if review else None,
        **{
            k: content[k]
            for k in (
                "training_strategy",
                "cardio_strategy",
                "nutrition_strategy",
                "recovery_strategy",
                "adjustment_rules",
            )
        },
    }
    quality = DataQuality(
        status="stale" if overdue else "ok",
        last_recorded=doc["effective_from"][:10],
        reason="the strategy review is overdue" if overdue else None,
    )
    return data, quality


def _plan(run: _Run) -> tuple[Any, DataQuality]:
    found = run.routine()
    if found is None:
        return None, DataQuality(status="missing", reason="no routine covers this date")
    row, head = found["row"], found["head"]
    structure = found["structure"]
    sequence = run.sequence(row["id"])
    exercise_ids = {
        e["exercise_id"] for _d, _s, e in snap.all_entries(structure) if e["exercise_id"]
    }
    names = run.names(exercise_ids)
    meta = head["meta"] if head else {"start_weekday": None}
    upcoming = [i for i in sequence if str(i.get("date"))[:10] >= run.today.isoformat()]
    current_iteration = (upcoming[0] if upcoming else (sequence[-1] if sequence else {})).get(
        "iteration"
    )
    days = []
    for day in structure["days"]:
        occurrence = next(
            (i for i in upcoming if (i.get("day") or {}).get("id") == day["id"]), None
        )
        prescribed: dict[int, dict[str, Any]] = {}
        for slot in (occurrence or {}).get("slots") or []:
            for entry in slot.get("sets") or []:
                prescribed[entry["slot_entry_id"]] = {
                    "sets": entry.get("sets"),
                    "max_sets": entry.get("max_sets"),
                    "reps": entry.get("repetitions"),
                    "max_reps": entry.get("max_repetitions"),
                    "reps_unit": entry.get("repetitions_unit"),
                    "weight": entry.get("weight"),
                    "max_weight": entry.get("max_weight"),
                    "weight_unit": c.weight_unit_name(entry.get("weight_unit")),
                    "rir": entry.get("rir"),
                    "rest_seconds": entry.get("rest"),
                }
        days.append(
            {
                "day_id": day["id"],
                "name": day["name"],
                "order": day["order"],
                "weekday": snap.weekday_of(day["order"], meta["start_weekday"])
                if meta.get("start_weekday")
                else None,
                "is_rest": day["is_rest"],
                "next_date": None if occurrence is None else str(occurrence["date"])[:10],
                "next_iteration": None if occurrence is None else occurrence.get("iteration"),
                "exercises": [
                    {
                        "slot_entry_id": e["id"],
                        "slot_id": s["id"],
                        "exercise_id": e["exercise_id"],
                        "exercise_name": names.get(e["exercise_id"]),
                        "order": e["order"],
                        "type": e["type"],
                        "comment": e["comment"] or None,
                        "prescription": prescribed.get(e["id"]),
                    }
                    for s in day["slots"]
                    for e in s["entries"]
                ],
            }
        )
    data = {
        "routine_id": row["id"],
        "name": row.get("name"),
        "start": str(row.get("start"))[:10],
        "end": str(row.get("end"))[:10],
        "plan_version": int(head["version"]) if head else (0 if found["versions_known"] else None),
        "tracked": head is not None if found["versions_known"] else None,
        "strategy_id": head.get("strategy_id") if head else None,
        "strategy_version": head.get("strategy_version") if head else None,
        "current_iteration": current_iteration,
        "days": days,
    }
    reason = (
        None if found["versions_known"] else "coaching storage is unavailable: plan_version unknown"
    )
    return data, DataQuality(
        status="ok",
        last_recorded=str(row.get("start"))[:10],
        reason=reason,
    )


def _adherence(run: _Run) -> tuple[Any, DataQuality]:
    found = run.routine()
    if found is None:
        return None, DataQuality(status="missing", reason="no active routine to compare against")
    routine_id = found["row"]["id"]
    sessions = run.w.paginate(
        "workoutsession", 500, **c.day_range(run.start, run.today, "datetime_start")
    )
    result = adherence.classify(
        run.sequence(routine_id),
        run.logs(),
        sessions,
        routine_id=routine_id,
        first=run.start,
        today=run.today,
    )
    data = {"routine_id": routine_id, "as_of_date": run.today.isoformat(), **result}
    if not result["workouts"]:
        return data, DataQuality(
            status="missing", reason="no workouts were scheduled in this window"
        )
    if result["counts"]["eligible"] == 0:
        return data, DataQuality(
            status="missing", reason="no scheduled workout is due yet: no rate to report"
        )
    return data, DataQuality(status="ok")


def _performance(run: _Run) -> tuple[Any, DataQuality]:
    rows = run.logs()
    if not rows:
        return None, DataQuality(status="missing", reason="no sets were logged in this window")
    by_exercise: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if isinstance(row.get("exercise"), int):
            by_exercise[row["exercise"]].append(row)
    names = run.names(set(by_exercise))

    def best_set(group: list[dict[str, Any]]) -> dict[str, Any] | None:
        candidates = [r for r in group if metrics.kg(r) is not None and metrics.reps(r) is not None]
        if not candidates:
            return None
        top = max(candidates, key=lambda r: metrics.epley(metrics.kg(r), metrics.reps(r)))  # type: ignore[arg-type]
        return {
            "date": metrics.day_of(top),
            "weight_kg": _r(metrics.kg(top)),
            "reps": metrics.reps(top),
            "estimated_1rm_kg": _r(metrics.epley(metrics.kg(top), metrics.reps(top))),  # type: ignore[arg-type]
            "rir": float(top["rir"]) if top.get("rir") is not None else None,
        }

    exercises = []
    for exercise_id, group in by_exercise.items():
        by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in group:
            by_day[metrics.day_of(row)].append(row)
        days = sorted(by_day)
        rirs = [float(r["rir"]) for r in group if r.get("rir") is not None]
        targeted = [
            r
            for r in group
            if r.get("repetitions_target") is not None and metrics.reps(r) is not None
        ]
        weekly: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in group:
            weekly[metrics.bucket_key(metrics.day_of(row), "week")].append(row)
        exercises.append(
            {
                "exercise_id": exercise_id,
                "exercise_name": names.get(exercise_id),
                "sessions": len(days),
                "first_date": days[0],
                "last_date": days[-1],
                **metrics.totals(group),
                "average_rir": _mean(rirs),
                "rir_logged_sets": len(rirs),
                "first_session_best": best_set(by_day[days[0]]),
                "last_session_best": best_set(by_day[days[-1]]),
                "window_best": best_set(group),
                "target_comparison": {
                    "sets_with_target": len(targeted),
                    "sets_at_or_above_target_reps": sum(
                        1
                        for r in targeted
                        if metrics.reps(r) >= float(r["repetitions_target"])  # type: ignore[operator]
                    ),
                }
                if targeted
                else None,
                "weekly_volume_kg": [
                    {"week_start": k, "volume_kg": metrics.totals(v)["volume_kg"]}
                    for k, v in sorted(weekly.items())
                ],
            }
        )
    exercises.sort(key=lambda e: e["volume_kg"], reverse=True)
    overall: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        overall[metrics.bucket_key(metrics.day_of(row), "week")].append(row)
    data = {
        "training_days": len({metrics.day_of(r) for r in rows}),
        "totals": metrics.totals(rows),
        "weekly": [
            {
                "week_start": k,
                "training_days": len({metrics.day_of(r) for r in v}),
                **metrics.totals(v),
            }
            for k, v in sorted(overall.items())
        ],
        "exercises": exercises,
        "truncated": len(rows) >= metrics.MAX_LOGS,
    }
    last = max(metrics.day_of(r) for r in rows)
    return data, _quality(last, run.today, STALE_DAYS["performance"])


def _body(run: _Run) -> tuple[Any, DataQuality]:
    entries = run.w.paginate(
        "weightentry", 1000, ordering="date", **c.day_range(run.start, run.today)
    )
    points = [
        (date.fromisoformat(str(e["date"])[:10]), float(e["weight"]))
        for e in entries
        if e.get("weight") is not None and e.get("date")
    ]
    weight: dict[str, Any] | None = None
    last_date: str | None = None
    if points:
        recent = [v for d, v in points if (run.today - d).days < 7]
        weight = {
            "unit": run.weight_unit(),
            "entries": len(points),
            "first": {"date": points[0][0].isoformat(), "value": _r(points[0][1])},
            "last": {"date": points[-1][0].isoformat(), "value": _r(points[-1][1])},
            "change": _r(points[-1][1] - points[0][1]),
            "average_last_7_days": _mean(recent),
            "trend_per_week": _slope_per_week(points),
        }
        last_date = points[-1][0].isoformat()
    measurements: list[dict[str, Any]] | None = None
    measurements_note: str | None = None
    try:
        rows = run.w.paginate(
            "measurement", 3000, ordering="date", **c.day_range(run.start, run.today)
        )
        categories = {
            r["id"]: r
            for r in run.w.paginate("measurement-category", 500)
            if isinstance(r.get("id"), str)
        }
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            grouped[str(row.get("category"))].append(row)
        measurements = []
        for category_id, items in grouped.items():
            values = [float(i["value"]) for i in items if i.get("value") is not None]
            if not values:
                continue
            cat = categories.get(category_id, {})
            measurements.append(
                {
                    "category_id": category_id,
                    "name": cat.get("name"),
                    "unit": cat.get("unit"),
                    "count": len(values),
                    "first": {"date": str(items[0].get("date"))[:10], "value": _r(values[0])},
                    "last": {"date": str(items[-1].get("date"))[:10], "value": _r(values[-1])},
                    "change": _r(values[-1] - values[0]),
                    "min": _r(min(values)),
                    "max": _r(max(values)),
                    "average": _mean(values),
                }
            )
            newest = str(items[-1].get("date"))[:10]
            last_date = max(last_date, newest) if last_date else newest
    except ToolError as exc:
        if exc.error_code in _USER_ACTION:
            raise
        measurements_note = f"measurements unavailable ({exc.error_code})"
    if weight is None and not measurements:
        return None, DataQuality(
            status="missing", reason=measurements_note or "no weight or measurements in this window"
        )
    data = {
        "weight": weight,
        "measurements": measurements,
        "measurements_note": measurements_note,
    }
    quality = _quality(last_date, run.today, STALE_DAYS["body"], reason=measurements_note)
    return data, quality


def _nutrition(run: _Run) -> tuple[Any, DataQuality]:
    """Targets (strategy over the active wger plan, see ``nutrition_plan``) and diary actuals.

    Targets do not depend on food having been logged, and a day without diary entries is missing
    (not counted), never a zero-calorie day.
    """
    content = run.strategy_content()
    strategy_targets = (content or {}).get("nutrition_strategy") or {}
    referenced = strategy_targets.get("wger_nutrition_plan_id")
    plan_note: str | None = None
    try:
        plans = run.w.paginate("nutritionplan", 100, ordering="-creation_date")
    except ToolError as exc:
        if exc.error_code in _USER_ACTION:
            raise
        plans, plan_note = [], f"wger nutrition plans unavailable ({exc.error_code})"
    resolved = nutrition_plan.resolve(plans, run.today, strategy_targets, referenced)
    targets = {k: (None if v is None else _r(float(v))) for k, v in resolved["targets"].items()}
    by_day, truncated = nutrition.diary_by_day(run.w, run.start, run.today)
    days_logged = len(by_day)
    average = {
        macro: _mean([d[macro] for d in by_day.values()]) if by_day else None for macro in _MACROS
    }
    difference = {
        macro: _r(average[macro] - targets[macro])
        if average[macro] is not None and targets[macro] is not None
        else None
        for macro in _MACROS
    }
    sources = set(resolved["target_sources"].values()) - {None}
    data = {
        "targets": targets,
        "targets_source": (sources.pop() if len(sources) == 1 else "mixed" if sources else None),
        "target_sources": resolved["target_sources"],
        "target_conflicts": resolved["conflicts"],
        "wger_plan": resolved["plan"],
        "other_wger_plans": resolved["other_plans"],
        "warnings": resolved["warnings"] + ([plan_note] if plan_note else []),
        "diary_status": "logged" if by_day else "no_entries",
        "days_logged": days_logged,
        "days_without_entries": run.args.lookback_days - days_logged,
        "days_in_window": run.args.lookback_days,
        "average_per_logged_day": average,
        "difference_from_target": difference,
        "truncated": truncated,
    }
    has_targets = any(v is not None for v in targets.values())
    if not by_day:
        if not has_targets:
            return None, DataQuality(
                status="missing",
                reason=plan_note
                or "no nutrition targets and no food diary entries"
                + (
                    "; wger plans exist but none is active on this date"
                    if resolved["other_plans"]
                    else ""
                ),
            )
        return data, DataQuality(
            status="missing", reason="targets known; no food diary entries in this window"
        )
    return data, _quality(max(by_day), run.today, STALE_DAYS["nutrition"])


def _recovery(run: _Run) -> tuple[Any, DataQuality]:
    entries = checkins.load_checkins(run.ctx, run.start, run.today)
    if not entries:
        return None, DataQuality(status="missing", reason="no check-ins logged in this window")

    def values(name: str) -> list[float]:
        return [float(e[name]) for e in entries.values() if e.get(name) is not None]

    fields = (
        "sleep_hours",
        "sleep_quality",
        "stress",
        "soreness",
        "energy",
        "resting_hr",
        "hrv_ms",
        "steps",
    )
    days = sorted(entries)
    data = {
        "days_recorded": len(entries),
        "average": {f: _mean(values(f)) for f in fields},
        "values_recorded": {f: len(values(f)) for f in fields},
        "latest": {"date": days[-1], **checkins.public(entries[days[-1]])},
        "recent_entries": [
            {"date": d, **checkins.public(entries[d], with_notes=True)} for d in days[-14:]
        ],
    }
    return data, _quality(days[-1], run.today, STALE_DAYS["recovery"])


def _decisions(run: _Run) -> tuple[Any, DataQuality]:
    versions = [
        {
            "version": v["version"],
            "effective_from": v["effective_from"],
            "created_at": v["created_at"],
            "reason": v["reason"],
            "changed_sections": v["changed_sections"],
        }
        for v in strategy.recent_versions(run.ctx, 10)
    ]
    revisions: list[dict[str, Any]] = []
    found = run.routine()
    if found is not None:
        for rev in plan_store.recent_revisions(run.ctx, found["row"]["id"], 10):
            revisions.append(
                {
                    "routine_id": rev["routine_id"],
                    "version": rev["version"],
                    "operation": rev["operation"],
                    "created_at": rev["created_at"],
                    "effective_from": rev.get("effective_from"),
                    "reason": rev.get("reason"),
                    "evidence": rev.get("evidence") or [],
                    "applied_changes": len(rev.get("applied_changes") or []),
                    "rollback_of": rev.get("rollback_of"),
                    "strategy_version": rev.get("strategy_version"),
                }
            )
    if not versions and not revisions:
        return None, DataQuality(status="missing", reason="no coaching decisions recorded yet")
    last = max([*(v["created_at"] for v in versions), *(r["created_at"] for r in revisions)])
    return {"strategy_versions": versions, "plan_revisions": revisions}, _quality(
        last, run.today, None
    )


def get_coaching_context(args: ContextInput, ctx: CallContext, session: Session) -> Any:
    run = _Run(c.api(ctx, session), ctx, args)
    unit = run.weight_unit()
    out = {
        "profile": run.section("profile", lambda: _profile(run)),
        "goals": run.section("goals", lambda: _goals(run)),
        "strategy": run.section("strategy", lambda: _strategy(run)),
        "plan": run.section("plan", lambda: _plan(run)),
        "adherence": run.section("adherence", lambda: _adherence(run)),
        "performance": run.section("performance", lambda: _performance(run)),
        "body": run.section("body", lambda: _body(run)),
        "nutrition": run.section("nutrition", lambda: _nutrition(run)),
        "recovery": run.section("recovery", lambda: _recovery(run)),
        "decisions": run.section("decisions", lambda: _decisions(run)),
    }
    context = CoachingContext(
        as_of=store.iso(run.as_of),
        window=Window(
            start=run.start.isoformat(),
            end=run.today.isoformat(),
            lookback_days=args.lookback_days,
            weight_unit=unit,
            timezone=str(run.tz),
            timezone_source=run.tz_source,
        ),
        data_quality=run.quality,
        **out,
    )
    return context.model_dump(mode="json")


DESCRIPTION = (
    "Everything needed to assess progress and adjust the user's program, in one call, as "
    "structured data (no recommendations): the saved assessment (profile, limitations, "
    "equipment, availability), goals with their current value, the strategy in effect (and "
    "when its review is due), the active routine with its plan_version and what is prescribed "
    "next, planned vs completed workouts, per-exercise performance (sets, reps, volume, best "
    "sets, average RiR, weekly volume), body weight trend and measurements, nutrition targets "
    "vs logged intake, recovery check-ins (sleep, stress, soreness) and the previous coaching "
    "decisions with their reasons. data_quality tells, per section, whether data is ok, "
    "missing, stale or unavailable: a missing value is null, never zero. Use the returned "
    "strategy version and plan_version as expected_version / expected_plan_version when "
    "saving. lookback_days (default 28), include (sections) and as_of are optional."
)


def register(registry) -> None:
    c.add_tool(registry, TOOL, DESCRIPTION, ContextInput, get_coaching_context)
