"""Typed inputs and outputs for ``fitness_create_workout_plan_batch`` and ``..._rebalance_...``."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, model_validator

from gateway.providers.wger import common as c
from gateway.providers.wger.coaching.models import UUID_PATTERN, IdempotencyKey, Strict, Weekday

EntryType = Literal["normal", "warmup", "dropset", "myo", "partial", "forced", "tut", "iso", "jump"]
Reps = Annotated[float, Field(gt=0, le=9999)]
Load = Annotated[float, Field(ge=0, le=2000)]
Rir = Annotated[float, Field(ge=0, le=c.RIR_MAX, multiple_of=c.RIR_STEP)]
RestSeconds = Annotated[int, Field(ge=0, le=7200)]
SetCount = Annotated[int, Field(ge=1, le=50)]
Iteration = Annotated[int, Field(ge=1, le=1000)]

# A set counted in time or distance has no weight to progress, so these units are "cardio-like".
CARDIO_UNITS = ("seconds", "minutes", "miles", "kilometers", "meters")
NO_REPS_UNITS = ("until_failure", "max_reps")


class ProgressionStep(Strict):
    """From ``effective_iteration`` on these values apply, until a later step replaces them."""

    effective_iteration: Iteration = Field(
        ..., description="Routine iteration (week or cycle) the values start on; 1 is the base."
    )
    sets: SetCount | None = None
    min_reps: Reps | None = None
    max_reps: Reps | None = None
    weight: Load | None = None
    rir: Rir | None = None
    rest_seconds: RestSeconds | None = None

    @model_validator(mode="after")
    def _something(self) -> ProgressionStep:
        values = (self.sets, self.min_reps, self.max_reps, self.weight, self.rir, self.rest_seconds)
        if all(v is None for v in values):
            raise ValueError("a progression step must change at least one value")
        if self.min_reps and self.max_reps and self.min_reps > self.max_reps:
            raise ValueError("min_reps cannot exceed max_reps")
        return self


class ExerciseSpec(Strict):
    exercise_id: int = Field(..., ge=1, description="wger exercise id (fitness_search_exercises).")
    order: int = Field(..., ge=1, le=100, description="Position within the day (1 = first).")
    sets: SetCount
    min_reps: Reps | None = Field(
        None, description="Reps, or the amount for a timed/distance set; omit for until_failure."
    )
    max_reps: Reps | None = Field(None, description="Top of a rep range; omit for a fixed target.")
    reps_unit: c.RepetitionUnit = Field(
        "repetitions", description="seconds/minutes/meters/... for timed, cardio or distance sets."
    )
    weight: Load | None = Field(None, description="Omit for bodyweight exercises.")
    weight_unit: c.WeightUnit | None = Field(
        None, description="Defaults to the wger profile's unit."
    )
    rir: Rir | None = None
    rest_seconds: RestSeconds | None = None
    notes: str | None = Field(None, max_length=100)
    entry_type: EntryType = "normal"
    superset_group: str | None = Field(
        None,
        max_length=20,
        description="Exercises of one day sharing this label are performed as one superset.",
    )
    unilateral: bool = Field(False, description="Done one side at a time; noted as 'per side'.")
    progression: list[ProgressionStep] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _range(self) -> ExerciseSpec:
        if self.max_reps is not None and self.min_reps is None:
            raise ValueError("max_reps needs min_reps")
        if self.min_reps and self.max_reps and self.min_reps > self.max_reps:
            raise ValueError("min_reps cannot exceed max_reps")
        return self


class DaySpec(Strict):
    name: str = Field(..., min_length=1, max_length=20)
    weekday: Weekday | None = Field(
        None, description="Give every day a weekday or none; gaps become rest days."
    )
    is_rest: bool = False
    description: str | None = Field(None, max_length=1000)
    exercises: list[ExerciseSpec] = Field(default_factory=list, max_length=30)


class CreatePlanInput(Strict):
    name: str = Field(..., min_length=1, max_length=25, description="Routine name.")
    description: str | None = Field(None, max_length=1000)
    strategy_id: str | None = Field(None, pattern=UUID_PATTERN)
    strategy_version: int | None = Field(None, ge=1)
    start_date: date | None = Field(None, description="Defaults to today.")
    end_date: date | None = Field(
        None, description="Defaults to 12 weeks after start; max 120 days."
    )
    days: list[DaySpec] = Field(..., min_length=1, max_length=14)
    dry_run: bool = Field(False, description="Validate and preview; write nothing.")
    idempotency_key: IdempotencyKey


class DayOut(BaseModel):
    day_id: int | None
    name: str
    order: int
    is_rest: bool
    weekday: int | None = None
    generated: bool = False


class SlotEntryOut(BaseModel):
    day_id: int | None
    day_name: str
    exercise_id: int
    order: int
    slot_id: int | None
    slot_entry_id: int | None


class CreatePlanResult(BaseModel):
    routine_id: int | None
    plan_version: int
    day_ids: list[int | None]
    days: list[DayOut]
    slot_entry_ids: list[SlotEntryOut]
    total_workouts: int
    planned_writes: int
    validation_warnings: list[str]
    status: Literal["preview", "created", "already_applied"]
    # Only on a dry run: the complete normalised plan, built from the same payloads the real
    # call would send to wger.
    routine: dict[str, Any] | None = None
    schedule: dict[str, Any] | None = None
    plan: list[dict[str, Any]] | None = None
    generated_rest_days: list[dict[str, Any]] | None = None
    write_counts: dict[str, int] | None = None


# --- rebalance ---------------------------------------------------------------------------------

Operation = Literal[
    "update_prescription",
    "substitute_exercise",
    "add_exercise",
    "remove_exercise",
    "reorder_exercise",
    "update_schedule",
    "update_progression",
]


class Prescription(Strict):
    """Values for the change's first affected iteration (they carry forward until a later step)."""

    sets: SetCount | None = None
    min_reps: Reps | None = None
    max_reps: Reps | None = None
    weight: Load | None = None
    rir: Rir | None = None
    rest_seconds: RestSeconds | None = None

    def values(self) -> dict[str, Any]:
        return {k: v for k, v in self.model_dump().items() if v is not None}


class AddedExercise(Strict):
    """What ``add_exercise`` needs besides the prescription."""

    reps_unit: c.RepetitionUnit = "repetitions"
    weight_unit: c.WeightUnit | None = None
    entry_type: EntryType = "normal"
    notes: str | None = Field(None, max_length=100)
    position: int | None = Field(None, ge=1, le=100, description="Slot position; default last.")
    superset_with_slot_entry_id: int | None = Field(None, ge=1)


class ScheduleChange(Strict):
    day_name: str | None = Field(None, min_length=1, max_length=20)
    day_description: str | None = Field(None, max_length=1000)
    is_rest: bool | None = None
    weekday: Weekday | None = Field(None, description="Swap this day with the day on that weekday.")
    routine_end: date | None = Field(None, description="Move the routine's last day.")

    @model_validator(mode="after")
    def _something(self) -> ScheduleChange:
        if all(v is None for v in self.model_dump().values()):
            raise ValueError("a schedule change must change at least one field")
        return self


class Evidence(Strict):
    metric: str = Field(..., min_length=1, max_length=60, description="E.g. 'bench e1RM trend'.")
    observed: float | str | None = None
    unit: str | None = Field(None, max_length=20)
    exercise_id: int | None = Field(None, ge=1)
    period_days: int | None = Field(None, ge=1, le=365)
    note: str | None = Field(None, max_length=300)


class Change(Strict):
    operation: Operation
    day_id: int | None = Field(None, ge=1)
    slot_entry_id: int | None = Field(None, ge=1)
    exercise_id: int | None = Field(None, ge=1, description="New exercise (substitute/add).")
    prescription: Prescription | None = None
    progression: list[ProgressionStep] | None = Field(None, max_length=100)
    added: AddedExercise | None = Field(None, description="Extra settings for add_exercise.")
    position: int | None = Field(None, ge=1, le=100, description="New slot position (reorder).")
    schedule: ScheduleChange | None = Field(None, description="Fields for update_schedule.")
    reason: str | None = Field(None, max_length=300)

    @model_validator(mode="after")
    def _needs(self) -> Change:
        op, missing = self.operation, []
        need: dict[str, list[str]] = {
            "update_prescription": ["slot_entry_id", "prescription"],
            "update_progression": ["slot_entry_id", "progression"],
            "substitute_exercise": ["slot_entry_id", "exercise_id"],
            "add_exercise": ["day_id", "exercise_id", "prescription"],
            "remove_exercise": ["slot_entry_id"],
            "reorder_exercise": ["slot_entry_id", "position"],
            "update_schedule": ["schedule"],
        }
        for name in need[op]:
            if getattr(self, name) is None:
                missing.append(name)
        if op == "update_schedule" and self.schedule and self.schedule.weekday and not self.day_id:
            missing.append("day_id")
        if missing:
            raise ValueError(f"operation '{op}' needs: {', '.join(missing)}")
        if (
            op == "add_exercise"
            and self.prescription
            and (self.prescription.sets is None or self.prescription.min_reps is None)
            and (self.added is None or self.added.reps_unit not in NO_REPS_UNITS)
        ):
            raise ValueError("operation 'add_exercise' needs prescription.sets and min_reps")
        return self


class RebalanceInput(Strict):
    routine_id: int = Field(..., ge=1, description="wger routine id.")
    expected_plan_version: int = Field(
        ...,
        ge=0,
        description="The plan_version you read (0 for a routine the coaching tools have not "
        "touched yet). A mismatch is a version_conflict.",
    )
    effective_from: date | None = Field(
        None, description="First date the changes apply to; today or later. Defaults to today."
    )
    strategy_version: int | None = Field(None, ge=1)
    reason: str = Field(..., min_length=1, max_length=500)
    evidence: list[Evidence] = Field(default_factory=list, max_length=30)
    changes: list[Change] = Field(default_factory=list, max_length=100)
    rollback_to_version: int | None = Field(
        None, ge=1, description="Restore the future prescriptions of an earlier plan version."
    )
    adopt_existing: bool = Field(
        False,
        description="Bring a routine the coaching tools have not tracked yet under version "
        "control WITHOUT changing it: its current structure and prescriptions are recorded as "
        "plan version 1 (ids, logs and prescriptions untouched) and linked to strategy_version "
        "if given. Use expected_plan_version=0, no changes and no rollback.",
    )
    allow_partial: bool = Field(
        False, description="Apply the valid changes even if some are rejected."
    )
    dry_run: bool = Field(False, description="Preview the diff; change nothing.")
    idempotency_key: IdempotencyKey

    @model_validator(mode="after")
    def _one_mode(self) -> RebalanceInput:
        modes = [bool(self.changes), self.rollback_to_version is not None, self.adopt_existing]
        if sum(modes) > 1:
            raise ValueError(
                "changes, rollback_to_version and adopt_existing are separate requests: pass one"
            )
        if not any(modes):
            raise ValueError("pass changes, rollback_to_version or adopt_existing=true")
        return self


class AppliedChange(BaseModel):
    index: int
    operation: str
    day_id: int | None = None
    slot_entry_id: int | None = None
    replaces_slot_entry_id: int | None = None
    exercise_id: int | None = None
    iteration: int | None = None
    effective_date: str | None = None
    note: str | None = None


class RejectedChange(BaseModel):
    index: int
    operation: str
    code: str
    message: str


class RebalanceResult(BaseModel):
    routine_id: int
    previous_version: int
    new_version: int
    effective_from: str
    applied_changes: list[AppliedChange]
    rejected_changes: list[RejectedChange]
    before_after_diff: list[dict[str, Any]]
    validation_warnings: list[str]
    status: Literal["preview", "applied", "adopted", "rejected", "unchanged", "already_applied"]
    adopted: dict[str, Any] | None = None
