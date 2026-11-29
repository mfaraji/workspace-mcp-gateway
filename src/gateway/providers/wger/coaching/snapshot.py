"""Normalised views of a wger routine, and the pure helpers built on them.

``routine/{id}/structure`` returns the whole routine in one call: days, slots, entries and every
prescription value (a "config") per kind and routine iteration. :func:`normalize_structure`
turns it into a stable shape that is stored with each plan revision and compared by
:func:`diff_snapshots`. Nothing here writes to wger.

wger resolves what is prescribed on a date itself (``date-sequence-display``); the gateway never
re-implements that arithmetic, it only uses the sequence to find which iteration a date falls in.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any

from gateway.providers.registry import ToolError
from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient

# normalised config key -> the list name in the structure response
CONFIG_KEYS: dict[str, str] = {
    "sets": "set_nr_configs",
    "max_sets": "max_set_nr_configs",
    "repetitions": "repetitions_configs",
    "max_repetitions": "max_repetitions_configs",
    "weight": "weight_configs",
    "max_weight": "max_weight_configs",
    "rir": "rir_configs",
    "max_rir": "max_rir_configs",
    "rest": "rest_configs",
    "max_rest": "max_rest_configs",
}
INTEGER_KEYS = ("sets", "max_sets", "rest", "max_rest")

# the prescription fields of a change/progression step -> config key
PRESCRIPTION_KEYS: dict[str, str] = {
    "sets": "sets",
    "min_reps": "repetitions",
    "max_reps": "max_repetitions",
    "weight": "weight",
    "rir": "rir",
    "rest_seconds": "rest",
}
MAX_ROUTINE_DAYS = 120  # wger refuses a routine that spans more days


def endpoint(key: str) -> str:
    """The wger endpoint for configs of this key (``max_weight`` -> ``max-weight-config``)."""
    maximum = key.startswith("max_")
    return c.config_path(key.removeprefix("max_"), maximum)


def wire_value(key: str, value: float) -> int | str | None:
    """A config value as wger expects it: whole numbers for sets and rest, decimal strings else."""
    if key in INTEGER_KEYS:
        return int(round(value))
    return c.decimal(value)


def _num(value: Any) -> float | None:
    return None if value is None else float(value)


def normalize_structure(raw: dict[str, Any]) -> dict[str, Any]:
    """The stable, comparable shape of ``routine/{id}/structure``."""
    days = []
    for day in sorted(raw.get("days") or [], key=lambda d: (d.get("order") or 0, d["id"])):
        slots = []
        for slot in sorted(day.get("slots") or [], key=lambda s: (s.get("order") or 0, s["id"])):
            entries = []
            for entry in sorted(
                slot.get("entries") or [], key=lambda e: (e.get("order") or 0, e["id"])
            ):
                configs = {
                    key: sorted(
                        (
                            {
                                "id": row["id"],
                                "iteration": int(row["iteration"]),
                                "value": _num(row.get("value")),
                                "operation": row.get("operation") or "r",
                                "step": row.get("step") or "na",
                                "repeat": bool(row.get("repeat")),
                            }
                            for row in entry.get(source) or []
                        ),
                        key=lambda r: r["iteration"],
                    )
                    for key, source in CONFIG_KEYS.items()
                }
                entries.append(
                    {
                        "id": entry["id"],
                        "order": entry.get("order") or 0,
                        "exercise_id": entry.get("exercise"),
                        "type": entry.get("type") or "normal",
                        "repetition_unit": entry.get("repetition_unit"),
                        "weight_unit": entry.get("weight_unit"),
                        "comment": entry.get("comment") or "",
                        "configs": configs,
                    }
                )
            slots.append(
                {
                    "id": slot["id"],
                    "order": slot.get("order") or 0,
                    "comment": slot.get("comment") or "",
                    "entries": entries,
                }
            )
        days.append(
            {
                "id": day["id"],
                "order": day.get("order") or 0,
                "name": day.get("name") or "",
                "description": day.get("description") or "",
                "is_rest": bool(day.get("is_rest")),
                "slots": slots,
            }
        )
    return {
        "routine": {
            "id": raw.get("id"),
            "name": raw.get("name"),
            "description": raw.get("description") or "",
            "start": str(raw.get("start") or "")[:10],
            "end": str(raw.get("end") or "")[:10],
            "fit_in_week": bool(raw.get("fit_in_week")),
        },
        "days": days,
    }


def fetch_structure(w: WgerClient, routine_id: int) -> dict[str, Any]:
    """The caller's own routine as a normalised snapshot (``not_found`` if it is not theirs)."""
    raw = w.get(f"routine/{routine_id}/structure")
    if not isinstance(raw, dict) or not raw.get("id"):
        raise ToolError("not_found", f"routine {routine_id} was not found")
    # wger lets a user read other users' public routines; days of those are not listed to us.
    mine = {d["id"] for d in w.paginate("day", 200, routine=routine_id)}
    listed = {d["id"] for d in raw.get("days") or []}
    if listed - mine:
        raise ToolError("not_found", f"routine {routine_id} was not found")
    return normalize_structure(raw)


def fetch_sequence(w: WgerClient, routine_id: int) -> list[dict[str, Any]]:
    """What wger schedules: one item per date with its iteration and day."""
    sequence = w.get(f"routine/{routine_id}/date-sequence-display")
    return [item for item in sequence or [] if isinstance(item, dict)]


# --- lookups -------------------------------------------------------------------------------------


def find_entry(
    snapshot: dict[str, Any], entry_id: int
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    for day in snapshot["days"]:
        for slot in day["slots"]:
            for entry in slot["entries"]:
                if entry["id"] == entry_id:
                    return day, slot, entry
    return None


def find_day(snapshot: dict[str, Any], day_id: int) -> dict[str, Any] | None:
    return next((d for d in snapshot["days"] if d["id"] == day_id), None)


def all_entries(snapshot: dict[str, Any]) -> Iterable[tuple[dict, dict, dict]]:
    for day in snapshot["days"]:
        for slot in day["slots"]:
            for entry in slot["entries"]:
                yield day, slot, entry


# --- iterations ----------------------------------------------------------------------------------


def day_occurrences(sequence: list[dict[str, Any]], day_id: int) -> list[tuple[date, int]]:
    """``(date, iteration)`` of every scheduled occurrence of a day, in date order."""
    out = []
    for item in sequence:
        day = item.get("day") or {}
        if day.get("id") == day_id and item.get("date") is not None:
            out.append((date.fromisoformat(str(item["date"])[:10]), int(item["iteration"])))
    return sorted(out)


def last_iteration(sequence: list[dict[str, Any]]) -> int:
    return max((int(i["iteration"]) for i in sequence if i.get("iteration") is not None), default=1)


def target_iteration(
    sequence: list[dict[str, Any]],
    day_id: int,
    effective_from: date,
    logged_iterations: set[int],
) -> tuple[int, date, bool] | None:
    """The first iteration of a day on or after ``effective_from`` that has no logs yet.

    Returns ``(iteration, date, skipped_logged)`` or ``None`` if the day has no such occurrence.
    """
    skipped = False
    for when, iteration in day_occurrences(sequence, day_id):
        if when < effective_from:
            continue
        if iteration in logged_iterations:
            skipped = True
            continue
        return iteration, when, skipped
    return None


# --- schedule ------------------------------------------------------------------------------------


def weekday_of(order: int, start_weekday: int) -> int:
    """ISO weekday (1-7) the day at ``order`` (1-based) falls on in a 7-day cycle."""
    return (start_weekday - 1 + order - 1) % 7 + 1


def count_workouts(start: date, end: date, cycle: list[bool]) -> int:
    """Training days in ``start..end`` for a repeating cycle (``True`` = training day)."""
    if end < start or not cycle:
        return 0
    span = (end - start).days + 1
    full, rest = divmod(span, len(cycle))
    return full * sum(cycle) + sum(cycle[:rest])


def iterations_in(start: date, end: date, cycle_length: int) -> int:
    span = max((end - start).days + 1, 1)
    return -(-span // cycle_length)


# --- diff ----------------------------------------------------------------------------------------


def _config_view(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "iteration": r["iteration"],
            "value": r["value"],
            "operation": r["operation"],
            "step": r["step"],
            "repeat": r["repeat"],
        }
        for r in rows
    ]


_ENTRY_FIELDS = ("exercise_id", "type", "comment", "order", "repetition_unit", "weight_unit")


def diff_snapshots(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """What changed between two snapshots, per slot entry, day and routine.

    Config ids are ignored (a recreated config is the same prescription); values, iterations
    and operations are compared. Each item is ``{"scope", "id", ..., "changes": {...}}``.
    """
    out: list[dict[str, Any]] = []
    old, new = before["routine"], after["routine"]
    routine_changes = {
        k: {"before": old.get(k), "after": new.get(k)}
        for k in ("name", "description", "start", "end")
        if old.get(k) != new.get(k)
    }
    if routine_changes:
        out.append({"scope": "routine", "id": new.get("id"), "changes": routine_changes})

    old_days = {d["id"]: d for d in before["days"]}
    new_days = {d["id"]: d for d in after["days"]}
    for day_id in sorted(set(old_days) | set(new_days)):
        o, n = old_days.get(day_id), new_days.get(day_id)
        if o is None or n is None:
            out.append(
                {
                    "scope": "day",
                    "id": day_id,
                    "changes": {"day": "added" if o is None else "removed"},
                }
            )
            continue
        changes = {
            k: {"before": o[k], "after": n[k]}
            for k in ("name", "description", "is_rest", "order")
            if o[k] != n[k]
        }
        if changes:
            out.append({"scope": "day", "id": day_id, "changes": changes})

    old_entries = {e["id"]: (d["id"], s, e) for d, s, e in all_entries(before)}
    new_entries = {e["id"]: (d["id"], s, e) for d, s, e in all_entries(after)}
    for entry_id in sorted(set(old_entries) | set(new_entries)):
        o, n = old_entries.get(entry_id), new_entries.get(entry_id)
        if o is None or n is None:
            day_id, _slot, entry = n or o  # type: ignore[misc]
            out.append(
                {
                    "scope": "slot_entry",
                    "id": entry_id,
                    "day_id": day_id,
                    "exercise_id": entry["exercise_id"],
                    "changes": {"slot_entry": "added" if o is None else "removed"},
                    "configs": {
                        k: {
                            "before": [] if o is None else _config_view(v),
                            "after": _config_view(v) if o is None else [],
                        }
                        for k, v in entry["configs"].items()
                        if v
                    },
                }
            )
            continue
        (_od, oslot, oentry), (nday, nslot, nentry) = o, n
        changes = {
            k: {"before": oentry[k], "after": nentry[k]}
            for k in _ENTRY_FIELDS
            if oentry[k] != nentry[k]
        }
        if oslot["order"] != nslot["order"]:
            changes["slot_order"] = {"before": oslot["order"], "after": nslot["order"]}
        configs = {}
        for key in CONFIG_KEYS:
            b, a = _config_view(oentry["configs"][key]), _config_view(nentry["configs"][key])
            if b != a:
                configs[key] = {"before": b, "after": a}
        if changes or configs:
            item: dict[str, Any] = {
                "scope": "slot_entry",
                "id": entry_id,
                "day_id": nday,
                "exercise_id": nentry["exercise_id"],
                "changes": changes,
            }
            if configs:
                item["configs"] = configs
            out.append(item)
    return out


def future_configs(rows: list[dict[str, Any]], iteration: int) -> list[dict[str, Any]]:
    return [r for r in rows if r["iteration"] >= iteration]
