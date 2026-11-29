"""``fitness_create_workout_plan_batch``: a whole routine in one call.

The request is validated completely before anything is written (field limits, schedule, units,
progression arithmetic, exercise ids against the wger catalog, strategy reference). The build is
then a series of wger writes without a transaction, so it is compensated: any failure deletes the
new routine (wger cascades the delete to days, slots, entries and configs). If even that delete
fails, the routine id stays on the idempotency record and the next retry with the same key removes
the orphan before rebuilding. A completed build stores its result with revision 1 in Capella, so a
retry returns it instead of creating a second routine.

The routine is private (``is_public`` and ``is_template`` are false). Days run as an explicit
cycle: with weekdays, a 7-day cycle rotated to start on the start date's weekday and padded with
rest days; without, the days in the order given.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.wger import common as c
from gateway.providers.wger import metrics
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.coaching import plan_store, store, strategy
from gateway.providers.wger.coaching import snapshot as snap
from gateway.providers.wger.coaching.applier import missing_exercises
from gateway.providers.wger.coaching.plan_models import (
    CARDIO_UNITS,
    NO_REPS_UNITS,
    CreatePlanInput,
    CreatePlanResult,
    DayOut,
    DaySpec,
    ExerciseSpec,
    SlotEntryOut,
)
from gateway.storage.capella import errors as storage
from gateway.storage.capella.tool_errors import storage_errors

TOOL = "create_workout_plan_batch"
DEFAULT_WEEKS = 12
MAX_WRITES = 600
MAX_ERRORS = 25


@dataclass
class DraftSlot:
    entries: list[tuple[ExerciseSpec, int | None, str]]  # spec, weight_unit id, comment


@dataclass
class DraftDay:
    name: str
    description: str
    is_rest: bool
    weekday: int | None
    generated: bool
    slots: list[DraftSlot] = field(default_factory=list)


@dataclass
class Draft:
    start: date
    end: date
    days: list[DraftDay]
    start_weekday: int | None
    total_workouts: int
    writes: int
    warnings: list[str]
    strategy_id: str | None
    strategy_version: int | None


def entry_configs(spec: ExerciseSpec) -> list[tuple[str, int, float]]:
    """``(config key, iteration, value)`` for one exercise: the base prescription then steps."""
    out: list[tuple[str, int, float]] = [("sets", 1, spec.sets)]
    if spec.min_reps is not None:
        out.append(("repetitions", 1, spec.min_reps))
    if spec.max_reps is not None and spec.max_reps != spec.min_reps:
        out.append(("max_repetitions", 1, spec.max_reps))
    for field_name, key in (("weight", "weight"), ("rir", "rir"), ("rest_seconds", "rest")):
        value = getattr(spec, field_name)
        if value is not None:
            out.append((key, 1, value))
    for step in spec.progression:
        for field_name, key in snap.PRESCRIPTION_KEYS.items():
            value = getattr(step, field_name)
            if value is not None:
                out.append((key, step.effective_iteration, value))
    return out


def _comment(spec: ExerciseSpec, errors: list[str], where: str) -> str:
    comment = spec.notes or ""
    if spec.unilateral and "per side" not in comment.lower():
        comment = f"{comment} (per side)".strip()
    if len(comment) > 100:
        errors.append(f"{where}: notes plus the 'per side' marker exceed 100 characters")
    return comment


def _check_progression(spec: ExerciseSpec, where: str, errors: list[str]) -> None:
    iterations = [s.effective_iteration for s in spec.progression]
    if any(i < 2 for i in iterations):
        errors.append(f"{where}: progression starts at iteration 2 (iteration 1 is the base)")
    if iterations != sorted(set(iterations)):
        errors.append(f"{where}: progression iterations must be increasing and distinct")
    low, high = spec.min_reps, spec.max_reps if spec.max_reps is not None else spec.min_reps
    for step in sorted(spec.progression, key=lambda s: s.effective_iteration):
        low = step.min_reps if step.min_reps is not None else low
        high = step.max_reps if step.max_reps is not None else high
        if low is not None and high is not None and low > high:
            errors.append(
                f"{where}: at iteration {step.effective_iteration} min_reps {low:g} would "
                f"exceed max_reps {high:g}"
            )


def _slots(
    day: DaySpec, profile_unit: str | None, errors: list[str], where: str
) -> list[DraftSlot]:
    orders = [e.order for e in day.exercises]
    if len(orders) != len(set(orders)):
        errors.append(f"{where}: two exercises share the same order")
    groups: dict[str, list[ExerciseSpec]] = {}
    ordered = sorted(day.exercises, key=lambda e: e.order)
    for spec in ordered:
        if spec.superset_group:
            groups.setdefault(spec.superset_group, []).append(spec)
    slots: list[DraftSlot] = []
    placed: set[str] = set()
    for spec in ordered:
        label = f"{where}, exercise {spec.exercise_id} (order {spec.order})"
        members = [spec]
        if spec.superset_group:
            if spec.superset_group in placed:
                continue
            placed.add(spec.superset_group)
            members = groups[spec.superset_group]
        entries = []
        for member in members:
            if member.reps_unit not in NO_REPS_UNITS and member.min_reps is None:
                errors.append(f"{label}: min_reps is required for reps_unit '{member.reps_unit}'")
            _check_progression(member, label, errors)
            weight_unit = member.weight_unit or (
                profile_unit if member.weight is not None else None
            )
            entries.append((member, c.weight_unit_id(weight_unit), _comment(member, errors, label)))
        slots.append(DraftSlot(entries))
    return slots


def build_draft(args: CreatePlanInput, w: WgerClient, ctx: CallContext) -> Draft:
    errors: list[str] = []
    warnings: list[str] = []
    start = args.start_date or date.today()
    end = args.end_date or start + timedelta(weeks=DEFAULT_WEEKS)
    if end <= start:
        errors.append("end_date must be after start_date")
    elif (end - start).days > snap.MAX_ROUTINE_DAYS:
        errors.append(f"a wger routine can span at most {snap.MAX_ROUTINE_DAYS} days")

    weekdays = [d.weekday for d in args.days]
    use_weekdays = any(wd is not None for wd in weekdays)
    if use_weekdays and any(wd is None for wd in weekdays):
        errors.append("give every day a weekday, or none of them")
    if use_weekdays and len(set(weekdays)) != len(weekdays):
        errors.append("two days share a weekday")
    if use_weekdays and len(args.days) > 7:
        errors.append("a weekly schedule has at most 7 days")

    wants_weight = any(
        e.weight is not None and e.weight_unit is None for d in args.days for e in d.exercises
    )
    profile_unit = None
    if wants_weight:
        try:
            profile_unit = c.profile_weight_unit(w)
        except ToolError as exc:
            errors.append(str(exc))

    drafted: list[DraftDay] = []
    for index, day in enumerate(args.days, start=1):
        where = f"day {index} ('{day.name}')"
        if day.is_rest and day.exercises:
            errors.append(f"{where}: a rest day cannot have exercises")
        if not day.is_rest and not day.exercises:
            errors.append(f"{where}: has no exercises; mark it is_rest or add exercises")
        slots = _slots(day, profile_unit, errors, where)
        drafted.append(
            DraftDay(day.name, day.description or "", day.is_rest, day.weekday, False, slots)
        )
    if all(d.is_rest for d in drafted):
        errors.append("the plan needs at least one training day")

    start_weekday = None
    if use_weekdays and not errors:
        start_weekday = start.isoweekday()
        by_weekday = {d.weekday: d for d in drafted}
        cycle = []
        for offset in range(7):
            weekday = (start_weekday - 1 + offset) % 7 + 1
            cycle.append(by_weekday.get(weekday) or DraftDay("Rest", "", True, weekday, True, []))
        drafted = cycle

    exercise_ids = {e.exercise_id for d in args.days for e in d.exercises}
    if exercise_ids and not errors:
        missing = missing_exercises(w, exercise_ids)
        if missing:
            errors.append(
                f"exercise ids not in the wger catalog: {sorted(missing)} "
                "(find ids with fitness_search_exercises)"
            )

    strategy_id, strategy_version = args.strategy_id, args.strategy_version
    if (strategy_id is None) != (strategy_version is None):
        errors.append("strategy_id and strategy_version go together")
    elif strategy_id is not None and not errors:
        with storage_errors():
            head, _cas = strategy.load_head(ctx)
            known = head is not None and str(strategy.head_id(ctx)) == strategy_id
            if not known or strategy.load_version(ctx, strategy_version) is None:  # type: ignore[arg-type]
                errors.append(
                    f"strategy {strategy_id} version {strategy_version} was not found: save it "
                    "with fitness_save_coaching_strategy first"
                )

    writes = 1 + len(drafted)
    for day in drafted:
        for slot in day.slots:
            writes += 1 + len(slot.entries)
            writes += sum(len(entry_configs(spec)) for spec, _u, _c in slot.entries)
    if writes > MAX_WRITES:
        errors.append(
            f"the plan needs {writes} wger writes (limit {MAX_WRITES}): split it into several plans"
        )

    if errors:
        shown = errors[:MAX_ERRORS]
        more = f" (+{len(errors) - MAX_ERRORS} more)" if len(errors) > MAX_ERRORS else ""
        c.invalid("the plan is not valid, nothing was created:\n- " + "\n- ".join(shown) + more)

    cycle_flags = [not d.is_rest for d in drafted]
    if not use_weekdays:
        warnings.append("no weekdays given: the days repeat in the order listed, one per day")
    top = snap.iterations_in(start, end, len(drafted))
    for day in args.days:
        for e in day.exercises:
            if e.progression and max(s.effective_iteration for s in e.progression) > top:
                warnings.append(
                    f"exercise {e.exercise_id}: a progression step is beyond the routine's "
                    f"{top} iteration(s)"
                )
            if e.weight is not None and e.reps_unit in CARDIO_UNITS and e.reps_unit != "seconds":
                warnings.append(f"exercise {e.exercise_id}: a weight on a '{e.reps_unit}' set")
    for other in w.paginate("routine", 200, is_template=False):
        if other.get("name") == args.name and other.get("start") and other.get("end"):
            if (
                str(other["start"])[:10] <= end.isoformat()
                and str(other["end"])[:10] >= start.isoformat()
            ):
                warnings.append(
                    f"routine {other.get('id')} has the same name and overlaps these dates"
                )
    return Draft(
        start=start,
        end=end,
        days=drafted,
        start_weekday=start_weekday,
        total_workouts=snap.count_workouts(start, end, cycle_flags),
        writes=writes,
        warnings=list(dict.fromkeys(warnings)),
        strategy_id=strategy_id,
        strategy_version=strategy_version,
    )


# --- what gets written: one definition shared by the preview and the build ------------------------


def routine_body(args: CreatePlanInput, draft: Draft) -> dict[str, Any]:
    return c.body(
        name=args.name,
        description=args.description,
        start=draft.start.isoformat(),
        end=draft.end.isoformat(),
        fit_in_week=False,
        is_template=False,
        is_public=False,
    )


def day_body(routine_id: int | None, day: DraftDay, order: int) -> dict[str, Any]:
    return c.body(
        routine=routine_id,
        name=day.name,
        description=day.description or None,
        is_rest=day.is_rest,
        order=order,
    )


def entry_body(
    slot_id: int | None, spec: ExerciseSpec, weight_unit: int | None, comment: str, order: int
) -> dict[str, Any]:
    return c.body(
        slot=slot_id,
        exercise=spec.exercise_id,
        type=spec.entry_type,
        repetition_unit=c.repetition_unit_id(spec.reps_unit),
        weight_unit=weight_unit,
        comment=comment or None,
        order=order,
    )


def config_writes(entry_id: int | None, spec: ExerciseSpec) -> list[tuple[str, dict[str, Any]]]:
    """``(wger endpoint, body)`` of every config POSTed for one exercise, in write order."""
    return [
        (
            snap.endpoint(key),
            {
                "slot_entry": entry_id,
                "iteration": iteration,
                "value": snap.wire_value(key, value),
                "operation": "r",
                "step": "na",
                "repeat": True,
            },
        )
        for key, iteration, value in entry_configs(spec)
    ]


# --- writing -------------------------------------------------------------------------------------


def _build(w: WgerClient, args: CreatePlanInput, draft: Draft, on_routine) -> dict[str, Any]:
    routine = w.post("routine", routine_body(args, draft))
    routine_id = routine["id"]
    on_routine(routine_id)
    days_out: list[DayOut] = []
    entries_out: list[SlotEntryOut] = []
    configs = slots_made = entries_made = 0
    for order, day in enumerate(draft.days, start=1):
        made = w.post("day", day_body(routine_id, day, order))
        weekday = (
            snap.weekday_of(order, draft.start_weekday) if draft.start_weekday else day.weekday
        )
        days_out.append(
            DayOut(
                day_id=made["id"],
                name=day.name,
                order=order,
                is_rest=day.is_rest,
                weekday=weekday,
                generated=day.generated,
            )
        )
        for slot_order, slot in enumerate(day.slots, start=1):
            made_slot = w.post("slot", {"day": made["id"], "order": slot_order})
            slots_made += 1
            for entry_order, (spec, weight_unit, comment) in enumerate(slot.entries, start=1):
                made_entry = w.post(
                    "slot-entry",
                    entry_body(made_slot["id"], spec, weight_unit, comment, entry_order),
                )
                entries_made += 1
                entries_out.append(
                    SlotEntryOut(
                        day_id=made["id"],
                        day_name=day.name,
                        exercise_id=spec.exercise_id,
                        order=spec.order,
                        slot_id=made_slot["id"],
                        slot_entry_id=made_entry["id"],
                    )
                )
                for endpoint, body in config_writes(made_entry["id"], spec):
                    w.post(endpoint, body)
                    configs += 1
    return {
        "routine_id": routine_id,
        "days": days_out,
        "entries": entries_out,
        "counts": {
            "days": len(draft.days),
            "slots": slots_made,
            "entries": entries_made,
            "configs": configs,
        },
    }


def _verify(structure: dict[str, Any], counts: dict[str, int]) -> None:
    days = structure["days"]
    seen = {
        "days": len(days),
        "slots": sum(len(d["slots"]) for d in days),
        "entries": sum(len(s["entries"]) for d in days for s in d["slots"]),
        "configs": sum(
            len(rows) for _d, _s, e in snap.all_entries(structure) for rows in e["configs"].values()
        ),
    }
    if seen != counts:
        raise ToolError(
            "provider_error",
            f"wger stored {seen} but {counts} was sent; the plan was not kept",
        )


def _discard(w: WgerClient, routine_id: int | None) -> bool:
    """Delete a (partial) routine. ``True`` if it is gone."""
    if routine_id is None:
        return True
    try:
        w.delete(f"routine/{routine_id}")
    except ToolError as exc:
        return exc.error_code == "not_found"
    return True


ORPHAN_WINDOW = timedelta(minutes=2)  # wger and gateway clocks may differ a little


def _clear_orphans(
    w: WgerClient, args: CreatePlanInput, draft: Draft, since: datetime
) -> tuple[bool, list[int]]:
    """Remove a routine an earlier attempt may have created without learning its id.

    A request whose reply never arrived (a timeout) may still have been applied. Such a routine
    is empty (nothing else was written yet), has exactly this request's name and dates, and was
    created after the attempt began. Returns ``(clean, removed_ids)``; ``clean`` is false when
    wger could not be asked or a match could not be deleted.
    """
    removed: list[int] = []
    try:
        rows = w.paginate("routine", 50, is_template=False, ordering="-created")
        for row in rows:
            created = row.get("created")
            if (
                row.get("name") != args.name
                or str(row.get("start"))[:10] != draft.start.isoformat()
                or str(row.get("end"))[:10] != draft.end.isoformat()
                or not created
                or store.parse_iso(str(created)) < since - ORPHAN_WINDOW
                or w.paginate("day", 1, routine=row["id"])
            ):
                continue
            if not _discard(w, row["id"]):
                return False, removed
            removed.append(row["id"])
    except ToolError:
        return False, removed
    return True, removed


def _result(
    draft: Draft,
    status: str,
    routine_id: int | None,
    days: list[DayOut],
    entries: list[SlotEntryOut],
) -> CreatePlanResult:
    return CreatePlanResult(
        routine_id=routine_id,
        plan_version=1 if routine_id else 0,
        day_ids=[d.day_id for d in days],
        days=days,
        slot_entry_ids=entries,
        total_workouts=draft.total_workouts,
        planned_writes=draft.writes,
        validation_warnings=draft.warnings,
        status=status,  # type: ignore[arg-type]
    )


def _exercise_view(
    spec: ExerciseSpec, weight_unit: int | None, comment: str, entry_order: int, name: str | None
) -> dict[str, Any]:
    """One exercise as it will be stored: the normalised prescription and its wger configs."""
    body = entry_body(None, spec, weight_unit, comment, entry_order)
    return {
        "exercise_id": spec.exercise_id,
        "exercise_name": name,
        "order": spec.order,
        "slot_entry_order": entry_order,
        "entry_type": spec.entry_type,
        "sets": spec.sets,
        "min_reps": spec.min_reps,
        "max_reps": spec.max_reps,
        "reps_unit": spec.reps_unit,
        "weight": spec.weight,
        "weight_unit": c.weight_unit_name(weight_unit),
        "rir": spec.rir,
        "rest_seconds": spec.rest_seconds,
        "unilateral": spec.unilateral,
        "superset_group": spec.superset_group,
        "notes": body.get("comment"),
        "progression": [step.model_dump(mode="json") for step in spec.progression],
        "persisted_configs": [
            {"endpoint": endpoint, **{k: v for k, v in config.items() if k != "slot_entry"}}
            for endpoint, config in config_writes(None, spec)
        ],
    }


def _preview(
    draft: Draft, args: CreatePlanInput, names: dict[int, str | None] | None = None
) -> CreatePlanResult:
    """The dry-run answer: everything the real call would persist, and nothing written."""
    names = names or {}
    days, entries, plan, generated = [], [], [], []
    slots_total = entries_total = configs_total = 0
    for order, day in enumerate(draft.days, start=1):
        weekday = (
            snap.weekday_of(order, draft.start_weekday) if draft.start_weekday else day.weekday
        )
        days.append(
            DayOut(
                day_id=None,
                name=day.name,
                order=order,
                is_rest=day.is_rest,
                weekday=weekday,
                generated=day.generated,
            )
        )
        if day.generated:
            generated.append({"order": order, "weekday": weekday, "name": day.name})
        slot_views = []
        for slot_order, slot in enumerate(day.slots, start=1):
            slots_total += 1
            views = []
            for entry_order, (spec, unit, comment) in enumerate(slot.entries, start=1):
                entries_total += 1
                view = _exercise_view(spec, unit, comment, entry_order, names.get(spec.exercise_id))
                configs_total += len(view["persisted_configs"])
                views.append(view)
                entries.append(
                    SlotEntryOut(
                        day_id=None,
                        day_name=day.name,
                        exercise_id=spec.exercise_id,
                        order=spec.order,
                        slot_id=None,
                        slot_entry_id=None,
                    )
                )
            slot_views.append(
                {"slot_order": slot_order, "superset": len(views) > 1, "exercises": views}
            )
        body = day_body(None, day, order)
        plan.append(
            {
                "order": order,
                "name": day.name,
                "description": body.get("description"),
                "weekday": weekday,
                "is_rest": day.is_rest,
                "generated_rest_day": day.generated,
                "slots": slot_views,
            }
        )
    result = _result(draft, "preview", None, days, entries)
    result.routine = routine_body(args, draft)
    result.schedule = {
        "mode": "weekly" if draft.start_weekday else "sequential",
        "cycle_length_days": len(draft.days),
        "start_weekday": draft.start_weekday,
        "iterations": snap.iterations_in(draft.start, draft.end, len(draft.days)),
        "total_workouts": draft.total_workouts,
    }
    result.plan = plan
    result.generated_rest_days = generated
    result.write_counts = {
        "routine": 1,
        "days": len(draft.days),
        "slots": slots_total,
        "entries": entries_total,
        "configs": configs_total,
    }
    return result


def create_workout_plan_batch(args: CreatePlanInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    draft = build_draft(args, w, ctx)
    if args.dry_run:
        ids = {
            spec.exercise_id
            for day in draft.days
            for slot in day.slots
            for spec, *_ in slot.entries
        }
        return _preview(draft, args, metrics.names(w, ids)).model_dump(mode="json")

    request = args.model_dump(mode="json", exclude={"idempotency_key", "dry_run"})
    fingerprint = store.fingerprint(request)
    with storage_errors(not_found="Plan not found."):
        held = store.claim(ctx, TOOL, args.idempotency_key, fingerprint)
        if held.result is not None:
            return {**held.result, "status": "already_applied"}
        routine_id: int | None = None
        leftover = held.leftovers.get("routine_id")
        if leftover is not None:
            finished = plan_store.load_revision(ctx, leftover, 1)
            if finished is not None and finished.get("request_fingerprint") == fingerprint:
                store.finish(ctx, held, finished["result"])
                return {**finished["result"], "status": "already_applied"}
            if not _discard(w, leftover):
                store.abandon(ctx, held)
                raise ToolError(
                    "provider_error",
                    f"an earlier attempt left routine {leftover} in wger and it could not be "
                    "removed; delete it in wger, then retry with the same idempotency_key",
                )
            _drop_documents(ctx, leftover)
        attempt = held.leftovers.get("attempt_started_at")
        if leftover is None and attempt is not None:
            clean, _gone = _clear_orphans(w, args, draft, store.parse_iso(attempt))
            if not clean:
                store.abandon(ctx, held)
                raise ToolError(
                    "provider_error",
                    "an earlier attempt may have left an empty routine in wger and it could not "
                    "be checked or removed; retry with the same idempotency_key",
                )
        started = store.now()
        try:
            store.record_resources(ctx, held, attempt_started_at=store.iso(started))

            def remember(new_id: int) -> None:
                nonlocal routine_id
                routine_id = new_id
                store.record_resources(ctx, held, routine_id=new_id)

            built = _build(w, args, draft, remember)
            structure = snap.fetch_structure(w, built["routine_id"])
            _verify(structure, built["counts"])
            result = _result(draft, "created", built["routine_id"], built["days"], built["entries"])
            meta = {
                "start_weekday": draft.start_weekday,
                "cycle_flags": [not d.is_rest for d in draft.days],
            }
            revision = plan_store.revision_doc(
                ctx,
                built["routine_id"],
                1,
                operation="create",
                fingerprint=fingerprint,
                snapshot_after=structure,
                meta=meta,
                effective_from=draft.start.isoformat(),
                reason="plan created",
                evidence=[],
                strategy_id=draft.strategy_id,
                strategy_version=draft.strategy_version,
                request=request,
                result=result.model_dump(mode="json"),
                warnings=draft.warnings,
            )
            store.repo(store.PLAN_REVISION).insert(
                ctx.user_id, plan_store.revision_id(ctx, built["routine_id"], 1), revision
            )
            try:
                store.repo(store.PLAN).insert(
                    ctx.user_id,
                    plan_store.plan_id(ctx, built["routine_id"]),
                    plan_store.head_from_revision(ctx, revision),
                )
            except storage.DocumentAlreadyExists:
                pass
            payload = result.model_dump(mode="json")
            try:
                store.finish(ctx, held, payload)
            except (storage.StorageError, ToolError):
                pass  # committed: a retry finds revision 1 and returns this result
            return payload
        except storage.AmbiguousWrite:
            store.abandon(ctx, held)
            raise
        except BaseException as exc:
            clean = _discard(w, routine_id)
            if routine_id is None and clean:
                # the routine POST may have been applied without us seeing the answer
                clean, _gone = _clear_orphans(w, args, draft, started)
            if clean:
                if routine_id is not None:
                    _drop_documents(ctx, routine_id)
                store.release(ctx, held)
            else:
                store.abandon(ctx, held)
            if isinstance(exc, ToolError) and routine_id is not None:
                suffix = (
                    f" The partly created routine {routine_id} was removed."
                    if clean
                    else f" The partly created routine {routine_id} could not be removed; retry "
                    "with the same idempotency_key to clean it up."
                )
                raise ToolError(exc.error_code, f"{exc}{suffix}") from exc
            raise


def _drop_documents(ctx: CallContext, routine_id: int) -> None:
    """Remove the Capella documents of a routine that no longer exists (best effort)."""
    for doc_type, ident in (
        (store.PLAN_REVISION, plan_store.revision_id(ctx, routine_id, 1)),
        (store.PLAN, plan_store.plan_id(ctx, routine_id)),
    ):
        try:
            store.repo(doc_type).remove(ctx.user_id, ident)
        except (storage.StorageError, ToolError):
            pass


def _question(args: CreatePlanInput) -> str:
    exercises = sum(len(d.exercises) for d in args.days)
    return (
        f"Create the private wger routine '{args.name}' with {len(args.days)} day(s) and "
        f"{exercises} exercise(s), including all sets, reps, weights and progression?"
    )


DESCRIPTION = (
    "Create a complete private workout routine in one call: days (with weekdays or in order, "
    "rest days, notes), exercises with sets, rep range, weight, RiR, rest, entry type, "
    "supersets (shared superset_group), per-side (unilateral) work, timed/cardio/distance sets "
    "(reps_unit seconds, minutes, meters, ...), bodyweight (no weight) and a per-iteration "
    "progression. The whole request is validated first, including every exercise id against "
    "the wger catalog; any problem is reported together and nothing is written. wger has no "
    "transactions, so a failure while building removes the new routine again. dry_run=true "
    "previews the normalized plan, warnings and total_workouts without writing. Every real "
    "request needs an idempotency_key: a retry returns the first result (status "
    "already_applied) and never creates a second routine. Links the plan to a saved "
    "strategy_id and strategy_version when given. Returns routine_id, plan_version, day_ids, "
    "slot_entry_ids (day, exercise, slot and slot entry ids), total_workouts, "
    "validation_warnings and status."
)


def register(registry) -> None:
    c.add_tool(
        registry,
        TOOL,
        DESCRIPTION,
        CreatePlanInput,
        create_workout_plan_batch,
        write=True,
        preview=_question,
    )
