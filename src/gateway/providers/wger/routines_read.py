"""wger routines (training plans): reading routines, days, slots and their configs."""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.exercises import exercise_summary, language_or_default


class LimitInput(BaseModel):
    limit: int = c.limit_field(50, 200, "routines")


class RoutineIdInput(BaseModel):
    routine_id: int = Field(..., ge=1, description="Routine id from fitness_list_routines.")


class WorkoutForDateInput(RoutineIdInput):
    workout_date: date | None = Field(None, description="Day to look up; defaults to today.")


class DayIdInput(BaseModel):
    day_id: int = Field(..., ge=1, description="Routine day id from fitness_list_routine_days.")


class SlotsInput(DayIdInput):
    pass


class SlotIdInput(BaseModel):
    slot_id: int = Field(..., ge=1, description="Slot id from fitness_list_slots.")


class SlotEntryIdInput(BaseModel):
    slot_entry_id: int = Field(
        ..., ge=1, description="Slot entry id from fitness_list_slot_entries."
    )


class ListConfigsInput(SlotEntryIdInput):
    kind: c.ConfigKind | None = Field(
        None, description="Only this kind of config; omit for all five (sets, reps, weight, ...)."
    )


def list_routines(args: LimitInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate(
        "routine", args.limit, is_template=False, ordering="-created"
    )


def list_templates(args: LimitInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("templates", args.limit)


def list_public_templates(args: LimitInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("public-templates", args.limit)


def get_routine(args: RoutineIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"routine/{args.routine_id}/structure")


def _exercise_names(w: WgerClient, ids: set[int]) -> dict[int, str | None]:
    if not ids:
        return {}
    language = language_or_default(None)
    lang_id = c.language_id(w, language)
    rows = w.paginate("exerciseinfo", len(ids), id__in=sorted(ids), language__code=language)
    return {r["id"]: exercise_summary(r, lang_id)["name"] for r in rows if "id" in r}


def get_workout_for_date(args: WorkoutForDateInput, ctx: CallContext, session: Session) -> Any:
    """What a routine prescribes on one date: one entry per planned set (gym mode)."""
    w = c.api(ctx, session)
    target = (args.workout_date or date.today()).isoformat()
    sequence = w.get(f"routine/{args.routine_id}/date-sequence-gym")
    found = next((e for e in sequence or [] if str(e.get("date")) == target), None)
    base = {"routine_id": args.routine_id, "date": target}
    if found is None:
        return {**base, "in_routine": False, "is_rest_day": False, "planned": []}
    day = found.get("day")
    out = {
        **base,
        "in_routine": True,
        "iteration": found.get("iteration"),
        "label": found.get("label"),
        "day_id": day.get("id") if day else None,
        "day_name": day.get("name") if day else None,
        "day_description": day.get("description") if day else None,
        "is_rest_day": day is None or bool(day.get("is_rest")),
    }
    sets = [s for slot in found.get("slots") or [] for s in slot.get("sets") or []]
    names = _exercise_names(w, {s["exercise"] for s in sets if isinstance(s.get("exercise"), int)})
    planned = []
    for s in sets:
        planned.append(
            {
                "slot_entry_id": s.get("slot_entry_id"),
                "exercise_id": s.get("exercise"),
                "exercise_name": names.get(s.get("exercise")),
                "reps": s.get("repetitions"),
                "max_reps": s.get("max_repetitions"),
                "reps_unit": s.get("repetitions_unit"),
                "weight": s.get("weight"),
                "weight_unit": c.weight_unit_name(s.get("weight_unit")),
                "rir": s.get("rir"),
                "rest": s.get("rest"),
                "type": s.get("type"),
                "text": s.get("text_repr"),
                "comment": s.get("comment"),
            }
        )
    return {**out, "planned": planned}


def list_routine_days(args: RoutineIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("day", 100, routine=args.routine_id, ordering="order")


def get_routine_day(args: DayIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"day/{args.day_id}")


def list_slots(args: SlotsInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("slot", 100, day=args.day_id, ordering="order")


def list_slot_entries(args: SlotIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("slot-entry", 100, slot=args.slot_id, ordering="order")


def get_slot_entry(args: SlotEntryIdInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"slot-entry/{args.slot_entry_id}")


def list_slot_entry_configs(args: ListConfigsInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    out: dict[str, Any] = {}
    for kind in [args.kind] if args.kind else c.CONFIG_KINDS:
        for maximum in (False, True):
            rows = w.paginate(
                c.config_path(kind, maximum),
                200,
                slot_entry=args.slot_entry_id,
                ordering="iteration",
            )
            out[f"max_{kind}" if maximum else kind] = rows
    return out


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "list_routines",
        "List the user's training routines (not templates), newest first.",
        LimitInput,
        list_routines,
    )
    add(
        registry, "list_templates", "List the user's routine templates.", LimitInput, list_templates
    )
    add(
        registry,
        "list_public_templates",
        "List routine templates shared publicly by other wger users.",
        LimitInput,
        list_public_templates,
    )
    add(
        registry,
        "get_routine",
        "Get a routine's full structure in one call: days, slots, exercises and the "
        "prescribed sets, reps, weight, RiR and rest.",
        RoutineIdInput,
        get_routine,
    )
    add(
        registry,
        "get_workout_for_date",
        "What a routine prescribes on a date (default today): the day's name and notes, and "
        "one entry per planned set with exercise, reps, weight, RiR and rest. A rest day has "
        "no planned sets. Pass routine_id, slot_entry_id and iteration from here to "
        "fitness_log_set so the logged set attaches to the plan. Quote day_description: it "
        "carries the user's own rep ranges and form cues.",
        WorkoutForDateInput,
        get_workout_for_date,
    )
    add(
        registry,
        "list_routine_days",
        "List the days of a routine.",
        RoutineIdInput,
        list_routine_days,
    )
    add(registry, "get_routine_day", "Get one routine day.", DayIdInput, get_routine_day)
    add(
        registry,
        "list_slots",
        "List the slots (exercise groups) of a routine day.",
        SlotsInput,
        list_slots,
    )
    add(
        registry,
        "list_slot_entries",
        "List the exercises in a slot.",
        SlotIdInput,
        list_slot_entries,
    )
    add(
        registry,
        "get_slot_entry",
        "Get one exercise entry of a slot.",
        SlotEntryIdInput,
        get_slot_entry,
    )
    add(
        registry,
        "list_slot_entry_configs",
        "List the prescription of one slot entry: sets, repetitions, weight, RiR and rest per "
        "routine iteration, with the upper end of each range. fitness_get_routine returns the "
        "same for a whole routine in one call.",
        ListConfigsInput,
        list_slot_entry_configs,
    )
