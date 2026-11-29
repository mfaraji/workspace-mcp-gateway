"""wger equipment catalog (barbell, dumbbell, ...)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c


class ListEquipmentInput(BaseModel):
    limit: int = c.limit_field(100, what="equipment entries")


class GetEquipmentInput(BaseModel):
    equipment_id: int = Field(..., ge=1, description="Equipment id from fitness_list_equipment.")


def list_equipment(args: ListEquipmentInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).paginate("equipment", args.limit)


def get_equipment(args: GetEquipmentInput, ctx: CallContext, session: Session) -> Any:
    return c.api(ctx, session).get(f"equipment/{args.equipment_id}")


def register(registry) -> None:
    c.add_tool(
        registry,
        "list_equipment",
        "List the exercise equipment catalog (id and name). Use the ids to filter "
        "fitness_search_exercises_by_filter.",
        ListEquipmentInput,
        list_equipment,
    )
    c.add_tool(
        registry,
        "get_equipment",
        "Get one equipment entry by id.",
        GetEquipmentInput,
        get_equipment,
    )
