"""wger body weight entries (``/weightentry/``), in the user's own weight unit."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c

BodyWeight = Annotated[float, Field(gt=0, le=c.MEASUREMENT_MAX)]


class LogBodyWeightInput(BaseModel):
    weight: BodyWeight = Field(
        ...,
        description="Body weight in the unit of the user's wger profile (see fitness_get_profile).",
    )
    when: date | datetime | None = Field(
        None, description="When it was measured. A bare date lands at 12:00; omitted means now."
    )


class BodyWeightHistoryInput(BaseModel):
    date_from: date | None = Field(None, description="First day to include.")
    date_to: date | None = Field(None, description="Last day to include.")
    limit: int = c.limit_field(30, 500, "entries")


class EntryIdInput(BaseModel):
    entry_id: UUID = Field(
        ..., description="Body weight entry id (fitness_get_body_weight_history)."
    )


class UpdateBodyWeightInput(EntryIdInput):
    weight: BodyWeight | None = None
    when: date | datetime | None = Field(None, description="Corrected date/time.")


def log_body_weight(args: LogBodyWeightInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    entry = w.post(
        "weightentry",
        c.body(weight=c.decimal(args.weight), date=c.iso(c.at_noon(args.when))),
    )
    return {**entry, "weight_unit": c.read_weight_unit(w)}


def get_body_weight_history(
    args: BodyWeightHistoryInput, ctx: CallContext, session: Session
) -> Any:
    w = c.api(ctx, session)
    rows = w.paginate(
        "weightentry",
        args.limit,
        ordering="-date",
        **c.day_range(args.date_from, args.date_to),
    )
    return {"weight_unit": c.read_weight_unit(w), "entries": rows}


def update_body_weight_entry(
    args: UpdateBodyWeightInput, ctx: CallContext, session: Session
) -> Any:
    fields = c.patch_body(weight=c.decimal(args.weight), date=c.iso(c.at_noon(args.when)))
    return c.api(ctx, session).patch(f"weightentry/{args.entry_id}", fields)


def delete_body_weight_entry(args: EntryIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"weightentry/{args.entry_id}")
    return c.deleted(entry_id=str(args.entry_id))


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "log_body_weight",
        "Record the user's body weight. The value is in the unit of their wger profile, "
        "which the result reports; there is no conversion.",
        LogBodyWeightInput,
        log_body_weight,
        write=True,
    )
    add(
        registry,
        "get_body_weight_history",
        "List body weight entries, newest first, with the weight unit they are in.",
        BodyWeightHistoryInput,
        get_body_weight_history,
    )
    add(
        registry,
        "update_body_weight_entry",
        "Correct a body weight entry's value or date. Only the fields you pass change.",
        UpdateBodyWeightInput,
        update_body_weight_entry,
        write=True,
    )
    add(
        registry,
        "delete_body_weight_entry",
        "Delete one body weight entry.",
        EntryIdInput,
        delete_body_weight_entry,
        delete=lambda a: f"Delete wger body weight entry {a.entry_id}?",
    )
