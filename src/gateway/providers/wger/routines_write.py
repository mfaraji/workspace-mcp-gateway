"""wger routines: building and editing training plans (routines, days, slots, configs)."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient

EntryType = Literal["normal", "warmup", "dropset", "myo", "partial", "forced", "tut", "iso", "jump"]
Operation = Literal["+", "-", "r"]
Step = Literal["na", "abs", "percent"]
_DEFAULT_ROUTINE_WEEKS = 12

_OPERATION_HELP = "'r' replaces the value, '+' / '-' add or subtract it on each iteration."
_STEP_HELP = "How '+'/'-' are applied: 'abs' (absolute), 'percent', or 'na' for plain values."


class CreateRoutineInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=25, description="Routine name.")
    description: str | None = Field(None, max_length=1000, description="Notes about the routine.")
    start: date | None = Field(None, description="First day; defaults to today.")
    end: date | None = Field(None, description="Last day; defaults to 12 weeks after start.")
    fit_in_week: bool | None = Field(
        None, description="Align the days to a calendar week (rest days fill the gaps)."
    )
    is_template: bool | None = Field(None, description="Make it a reusable template.")


class RoutineIdInput(BaseModel):
    routine_id: int = Field(..., ge=1, description="Routine id from fitness_list_routines.")


class UpdateRoutineInput(RoutineIdInput):
    name: str | None = Field(None, min_length=1, max_length=25)
    description: str | None = Field(None, max_length=1000)
    start: date | None = None
    end: date | None = None
    fit_in_week: bool | None = None
    is_template: bool | None = None
    is_public: bool | None = Field(None, description="Share it publicly as a template.")


class AddDayInput(RoutineIdInput):
    name: str = Field(..., min_length=1, max_length=20, description="Day name, e.g. 'Push'.")
    description: str | None = Field(None, max_length=1000, description="Notes for the day.")
    is_rest: bool = Field(False, description="True for a rest day.")
    need_logs_to_advance: bool | None = Field(
        None, description="Only move on to the next day once this one has been logged."
    )


class DayIdInput(BaseModel):
    day_id: int = Field(..., ge=1, description="Routine day id from fitness_list_routine_days.")


class UpdateDayInput(DayIdInput):
    name: str | None = Field(None, min_length=1, max_length=20)
    description: str | None = Field(None, max_length=1000)
    is_rest: bool | None = None
    need_logs_to_advance: bool | None = None
    order: int | None = Field(None, ge=0, description="Position within the routine.")


class AddSlotInput(DayIdInput):
    comment: str | None = Field(None, max_length=200, description="Note for this exercise group.")


class SlotIdInput(BaseModel):
    slot_id: int = Field(..., ge=1, description="Slot id from fitness_list_slots.")


class UpdateSlotInput(SlotIdInput):
    comment: str | None = Field(None, max_length=200)
    order: int | None = Field(None, ge=0, description="Position within the day.")


class AttachExerciseInput(SlotIdInput):
    exercise_id: int = Field(..., ge=1, description="Exercise id from fitness_search_exercises.")
    entry_type: EntryType | None = Field(None, description="Kind of set; default 'normal'.")
    reps_unit: c.RepetitionUnit | None = Field(None, description="What reps count; default reps.")
    weight_unit: c.WeightUnit | None = Field(None, description="'kg' or 'lb'.")
    comment: str | None = Field(None, max_length=100)


class SlotEntryIdInput(BaseModel):
    slot_entry_id: int = Field(
        ..., ge=1, description="Slot entry id from fitness_list_slot_entries."
    )


class UpdateSlotEntryInput(SlotEntryIdInput):
    exercise_id: int | None = Field(None, ge=1, description="Swap in a different exercise.")
    entry_type: EntryType | None = None
    reps_unit: c.RepetitionUnit | None = None
    weight_unit: c.WeightUnit | None = None
    comment: str | None = Field(None, max_length=100)
    order: int | None = Field(None, ge=0)


class SetConfigInput(SlotEntryIdInput):
    kind: c.ConfigKind = Field(..., description="Which value this sets.")
    value: float = Field(..., ge=0, le=100000, description="Sets and rest are whole numbers.")
    maximum: bool = Field(False, description="True to set the upper end of a range.")
    iteration: int = Field(1, ge=0, le=1000, description="Routine iteration (week/cycle).")
    operation: Operation = Field("r", description=_OPERATION_HELP)
    step: Step = Field("na", description=_STEP_HELP)
    repeat: bool = Field(True, description="Keep applying it on later iterations.")


class ConfigRef(BaseModel):
    config_id: int = Field(..., ge=1, description="Config id from fitness_list_slot_entry_configs.")
    kind: c.ConfigKind = Field(..., description="Which kind of config it is.")
    maximum: bool = Field(False, description="True if it is the upper end of a range.")


class UpdateConfigInput(ConfigRef):
    value: Annotated[float, Field(ge=0, le=100000)] | None = None
    iteration: Annotated[int, Field(ge=0, le=1000)] | None = None
    operation: Operation | None = None
    step: Step | None = None
    repeat: bool | None = None


class AddExerciseWithSetsInput(DayIdInput):
    exercise_id: int = Field(..., ge=1, description="Exercise id from fitness_search_exercises.")
    sets: int = Field(..., ge=1, le=50, description="Number of sets.")
    reps: float = Field(..., gt=0, le=9999, description="Reps per set (or seconds etc.).")
    max_reps: float | None = Field(None, gt=0, le=9999, description="Top of a rep range.")
    weight: float | None = Field(None, ge=0, le=2000, description="Load per set.")
    weight_unit: c.WeightUnit | None = Field(None, description="Defaults to the profile's unit.")
    reps_unit: c.RepetitionUnit | None = Field(None, description="What reps count.")
    rir: float | None = Field(None, ge=0, le=c.RIR_MAX, multiple_of=c.RIR_STEP)
    rest: int | None = Field(None, ge=0, le=1800, description="Rest between sets, seconds.")
    comment: str | None = Field(None, max_length=100)


def _config_value(kind: str, value: float) -> int | str:
    """Sets and rest are integers in wger; the other configs are decimals sent as strings."""
    if kind in ("sets", "rest"):
        if value != int(value):
            c.invalid(f"{kind} must be a whole number, got {value}")
        return int(value)
    return c.decimal(value)  # type: ignore[return-value]


def _next_order(w: WgerClient, path: str, **parent: Any) -> int:
    return len(w.paginate(path, 200, **parent)) + 1


def create_routine(args: CreateRoutineInput, ctx: CallContext, session: Session) -> Any:
    start = args.start or date.today()
    end = args.end or start + timedelta(weeks=_DEFAULT_ROUTINE_WEEKS)
    return c.api(ctx, session).post(
        "routine",
        c.body(
            name=args.name,
            description=args.description,
            start=start.isoformat(),
            end=end.isoformat(),
            fit_in_week=args.fit_in_week,
            is_template=args.is_template,
        ),
    )


def update_routine(args: UpdateRoutineInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(
        name=args.name,
        description=args.description,
        start=c.iso(args.start),
        end=c.iso(args.end),
        fit_in_week=args.fit_in_week,
        is_template=args.is_template,
        is_public=args.is_public,
    )
    return c.api(ctx, session).patch(f"routine/{args.routine_id}", fields)


def delete_routine(args: RoutineIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"routine/{args.routine_id}")
    return c.deleted(routine_id=args.routine_id)


def add_routine_day(args: AddDayInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    return w.post(
        "day",
        c.body(
            routine=args.routine_id,
            name=args.name,
            description=args.description,
            is_rest=args.is_rest,
            need_logs_to_advance=args.need_logs_to_advance,
            order=_next_order(w, "day", routine=args.routine_id),
        ),
    )


def update_routine_day(args: UpdateDayInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(
        name=args.name,
        description=args.description,
        is_rest=args.is_rest,
        need_logs_to_advance=args.need_logs_to_advance,
        order=args.order,
    )
    return c.api(ctx, session).patch(f"day/{args.day_id}", fields)


def delete_routine_day(args: DayIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"day/{args.day_id}")
    return c.deleted(day_id=args.day_id)


def add_slot_to_day(args: AddSlotInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    return w.post(
        "slot",
        c.body(
            day=args.day_id, comment=args.comment, order=_next_order(w, "slot", day=args.day_id)
        ),
    )


def update_slot(args: UpdateSlotInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(comment=args.comment, order=args.order)
    return c.api(ctx, session).patch(f"slot/{args.slot_id}", fields)


def delete_slot(args: SlotIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"slot/{args.slot_id}")
    return c.deleted(slot_id=args.slot_id)


def attach_exercise_to_slot(args: AttachExerciseInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    return w.post(
        "slot-entry",
        c.body(
            slot=args.slot_id,
            exercise=args.exercise_id,
            type=args.entry_type,
            repetition_unit=c.repetition_unit_id(args.reps_unit),
            weight_unit=c.weight_unit_id(args.weight_unit),
            comment=args.comment,
            order=_next_order(w, "slot-entry", slot=args.slot_id),
        ),
    )


def update_slot_entry(args: UpdateSlotEntryInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(
        exercise=args.exercise_id,
        type=args.entry_type,
        repetition_unit=c.repetition_unit_id(args.reps_unit),
        weight_unit=c.weight_unit_id(args.weight_unit),
        comment=args.comment,
        order=args.order,
    )
    return c.api(ctx, session).patch(f"slot-entry/{args.slot_entry_id}", fields)


def delete_slot_entry(args: SlotEntryIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"slot-entry/{args.slot_entry_id}")
    return c.deleted(slot_entry_id=args.slot_entry_id)


def _post_config(
    w: WgerClient, slot_entry_id: int, kind: str, value: float, *, maximum: bool = False,
    iteration: int = 1, operation: str = "r", step: str = "na", repeat: bool = True,
) -> Any:  # fmt: skip
    return w.post(
        c.config_path(kind, maximum),
        {
            "slot_entry": slot_entry_id,
            "iteration": iteration,
            "value": _config_value(kind, value),
            "operation": operation,
            "step": step,
            "repeat": repeat,
        },
    )


def set_slot_entry_config(args: SetConfigInput, ctx: CallContext, session: Session) -> Any:
    return _post_config(
        c.api(ctx, session),
        args.slot_entry_id,
        args.kind,
        args.value,
        maximum=args.maximum,
        iteration=args.iteration,
        operation=args.operation,
        step=args.step,
        repeat=args.repeat,
    )


def update_slot_entry_config(args: UpdateConfigInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(
        value=None if args.value is None else _config_value(args.kind, args.value),
        iteration=args.iteration,
        operation=args.operation,
        step=args.step,
        repeat=args.repeat,
    )
    return c.api(ctx, session).patch(
        f"{c.config_path(args.kind, args.maximum)}/{args.config_id}", fields
    )


def delete_slot_entry_config(args: ConfigRef, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"{c.config_path(args.kind, args.maximum)}/{args.config_id}")
    return c.deleted(config_id=args.config_id, kind=args.kind)


def add_exercise_with_sets(
    args: AddExerciseWithSetsInput, ctx: CallContext, session: Session
) -> Any:
    """Add an exercise to a day with its set/rep/weight prescription in one go."""
    w = c.api(ctx, session)
    weight_unit = args.weight_unit
    if args.weight is not None and weight_unit is None:
        weight_unit = c.profile_weight_unit(w)  # type: ignore[assignment]

    slot = w.post("slot", {"day": args.day_id, "order": _next_order(w, "slot", day=args.day_id)})
    try:
        entry = w.post(
            "slot-entry",
            c.body(
                slot=slot["id"],
                exercise=args.exercise_id,
                repetition_unit=c.repetition_unit_id(args.reps_unit),
                weight_unit=c.weight_unit_id(weight_unit),
                comment=args.comment,
                order=1,
            ),
        )
        wanted: list[tuple[str, float, bool]] = [
            ("sets", args.sets, False),
            ("repetitions", args.reps, False),
        ]
        if args.max_reps is not None:
            wanted.append(("repetitions", args.max_reps, True))
        for kind, value, maximum in (
            ("weight", args.weight, False),
            ("rir", args.rir, False),
            ("rest", args.rest, False),
        ):
            if value is not None:
                wanted.append((kind, value, maximum))
        for kind, value, maximum in wanted:
            _post_config(w, entry["id"], kind, value, maximum=maximum)
    except ToolError:
        # Do not leave a half-built slot in the user's routine.
        try:
            w.delete(f"slot/{slot['id']}")
        except ToolError:
            pass
        raise
    return {"slot_id": slot["id"], "slot_entry_id": entry["id"], "configs": len(wanted)}


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "create_routine",
        "Create an empty training routine. Add days with fitness_add_routine_day, then exercises "
        "with fitness_add_exercise_with_sets.",
        CreateRoutineInput,
        create_routine,
        write=True,
    )
    add(
        registry,
        "update_routine",
        "Change a routine's name, notes, dates or sharing. Only the fields you pass change.",
        UpdateRoutineInput,
        update_routine,
        write=True,
    )
    add(
        registry,
        "delete_routine",
        "Delete a routine with all its days, slots and prescriptions.",
        RoutineIdInput,
        delete_routine,
        delete=lambda a: f"Delete wger routine {a.routine_id} with all its days and exercises?",
    )
    add(
        registry,
        "add_routine_day",
        "Add a day to a routine (appended after the existing days).",
        AddDayInput,
        add_routine_day,
        write=True,
    )
    add(
        registry,
        "update_routine_day",
        "Change a day's name, notes, rest flag or position. Only the fields you pass change.",
        UpdateDayInput,
        update_routine_day,
        write=True,
    )
    add(
        registry,
        "delete_routine_day",
        "Delete a routine day with its exercises.",
        DayIdInput,
        delete_routine_day,
        delete=lambda a: f"Delete wger routine day {a.day_id} with all its exercises?",
    )
    add(
        registry,
        "add_slot_to_day",
        "Add an empty slot (exercise group) to a day. Prefer fitness_add_exercise_with_sets, "
        "which also creates the slot.",
        AddSlotInput,
        add_slot_to_day,
        write=True,
    )
    add(
        registry,
        "update_slot",
        "Change a slot's note or position.",
        UpdateSlotInput,
        update_slot,
        write=True,
    )
    add(
        registry,
        "delete_slot",
        "Delete a slot with its exercises.",
        SlotIdInput,
        delete_slot,
        delete=lambda a: f"Delete wger slot {a.slot_id} with its exercises?",
    )
    add(
        registry,
        "attach_exercise_to_slot",
        "Put an exercise into an existing slot (two exercises in one slot make a superset). "
        "Then set its prescription with fitness_set_slot_entry_config.",
        AttachExerciseInput,
        attach_exercise_to_slot,
        write=True,
    )
    add(
        registry,
        "update_slot_entry",
        "Change a slot entry's exercise, type, units, note or position.",
        UpdateSlotEntryInput,
        update_slot_entry,
        write=True,
    )
    add(
        registry,
        "delete_slot_entry",
        "Remove an exercise from a slot.",
        SlotEntryIdInput,
        delete_slot_entry,
        delete=lambda a: f"Delete wger slot entry {a.slot_entry_id}?",
    )
    add(
        registry,
        "set_slot_entry_config",
        "Set one prescription value of a slot entry: sets, repetitions, weight, rir or rest, "
        "for a routine iteration. maximum=true sets the top of a range. Creates a new config: "
        "to change an existing one use fitness_update_slot_entry_config.",
        SetConfigInput,
        set_slot_entry_config,
        write=True,
    )
    add(
        registry,
        "update_slot_entry_config",
        "Change an existing prescription value (id from fitness_list_slot_entry_configs). Only "
        "the fields you pass change.",
        UpdateConfigInput,
        update_slot_entry_config,
        write=True,
    )
    add(
        registry,
        "delete_slot_entry_config",
        "Delete one prescription value.",
        ConfigRef,
        delete_slot_entry_config,
        delete=lambda a: f"Delete wger {a.kind} config {a.config_id}?",
    )
    add(
        registry,
        "add_exercise_with_sets",
        "Add an exercise to a routine day with its prescription in one call: number of sets, "
        "reps (and a top rep for a range), weight, RiR and rest. Creates the slot, the entry "
        "and the values; if one step fails the new slot is removed again.",
        AddExerciseWithSetsInput,
        add_exercise_with_sets,
        write=True,
    )
