"""Which nutrition targets apply on a date: the coaching strategy and the user's wger plans.

wger nutrition plans carry the user's calorie and macro goals and a validity range
(``start`` .. ``end``, open-ended when ``end`` is empty). The coaching strategy may carry targets
too. Rules, all deterministic:

1. **State.** On the user's local date a plan is ``active`` (start <= date and the date is not past
   ``end``), ``future`` (starts later) or ``expired`` (ended earlier). Only an active plan supplies
   targets; the others are listed so the caller can see why nothing applies.
2. **Several active plans** (overlap). Order: the plan the strategy references
   (``nutrition_strategy.wger_nutrition_plan_id``), then plans that set at least one goal, then
   the latest ``start``, then the latest ``creation_date``, then the smallest id. The first one
   wins and every other active plan is named in a warning.
3. **Strategy vs plan, per macro.** A target the strategy sets wins; a macro it leaves unset comes
   from the winning plan; with neither it is ``null`` (unknown, never 0). Where both set a macro to
   different values the plan's value is reported under ``conflicts`` so the difference is visible.
"""

from __future__ import annotations

from datetime import date
from typing import Any

# context macro -> (strategy field, wger plan field)
TARGETS = {
    "energy_kcal": ("calories_kcal", "goal_energy"),
    "protein_g": ("protein_g", "goal_protein"),
    "carbohydrates_g": ("carbohydrates_g", "goal_carbohydrates"),
    "fat_g": ("fat_g", "goal_fat"),
    "fiber_g": ("fibre_g", "goal_fiber"),
}


def _day(value: Any) -> date | None:
    text = str(value or "")[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def plan_state(plan: dict[str, Any], today: date) -> str:
    start, end = _day(plan.get("start")), _day(plan.get("end"))
    if start is not None and today < start:
        return "future"
    if end is not None and today > end:
        return "expired"
    return "active"


def _goals(plan: dict[str, Any]) -> dict[str, float | None]:
    return {
        macro: (None if plan.get(field) in (None, "") else float(plan[field]))
        for macro, (_s, field) in TARGETS.items()
    }


def _rank(plan: dict[str, Any], referenced: str | None) -> tuple:
    start = _day(plan.get("start"))
    created = str(plan.get("creation_date") or "")[:10]
    return (
        0 if referenced and str(plan.get("id")) == referenced else 1,
        0 if any(v is not None for v in _goals(plan).values()) else 1,
        -(start.toordinal() if start else 0),
        tuple(-ord(ch) for ch in created),  # latest creation date first
        str(plan.get("id")),
    )


def _summary(plan: dict[str, Any], state: str) -> dict[str, Any]:
    return {
        "plan_id": str(plan.get("id")),
        "description": plan.get("description") or None,
        "start": str(plan.get("start") or "")[:10] or None,
        "end": str(plan.get("end") or "")[:10] or None,
        "state": state,
        "only_logging": plan.get("only_logging"),
    }


def resolve(
    plans: list[dict[str, Any]],
    today: date,
    strategy_targets: dict[str, Any] | None,
    referenced_plan_id: str | None,
) -> dict[str, Any]:
    """The targets in force on ``today`` and where each one came from."""
    strategy_targets = strategy_targets or {}
    states = [(p, plan_state(p, today)) for p in plans]
    active = sorted(
        (p for p, s in states if s == "active"), key=lambda p: _rank(p, referenced_plan_id)
    )
    winner = active[0] if active else None
    warnings: list[str] = []
    if len(active) > 1:
        others = ", ".join(str(p.get("id")) for p in active[1:])
        warnings.append(
            f"{len(active)} nutrition plans are active on {today.isoformat()}; using "
            f"{winner.get('id')} (ignored: {others})"  # type: ignore[union-attr]
        )
    if referenced_plan_id and not any(str(p.get("id")) == referenced_plan_id for p in plans):
        warnings.append(f"the strategy references nutrition plan {referenced_plan_id}, not found")
    elif referenced_plan_id and winner is not None and str(winner.get("id")) != referenced_plan_id:
        warnings.append(
            f"the strategy references nutrition plan {referenced_plan_id}, which is not active "
            f"on {today.isoformat()}"
        )
    plan_goals = _goals(winner) if winner else {}
    targets: dict[str, float | None] = {}
    sources: dict[str, str | None] = {}
    conflicts: list[dict[str, Any]] = []
    for macro, (strategy_field, _plan_field) in TARGETS.items():
        mine, theirs = strategy_targets.get(strategy_field), plan_goals.get(macro)
        if mine is not None:
            targets[macro], sources[macro] = float(mine), "strategy"
            if theirs is not None and float(theirs) != float(mine):
                conflicts.append({"macro": macro, "strategy": float(mine), "wger_plan": theirs})
        elif theirs is not None:
            targets[macro], sources[macro] = theirs, "wger_plan"
        else:
            targets[macro], sources[macro] = None, None
    return {
        "targets": targets,
        "target_sources": sources,
        "conflicts": conflicts,
        "plan": _summary(winner, "active") if winner else None,
        "other_plans": [_summary(p, s) for p, s in states if p is not winner],
        "warnings": warnings,
    }
