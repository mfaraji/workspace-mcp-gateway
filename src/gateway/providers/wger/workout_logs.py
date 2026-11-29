"""wger workout logs: one row per performed set."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c

REPS_MAX = 9999
WEIGHT_MAX = 2000
REST_MAX = 7200

Reps = Annotated[float, Field(gt=0, le=REPS_MAX)]
Weight = Annotated[float, Field(ge=0, le=WEIGHT_MAX)]
Rir = Annotated[float, Field(ge=0, le=c.RIR_MAX, multiple_of=c.RIR_STEP)]
Rest = Annotated[int, Field(ge=0, le=REST_MAX)]
Iteration = Annotated[int, Field(ge=1, le=1000)]

_PLAN_HELP = (
    "Links a set to the routine it was performed from (ids come from "
    "fitness_get_workout_for_date). Without them the set is logged as freestanding work."
)


class LogSetInput(BaseModel):
    exercise_id: int = Field(
        ...,
        ge=1,
        description="The exercise actually performed (a substitute's own id if it was swapped).",
    )
    reps: Reps = Field(..., description="Repetitions, or the amount counted by reps_unit.")
    weight: Weight = Field(..., description="Load; 0 for an unloaded set.")
    workout_log_date: date | datetime | None = Field(
        None, description="When it was done. A bare date lands at 12:00; omitted means now."
    )
    rir: Rir | None = Field(
        None, description="Reps In Reserve (0-4.5 in half steps). For a range, give the lower."
    )
    weight_unit: c.WeightUnit | None = Field(
        None, description="'kg' or 'lb'. Omitted, it follows the unit in the user's wger profile."
    )
    reps_unit: c.RepetitionUnit | None = Field(
        None,
        description="What `reps` counts. Omitted means repetitions; use 'seconds' for a plank.",
    )
    rest: Rest | None = Field(None, description="Rest after the set, in seconds.")
    routine_id: int | None = Field(None, ge=1, description=_PLAN_HELP)
    slot_entry_id: int | None = Field(None, ge=1, description=_PLAN_HELP)
    iteration: Iteration | None = Field(None, description="Which repeat of the routine this is.")
    reps_target: Annotated[float, Field(ge=0, le=REPS_MAX)] | None = Field(
        None, description="Prescribed reps, to record next to what was done."
    )
    weight_target: Annotated[float, Field(ge=0, le=WEIGHT_MAX)] | None = Field(
        None, description="Prescribed weight."
    )
    rir_target: Rir | None = Field(None, description="Prescribed Reps In Reserve.")
    rest_target: Rest | None = Field(None, description="Prescribed rest in seconds.")
    session_id: UUID | None = Field(
        None,
        description=(
            "Workout session id (fitness_list_workout_sessions); wger opens one if omitted."
        ),
    )
    notes: str | None = Field(None, max_length=1000, description="Free-text note for this set.")


class ListLogsInput(BaseModel):
    date_from: date | None = Field(None, description="First day to include.")
    date_to: date | None = Field(None, description="Last day to include.")
    exercise_id: int | None = Field(None, ge=1, description="Only sets of this exercise.")
    limit: int = c.limit_field(100, 1000, "sets")


class LogIdInput(BaseModel):
    log_id: UUID = Field(..., description="Workout log id (from fitness_log_set or the list).")


class UpdateLogInput(LogIdInput):
    reps: Reps | None = None
    weight: Weight | None = None
    rir: Rir | None = None
    when: date | datetime | None = Field(None, description="Corrected date/time of the set.")
    weight_unit: c.WeightUnit | None = Field(
        None, description="Only changes the stored unit when given."
    )
    reps_unit: c.RepetitionUnit | None = None
    exercise_id: int | None = Field(
        None, ge=1, description="Fix a set logged on the wrong exercise."
    )
    rest: Rest | None = None
    reps_target: Annotated[float, Field(ge=0, le=REPS_MAX)] | None = None
    weight_target: Annotated[float, Field(ge=0, le=WEIGHT_MAX)] | None = None
    rir_target: Rir | None = None
    rest_target: Rest | None = None
    routine_id: int | None = Field(None, ge=1, description=_PLAN_HELP)
    slot_entry_id: int | None = Field(None, ge=1, description=_PLAN_HELP)
    iteration: Iteration | None = None
    session_id: UUID | None = None
    notes: str | None = Field(None, max_length=1000)


def _present(row: Any) -> Any:
    if isinstance(row, dict) and "weight_unit" in row:
        return {**row, "weight_unit": c.weight_unit_name(row["weight_unit"])}
    return row


def log_set(args: LogSetInput, ctx: CallContext, session: Session) -> Any:
    if args.slot_entry_id is not None and args.routine_id is None:
        c.invalid("slot_entry_id needs routine_id; both come from fitness_get_workout_for_date")
    w = c.api(ctx, session)
    unit = args.weight_unit or c.profile_weight_unit(w)
    created = w.post(
        "workoutlog",
        c.body(
            exercise=args.exercise_id,
            repetitions=c.decimal(args.reps),
            repetitions_unit=c.repetition_unit_id(args.reps_unit),
            weight=c.decimal(args.weight),
            weight_unit=c.weight_unit_id(unit),
            date=c.iso(c.at_noon(args.workout_log_date)),
            rir=c.decimal(args.rir),
            rest=args.rest,
            routine=args.routine_id,
            slot_entry=args.slot_entry_id,
            iteration=args.iteration,
            repetitions_target=c.decimal(args.reps_target),
            weight_target=c.decimal(args.weight_target),
            rir_target=c.decimal(args.rir_target),
            rest_target=args.rest_target,
            session=c.uid(args.session_id),
            notes=args.notes,
        ),
    )
    return _present(created)


def list_workout_logs(args: ListLogsInput, ctx: CallContext, session: Session) -> Any:
    rows = c.api(ctx, session).paginate(
        "workoutlog",
        args.limit,
        exercise=args.exercise_id,
        ordering="-date",
        **c.day_range(args.date_from, args.date_to),
    )
    return [_present(r) for r in rows]


def get_workout_log(args: LogIdInput, ctx: CallContext, session: Session) -> Any:
    return _present(c.api(ctx, session).get(f"workoutlog/{args.log_id}"))


def update_workout_log(args: UpdateLogInput, ctx: CallContext, session: Session) -> Any:
    fields = c.patch_body(
        repetitions=c.decimal(args.reps),
        repetitions_unit=c.repetition_unit_id(args.reps_unit),
        weight=c.decimal(args.weight),
        weight_unit=c.weight_unit_id(args.weight_unit),
        rir=c.decimal(args.rir),
        date=c.iso(c.at_noon(args.when)),
        exercise=args.exercise_id,
        rest=args.rest,
        repetitions_target=c.decimal(args.reps_target),
        weight_target=c.decimal(args.weight_target),
        rir_target=c.decimal(args.rir_target),
        rest_target=args.rest_target,
        routine=args.routine_id,
        slot_entry=args.slot_entry_id,
        iteration=args.iteration,
        session=c.uid(args.session_id),
        notes=args.notes,
    )
    return _present(c.api(ctx, session).patch(f"workoutlog/{args.log_id}", fields))


def delete_workout_log(args: LogIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"workoutlog/{args.log_id}")
    return c.deleted(log_id=str(args.log_id))


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "log_set",
        "Log one performed set (exercise, reps, weight). It only inserts: to fix a set use "
        "fitness_update_workout_log with the returned id, or a second row is created. "
        "weight_unit follows the user's wger profile when omitted. Pass routine_id, "
        "slot_entry_id and iteration (from fitness_get_workout_for_date) to attach the set to "
        "its plan. For a substitution pass the exercise actually performed as exercise_id "
        "and still point the plan ids at the planned slot. Set reps_unit for timed or "
        "distance sets, otherwise a plank is stored as 60 repetitions.",
        LogSetInput,
        log_set,
        write=True,
    )
    add(
        registry,
        "list_workout_logs",
        "List logged sets, newest first, optionally for a date range and/or one exercise.",
        ListLogsInput,
        list_workout_logs,
    )
    add(registry, "get_workout_log", "Get one logged set by id.", LogIdInput, get_workout_log)
    add(
        registry,
        "update_workout_log",
        "Correct a logged set. Only the fields you pass change; the stored unit is left "
        "alone unless weight_unit is given.",
        UpdateLogInput,
        update_workout_log,
        write=True,
    )
    add(
        registry,
        "delete_workout_log",
        "Delete one logged set.",
        LogIdInput,
        delete_workout_log,
        delete=lambda a: f"Delete wger workout log {a.log_id}?",
    )
