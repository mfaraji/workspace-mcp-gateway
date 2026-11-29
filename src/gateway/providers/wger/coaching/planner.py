"""Turns requested plan changes into :class:`Applier` primitives, for future workouts only.

A change takes effect from the first *iteration* of its day that is scheduled on or after
``effective_from`` and has no logged sets yet. wger resolves a prescription per iteration (a
config at iteration N applies from N until a later config), so writing configs at that iteration
leaves every earlier week's prescription untouched. Every operation validates before it mutates,
so a rejected change leaves the working snapshot as it was.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from gateway.providers.registry import ToolError
from gateway.providers.wger import common as c
from gateway.providers.wger.coaching import snapshot as snap
from gateway.providers.wger.coaching.applier import Applier
from gateway.providers.wger.coaching.plan_models import AddedExercise, Change, ProgressionStep


class Rejected(Exception):
    """A change that cannot be applied; it does not stop the other changes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class PlanContext:
    sequence: list[dict[str, Any]]
    effective_from: date
    logged_by_entry: dict[int, set[int]]
    start_weekday: int | None
    missing_exercises: set[int]
    profile_unit: Callable[[], str]
    warnings: list[str] = field(default_factory=list)

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)


def _effective(entry: dict[str, Any], key: str, iteration: int) -> float | None:
    """The value in force at ``iteration``; ``None`` when absent or built from increments."""
    rows = [r for r in entry["configs"][key] if r["iteration"] <= iteration]
    if not rows or rows[-1]["operation"] != "r":
        return None
    return rows[-1]["value"]


class Planner:
    def __init__(self, applier: Applier, pctx: PlanContext) -> None:
        self.a = applier
        self.p = pctx

    @property
    def state(self) -> dict[str, Any]:
        return self.a.state

    # -- lookups --------------------------------------------------------------------------------

    def _entry(self, entry_id: int | None) -> tuple[dict, dict, dict]:
        found = snap.find_entry(self.state, entry_id) if entry_id else None
        if found is None:
            raise Rejected("not_found", f"slot entry {entry_id} is not part of this routine")
        return found

    def _day(self, day_id: int | None) -> dict[str, Any]:
        day = snap.find_day(self.state, day_id) if day_id else None
        if day is None:
            raise Rejected("not_found", f"day {day_id} is not part of this routine")
        return day

    def _logged(self, day: dict[str, Any]) -> set[int]:
        out: set[int] = set()
        for slot in day["slots"]:
            for entry in slot["entries"]:
                out |= self.p.logged_by_entry.get(entry["id"], set())
        return out

    def target(self, day: dict[str, Any]) -> tuple[int, date]:
        found = snap.target_iteration(
            self.p.sequence, day["id"], self.p.effective_from, self._logged(day)
        )
        if found is None:
            raise Rejected(
                "not_in_future",
                f"day '{day['name']}' ({day['id']}) has no unlogged workout scheduled on or after "
                f"{self.p.effective_from}; nothing in the future to change",
            )
        iteration, when, skipped = found
        if skipped:
            self.p.warn(
                f"day '{day['name']}': earlier occurrences already have logged sets, so the change "
                f"starts at iteration {iteration} ({when})"
            )
        return iteration, when

    def _check_exercise(self, exercise_id: int) -> None:
        if exercise_id in self.p.missing_exercises:
            raise Rejected("not_found", f"exercise {exercise_id} is not in the wger catalog")

    # -- shared pieces --------------------------------------------------------------------------

    def _check_range(self, entry: dict, iteration: int, cfg: dict[str, float]) -> None:
        low = cfg.get("repetitions", _effective(entry, "repetitions", iteration))
        high = cfg.get("max_repetitions", _effective(entry, "max_repetitions", iteration))
        if low is not None and high is not None and low > high:
            raise Rejected(
                "invalid_input",
                f"min_reps {low:g} would exceed max_reps {high:g} at iteration {iteration}",
            )

    def _write_values(self, entry: dict, iteration: int, values: dict[str, float]) -> bool:
        cfg = {snap.PRESCRIPTION_KEYS[f]: v for f, v in values.items()}
        self._check_range(entry, iteration, cfg)
        changed = False
        for key, value in cfg.items():
            changed |= self.a.set_config(entry, key, iteration, value)
            later = [r["iteration"] for r in entry["configs"][key] if r["iteration"] > iteration]
            if later:
                self.p.warn(
                    f"entry {entry['id']}: {key} has later steps at iteration(s) "
                    f"{', '.join(map(str, later))} that still override this change from there"
                )
        return changed

    @staticmethod
    def _summary(change: Change, **extra: Any) -> dict[str, Any]:
        return {
            "operation": change.operation,
            "day_id": change.day_id,
            "slot_entry_id": change.slot_entry_id,
            "exercise_id": change.exercise_id,
            **extra,
        }

    def _result(self, change: Change, day: dict, when: date, iteration: int, **extra: Any) -> dict:
        return self._summary(
            change,
            day_id=day["id"],
            iteration=iteration,
            effective_date=when.isoformat(),
            **extra,
        )

    # -- operations -----------------------------------------------------------------------------

    def apply(self, change: Change) -> tuple[dict[str, Any], bool]:
        """Apply one change. Returns ``(applied-change fields, whether anything differed)``."""
        handler = getattr(self, f"_op_{change.operation}")
        return handler(change)

    def _op_update_prescription(self, change: Change) -> tuple[dict, bool]:
        day, _slot, entry = self._entry(change.slot_entry_id)
        iteration, when = self.target(day)
        changed = self._write_values(entry, iteration, change.prescription.values())  # type: ignore[union-attr]
        return self._result(change, day, when, iteration, slot_entry_id=entry["id"]), changed

    def _op_update_progression(self, change: Change) -> tuple[dict, bool]:
        day, _slot, entry = self._entry(change.slot_entry_id)
        iteration, when = self.target(day)
        steps: list[ProgressionStep] = change.progression or []
        iterations = [s.effective_iteration for s in steps]
        if any(i < iteration for i in iterations):
            raise Rejected(
                "not_in_future",
                f"progression steps must start at iteration {iteration} or later "
                f"(the first unlogged iteration); got {sorted(set(iterations))}",
            )
        if len(set(iterations)) != len(iterations):
            raise Rejected("invalid_input", "progression steps must have distinct iterations")
        desired: dict[tuple[str, int], float] = {}
        for step in steps:
            for field_name, key in snap.PRESCRIPTION_KEYS.items():
                value = getattr(step, field_name)
                if value is not None:
                    desired[(key, step.effective_iteration)] = value
        self._check_progression_range(entry, iteration, desired)
        changed = False
        for key, rows in entry["configs"].items():
            for row in [r for r in rows if r["iteration"] > iteration]:
                if (key, row["iteration"]) not in desired:
                    self.a.delete_config(entry, key, row)
                    changed = True
        for (key, step_iteration), value in sorted(desired.items(), key=lambda kv: kv[0][1]):
            changed |= self.a.set_config(entry, key, step_iteration, value)
        top = snap.last_iteration(self.p.sequence)
        if iterations and max(iterations) > top:
            self.p.warn(f"a step at iteration {max(iterations)} is beyond the routine's {top}")
        return self._result(change, day, when, iteration, slot_entry_id=entry["id"]), changed

    def _check_progression_range(
        self, entry: dict, base: int, desired: dict[tuple[str, int], float]
    ) -> None:
        def at(key: str, iteration: int) -> float | None:
            steps = [(i, v) for (k, i), v in desired.items() if k == key and i <= iteration]
            if steps:
                return max(steps)[1]
            return _effective(entry, key, min(iteration, base))

        for iteration in sorted({i for (_k, i) in desired}):
            low, high = at("repetitions", iteration), at("max_repetitions", iteration)
            if low is not None and high is not None and low > high:
                raise Rejected(
                    "invalid_input",
                    f"min_reps {low:g} would exceed max_reps {high:g} at iteration {iteration}",
                )

    def _retire(self, entry: dict[str, Any], iteration: int) -> None:
        """Stop an entry from ``iteration`` on while earlier weeks (and their logs) keep it.

        Zero sets from ``iteration``, and no later step may bring it back.
        """
        self.a.set_config(entry, "sets", iteration, 0)
        for row in [r for r in entry["configs"]["sets"] if r["iteration"] > iteration]:
            self.a.delete_config(entry, "sets", row)
        for row in [r for r in entry["configs"]["max_sets"] if r["iteration"] >= iteration]:
            self.a.delete_config(entry, "max_sets", row)

    def _op_substitute_exercise(self, change: Change) -> tuple[dict, bool]:
        day, slot, entry = self._entry(change.slot_entry_id)
        self._check_exercise(change.exercise_id)  # type: ignore[arg-type]
        iteration, when = self.target(day)
        if change.prescription is not None:
            self._check_range(
                entry,
                iteration,
                {snap.PRESCRIPTION_KEYS[f]: v for f, v in change.prescription.values().items()},
            )
        if iteration > 1 and self.p.logged_by_entry.get(entry["id"]):
            return self._substitute_keeping_history(change, day, slot, entry, iteration, when)
        changed = self.a.patch_entry(entry, exercise=change.exercise_id)
        if change.prescription is not None:
            changed |= self._write_values(entry, iteration, change.prescription.values())
        if iteration > 1:
            self.p.warn(
                f"entry {entry['id']}: the exercise is changed on the existing slot entry, so "
                "wger also shows it for earlier weeks; nothing had been logged against it"
            )
        return self._result(change, day, when, iteration, slot_entry_id=entry["id"]), changed

    def _substitute_keeping_history(
        self,
        change: Change,
        day: dict[str, Any],
        slot: dict[str, Any],
        entry: dict[str, Any],
        iteration: int,
        when: date,
    ) -> tuple[dict, bool]:
        """Sets were logged against this entry, so it keeps its exercise for those weeks.

        The old entry stops at ``iteration`` and a new entry with the new exercise takes over from
        there, in the same slot (a superset stays a superset). Earlier weeks and their logs still
        show and point at the original exercise. The new entry starts from what was prescribed.
        """
        inherited = {
            field_name: value
            for field_name, key in snap.PRESCRIPTION_KEYS.items()
            if (value := _effective(entry, key, iteration)) is not None
        }
        if change.prescription is not None:
            inherited.update(change.prescription.values())
        new = self.a.add_entry(
            slot,
            change.exercise_id,  # type: ignore[arg-type]
            order=max(e["order"] for e in slot["entries"]) + 1,
            entry_type=entry["type"],
            repetition_unit=entry["repetition_unit"],
            weight_unit=entry["weight_unit"],
            comment=entry["comment"],
        )
        self.a.set_config(new, "sets", 1, 0)  # earlier weeks never show the new exercise
        self._write_values(new, iteration, inherited)
        self._retire(entry, iteration)
        self.p.warn(
            f"entry {entry['id']} has logged sets, so it keeps its exercise up to iteration "
            f"{iteration - 1} and a new slot entry carries the new exercise from iteration "
            f"{iteration}"
        )
        new_id = new["id"] if new["id"] > 0 else None
        return (
            self._result(
                change,
                day,
                when,
                iteration,
                slot_entry_id=new_id,
                replaces_slot_entry_id=entry["id"],
                note=f"new slot entry from iteration {iteration}; {entry['id']} kept for history",
            ),
            True,
        )

    def _op_add_exercise(self, change: Change) -> tuple[dict, bool]:
        day = self._day(change.day_id)
        self._check_exercise(change.exercise_id)  # type: ignore[arg-type]
        added: AddedExercise = change.added or AddedExercise()
        values = change.prescription.values()  # type: ignore[union-attr]
        iteration, when = self.target(day)
        self._check_range(
            {"configs": {k: [] for k in snap.CONFIG_KEYS}},
            iteration,
            {snap.PRESCRIPTION_KEYS[f]: v for f, v in values.items()},
        )
        weight_unit = None
        if "weight" in values:
            unit = added.weight_unit
            if unit is None:
                try:
                    unit = self.p.profile_unit()  # type: ignore[assignment]
                except ToolError as exc:
                    raise Rejected("invalid_input", str(exc)) from None
            weight_unit = c.weight_unit_id(unit)
        slot: dict[str, Any] | None = None
        if added.superset_with_slot_entry_id is not None:
            sday, slot, _partner = self._entry(added.superset_with_slot_entry_id)
            if sday["id"] != day["id"]:
                raise Rejected("invalid_input", "superset_with_slot_entry_id is on another day")
        if slot is None:
            position = min(added.position or len(day["slots"]) + 1, len(day["slots"]) + 1)
            for later in sorted(day["slots"], key=lambda s: -s["order"]):
                if later["order"] >= position:
                    self.a.patch_slot(later, order=later["order"] + 1)
            slot = self.a.add_slot(day, position)
        order = max((e["order"] for e in slot["entries"]), default=0) + 1
        entry = self.a.add_entry(
            slot,
            change.exercise_id,  # type: ignore[arg-type]
            order=order,
            entry_type=added.entry_type,
            repetition_unit=c.repetition_unit_id(added.reps_unit),
            weight_unit=weight_unit,
            comment=added.notes or "",
        )
        if iteration > 1:
            # Earlier weeks must not show the new exercise: zero sets until it starts.
            self.a.set_config(entry, "sets", 1, 0)
            self.p.warn(
                f"the new exercise starts at iteration {iteration}; "
                "earlier weeks show it with 0 sets"
            )
        self._write_values(entry, iteration, values)
        new_id = entry["id"] if entry["id"] > 0 else None
        return self._result(change, day, when, iteration, slot_entry_id=new_id), True

    def _op_remove_exercise(self, change: Change) -> tuple[dict, bool]:
        day, slot, entry = self._entry(change.slot_entry_id)
        iteration, when = self.target(day)
        logged = bool(self.p.logged_by_entry.get(entry["id"]))
        if iteration == 1 or not logged:
            self.a.delete_entry(slot, entry)
            if not slot["entries"]:
                self.a.delete_slot(day, slot)
            note = "removed"
            if iteration > 1:
                self.p.warn(
                    f"entry {entry['id']} was removed from earlier weeks of the plan too; "
                    "nothing had been logged against it"
                )
        else:
            self._retire(entry, iteration)
            note = f"kept with 0 sets from iteration {iteration}: its past logs stay linked"
        return self._result(change, day, when, iteration, note=note), True

    def _op_reorder_exercise(self, change: Change) -> tuple[dict, bool]:
        day, slot, entry = self._entry(change.slot_entry_id)
        iteration, when = self.target(day)
        slots = sorted(day["slots"], key=lambda s: (s["order"], s["id"]))
        slots.remove(slot)
        slots.insert(min(change.position - 1, len(slots)), slot)  # type: ignore[operator]
        changed = False
        for number, item in enumerate(slots, start=1):
            changed |= self.a.patch_slot(item, order=number)
        day["slots"].sort(key=lambda s: (s["order"], s["id"]))
        self.p.warn("reordering applies to the whole routine: wger has no per-week exercise order")
        return self._result(change, day, when, iteration, slot_entry_id=entry["id"]), changed

    def _op_update_schedule(self, change: Change) -> tuple[dict, bool]:
        schedule = change.schedule
        day: dict[str, Any] | None = None
        iteration, when = None, None
        swap = None
        end = None
        if change.day_id is not None:
            day = self._day(change.day_id)
            iteration, when = self.target(day)
            if schedule.weekday is not None:
                swap = self._weekday_partner(day, schedule.weekday)
        if schedule.routine_end is not None:
            start = date.fromisoformat(self.state["routine"]["start"])
            end = schedule.routine_end
            if end < self.p.effective_from:
                raise Rejected("not_in_future", "routine_end is before effective_from")
            if (end - start).days > snap.MAX_ROUTINE_DAYS:
                raise Rejected(
                    "invalid_input", f"a wger routine can span at most {snap.MAX_ROUTINE_DAYS} days"
                )
        changed = False
        if day is not None:
            fields = {
                k: v
                for k, v in (
                    ("name", schedule.day_name),
                    ("description", schedule.day_description),
                    ("is_rest", schedule.is_rest),
                )
                if v is not None
            }
            if schedule.is_rest and any(s["entries"] for s in day["slots"]):
                self.p.warn(f"day '{day['name']}' is now a rest day but still lists exercises")
            changed |= self.a.patch_day(day, **fields)
            if swap is not None:
                if not swap["is_rest"]:
                    self.p.warn(f"'{swap['name']}' moves to the weekday '{day['name']}' had")
                mine, theirs = day["order"], swap["order"]
                self.a.patch_day(swap, order=mine)
                self.a.patch_day(day, order=theirs)
                self.state["days"].sort(key=lambda d: (d["order"], d["id"]))
                changed = True
        if end is not None:
            changed |= self.a.patch_routine(end=end.isoformat())
        out = self._summary(change, day_id=change.day_id)
        if iteration is not None and when is not None:
            out.update(iteration=iteration, effective_date=when.isoformat())
        return out, changed

    def _weekday_partner(self, day: dict[str, Any], weekday: int) -> dict[str, Any] | None:
        start = self.p.start_weekday
        if start is None:
            raise Rejected(
                "invalid_input",
                "this routine has no recorded weekday schedule; use day order instead of weekday",
            )
        if snap.weekday_of(day["order"], start) == weekday:
            return None
        other = next(
            (
                d
                for d in self.state["days"]
                if d["id"] != day["id"] and snap.weekday_of(d["order"], start) == weekday
            ),
            None,
        )
        if other is None:
            raise Rejected("not_found", f"no day is scheduled on weekday {weekday}")
        return other

    # -- restoring an earlier version -----------------------------------------------------------

    def restore(self, target: dict[str, Any]) -> list[dict[str, Any]]:
        """Bring the future prescriptions back to those of ``target`` (an older snapshot)."""
        applied: list[dict[str, Any]] = []
        target_entry_ids = {e["id"] for _d, _s, e in snap.all_entries(target)}
        for tday in target["days"]:
            day = snap.find_day(self.state, tday["id"])
            if day is None:
                self.p.warn(f"day {tday['id']} no longer exists and was not restored")
                continue
            try:
                iteration, when = self.target(day)
            except Rejected as exc:
                self.p.warn(f"day '{day['name']}': {exc.message}")
                continue
            self.a.patch_day(
                day,
                name=tday["name"],
                description=tday["description"],
                is_rest=tday["is_rest"],
                order=tday["order"],
            )
            for tslot in tday["slots"]:
                for tentry in tslot["entries"]:
                    changed = self._restore_entry(day, tslot, tentry, iteration)
                    if changed:
                        applied.append(
                            {
                                "operation": "restore",
                                "day_id": day["id"],
                                "slot_entry_id": tentry["id"],
                                "exercise_id": tentry["exercise_id"],
                                "iteration": iteration,
                                "effective_date": when.isoformat(),
                            }
                        )
            for slot in day["slots"]:
                for entry in [e for e in slot["entries"] if e["id"] not in target_entry_ids]:
                    pseudo = Change(operation="remove_exercise", slot_entry_id=entry["id"])
                    summary, _ = self._op_remove_exercise(pseudo)
                    applied.append({**summary, "operation": "restore"})
            day["slots"].sort(key=lambda s: (s["order"], s["id"]))
        return applied

    def _restore_entry(
        self, day: dict[str, Any], tslot: dict[str, Any], tentry: dict[str, Any], iteration: int
    ) -> bool:
        found = snap.find_entry(self.state, tentry["id"])
        changed = False
        if found is None:
            slot = next((s for s in day["slots"] if s["id"] == tslot["id"]), None)
            if slot is None:
                slot = self.a.add_slot(day, tslot["order"], tslot["comment"])
            entry = self.a.add_entry(
                slot,
                tentry["exercise_id"],
                order=tentry["order"],
                entry_type=tentry["type"],
                repetition_unit=tentry["repetition_unit"],
                weight_unit=tentry["weight_unit"],
                comment=tentry["comment"],
            )
            for key, rows in tentry["configs"].items():
                for row in rows:
                    self.a.set_config(
                        entry,
                        key,
                        row["iteration"],
                        row["value"],
                        operation=row["operation"],
                        step=row["step"],
                        repeat=row["repeat"],
                    )
            self.p.warn(
                f"exercise {tentry['exercise_id']} was recreated with a new slot entry id "
                f"(was {tentry['id']}); wger cannot restore ids"
            )
            return True
        cday, slot, entry = found
        if cday["id"] != day["id"]:
            self.p.warn(f"entry {entry['id']} moved to another day and was not restored")
            return False
        changed |= self.a.patch_entry(
            entry,
            exercise=tentry["exercise_id"],
            type=tentry["type"],
            comment=tentry["comment"],
            order=tentry["order"],
        )
        changed |= self.a.patch_slot(slot, order=tslot["order"], comment=tslot["comment"])
        for key in snap.CONFIG_KEYS:
            wanted = snap.future_configs(tentry["configs"][key], iteration)
            wanted_iterations = {r["iteration"] for r in wanted}
            for row in snap.future_configs(entry["configs"][key], iteration):
                if row["iteration"] not in wanted_iterations:
                    self.a.delete_config(entry, key, row)
                    changed = True
            for row in wanted:
                changed |= self.a.set_config(
                    entry,
                    key,
                    row["iteration"],
                    row["value"],
                    operation=row["operation"],
                    step=row["step"],
                    repeat=row["repeat"],
                )
        return changed


def validate_effective_from(effective: date, today: date | None = None) -> None:
    if effective < (today or date.today()):
        raise ToolError(
            "invalid_input",
            "effective_from is in the past: changes only apply to future workouts "
            f"(today or later, not {effective})",
        )
