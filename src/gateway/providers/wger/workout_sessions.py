"""wger workout sessions: one training day with its start, end and how it felt."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c

Impression = Literal["bad", "neutral", "good"]
_IMPRESSION_IDS = {"bad": "1", "neutral": "2", "good": "3"}
_IMPRESSION_NAMES = {v: k for k, v in _IMPRESSION_IDS.items()}


class ListSessionsInput(BaseModel):
    date_from: date | None = Field(None, description="First day to include.")
    date_to: date | None = Field(None, description="Last day to include.")
    routine_id: int | None = Field(None, ge=1, description="Only sessions of this routine.")
    limit: int = c.limit_field(50, 500, "sessions")


class SessionIdInput(BaseModel):
    session_id: UUID = Field(..., description="Workout session id (fitness_list_workout_sessions).")


class LogSessionInput(BaseModel):
    start: date | datetime | None = Field(
        None, description="When it began. A bare date lands at 12:00; omitted means now."
    )
    end: date | datetime | None = Field(None, description="When it ended.")
    impression: Impression | None = Field(None, description="How the session went.")
    notes: str | None = Field(None, max_length=1000, description="Free-text note.")
    routine_id: int | None = Field(None, ge=1, description="Routine this session belongs to.")
    day_id: int | None = Field(None, ge=1, description="Routine day this session followed.")


class UpdateSessionInput(SessionIdInput):
    start: date | datetime | None = None
    end: date | datetime | None = None
    impression: Impression | None = None
    notes: str | None = Field(None, max_length=1000)
    routine_id: int | None = Field(None, ge=1)
    day_id: int | None = Field(None, ge=1)


def _present(row: Any) -> Any:
    if isinstance(row, dict) and "impression" in row:
        return {
            **row,
            "impression": _IMPRESSION_NAMES.get(str(row["impression"]), row["impression"]),
        }
    return row


def _fields(args: LogSessionInput | UpdateSessionInput) -> dict[str, Any]:
    return c.body(
        datetime_start=c.iso(c.at_noon(args.start)),
        datetime_end=c.iso(c.at_noon(args.end)),
        impression=_IMPRESSION_IDS.get(args.impression) if args.impression else None,
        notes=args.notes,
        routine=args.routine_id,
        day=args.day_id,
    )


def list_workout_sessions(args: ListSessionsInput, ctx: CallContext, session: Session) -> Any:
    rows = c.api(ctx, session).paginate(
        "workoutsession",
        args.limit,
        routine=args.routine_id,
        ordering="-datetime_start",
        **c.day_range(args.date_from, args.date_to, "datetime_start"),
    )
    return [_present(r) for r in rows]


def get_workout_session(args: SessionIdInput, ctx: CallContext, session: Session) -> Any:
    return _present(c.api(ctx, session).get(f"workoutsession/{args.session_id}"))


def log_workout_session(args: LogSessionInput, ctx: CallContext, session: Session) -> Any:
    return _present(c.api(ctx, session).post("workoutsession", _fields(args)))


def update_workout_session(args: UpdateSessionInput, ctx: CallContext, session: Session) -> Any:
    fields = _fields(args)
    if not fields:
        c.invalid("no fields to update: pass at least one field to change")
    return _present(c.api(ctx, session).patch(f"workoutsession/{args.session_id}", fields))


def delete_workout_session(args: SessionIdInput, ctx: CallContext, session: Session) -> Any:
    c.api(ctx, session).delete(f"workoutsession/{args.session_id}")
    return c.deleted(session_id=str(args.session_id))


def register(registry) -> None:
    add = c.add_tool
    add(
        registry,
        "list_workout_sessions",
        "List training sessions, newest first, with start, end, impression and notes.",
        ListSessionsInput,
        list_workout_sessions,
    )
    add(
        registry,
        "get_workout_session",
        "Get one session by id.",
        SessionIdInput,
        get_workout_session,
    )
    add(
        registry,
        "log_workout_session",
        "Record a training session (start, end, how it felt, notes). Sets logged with "
        "fitness_log_set attach to a session by its id.",
        LogSessionInput,
        log_workout_session,
        write=True,
    )
    add(
        registry,
        "update_workout_session",
        "Change a session's times, impression, notes, routine or day. Only the fields you "
        "pass change.",
        UpdateSessionInput,
        update_workout_session,
        write=True,
    )
    add(
        registry,
        "delete_workout_session",
        "Delete one session.",
        SessionIdInput,
        delete_workout_session,
        delete=lambda a: f"Delete wger workout session {a.session_id}?",
    )
