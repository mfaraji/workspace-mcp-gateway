"""Shared helpers for the wger tool modules: registration, units, dates, patches."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from typing import Any, Literal, NoReturn

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.registry import ToolError
from gateway.providers.wger.client import PROVIDER, WgerClient, build_client

Handler = Callable[[Any, CallContext, Session], Any]

# wger's weight-unit ids (/setting-weightunit/): kg and lb are the only two this gateway
# writes. Other ids (plates, body weight, km/h) pass through unchanged when read.
WEIGHT_UNIT_IDS: dict[str, int] = {"kg": 1, "lb": 2}
_WEIGHT_UNIT_NAMES = {v: k for k, v in WEIGHT_UNIT_IDS.items()}

# wger's repetition-unit ids (/setting-repetitionunit/). The ids are not in a natural
# order (seconds is 3, until_failure is 2), so always look a unit up by name.
REPETITION_UNIT_IDS: dict[str, int] = {
    "repetitions": 1,
    "until_failure": 2,
    "seconds": 3,
    "minutes": 4,
    "miles": 5,
    "kilometers": 6,
    "max_reps": 7,
    "meters": 8,
}

WeightUnit = Literal["kg", "lb"]
RepetitionUnit = Literal[
    "repetitions",
    "until_failure",
    "seconds",
    "minutes",
    "miles",
    "kilometers",
    "max_reps",
    "meters",
]

# A slot entry's plan is a set of "configs", one endpoint per kind: the value for each routine
# iteration. Every kind also has a ``max-`` twin holding the upper end of a range.
CONFIG_KINDS = ("sets", "repetitions", "weight", "rir", "rest")
ConfigKind = Literal["sets", "repetitions", "weight", "rir", "rest"]


def config_path(kind: str, maximum: bool = False) -> str:
    return f"{'max-' if maximum else ''}{kind}-config"


# Reps In Reserve is stored in half steps from 0 to 4.5.
RIR_MAX = 4.5
RIR_STEP = 0.5
# What the measurement value column can hold; wger checks the per-metric range itself.
MEASUREMENT_MAX = 999999.99

_BARE_DATE_TIME = time(12, 0)


def invalid(message: str) -> NoReturn:
    raise ToolError("invalid_input", message)


def api(ctx: CallContext, session: Session) -> WgerClient:
    """The caller's wger client (``not_connected`` if no API key is stored)."""
    return build_client(session, ctx)


def limit_field(default: int, maximum: int = 500, what: str = "results") -> Any:
    return Field(default, ge=1, le=maximum, description=f"Maximum number of {what} to return.")


def weight_unit_id(unit: str | None) -> int | None:
    return None if unit is None else WEIGHT_UNIT_IDS[unit]


def repetition_unit_id(unit: str | None) -> int | None:
    return None if unit is None else REPETITION_UNIT_IDS[unit]


def weight_unit_name(unit_id: Any) -> Any:
    """Name wger's numeric weight unit so a reader never guesses kg vs lb from ``1``."""
    return _WEIGHT_UNIT_NAMES.get(unit_id, unit_id)


def decimal(value: float | None) -> str | None:
    """wger sends and expects decimals as strings."""
    return None if value is None else f"{value:g}"


def at_noon(when: date | datetime | None) -> datetime | None:
    """Pin a bare date to 12:00 so it stays on that day in any timezone."""
    if when is None or isinstance(when, datetime):  # datetime is a subclass of date
        return when
    return datetime.combine(when, _BARE_DATE_TIME)


def day_range(first: date | None, last: date | None, field: str = "date") -> dict[str, datetime]:
    """List filters for the whole days ``first``..``last`` (both inclusive).

    wger stores these as timestamps, so the upper bound is midnight *after* ``last``;
    filtering on ``last`` itself would drop everything recorded on the final day.
    """
    out: dict[str, datetime] = {}
    if first is not None:
        out[f"{field}__gte"] = datetime.combine(first, time.min)
    if last is not None:
        out[f"{field}__lt"] = datetime.combine(last + timedelta(days=1), time.min)
    return out


def body(**fields: Any) -> dict[str, Any]:
    """A request body from the fields the caller actually gave (``None`` stays out)."""
    return {k: v for k, v in fields.items() if v is not None}


def patch_body(**fields: Any) -> dict[str, Any]:
    """:func:`body`, refusing a patch that would change nothing."""
    out = body(**fields)
    if not out:
        invalid("no fields to update: pass at least one field to change")
    return out


def pick(row: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: row.get(k) for k in keys if k in row}


def iso(when: date | datetime | None) -> str | None:
    return None if when is None else when.isoformat()


def uid(value: Any) -> str | None:
    """A UUID (or ``None``) as the string wger's JSON expects."""
    return None if value is None else str(value)


def read_weight_unit(w: WgerClient) -> str | None:
    """The profile's weight unit for labelling read results; ``None`` if unreadable."""
    profile = w.get("userprofile")
    unit = profile.get("weight_unit") if isinstance(profile, dict) else None
    return unit if unit in WEIGHT_UNIT_IDS else None


def profile_weight_unit(w: WgerClient) -> str:
    """The user's own weight unit from their wger profile.

    A write that omits the unit follows the profile, so a profile in pounds does not
    silently store kilograms. A profile that cannot be read refuses the write instead of
    guessing: the stored row would not say which unit was meant.
    """
    unit = read_weight_unit(w)
    if unit is None:
        invalid(
            "could not read the weight unit from the wger profile; pass weight_unit "
            "('kg' or 'lb') to say which unit the weight is in"
        )
    return unit


_LANGUAGE_IDS: dict[tuple[str, str], int] = {}


def language_id(w: WgerClient, code: str) -> int | None:
    """wger's numeric id for a language code (the table is static, so cached)."""
    key = (w.base_url, code)
    if key not in _LANGUAGE_IDS:
        rows = w.paginate("language", 5, short_name=code)
        found = next((r.get("id") for r in rows if isinstance(r.get("id"), int)), None)
        if found is None:
            return None
        _LANGUAGE_IDS[key] = found
    return _LANGUAGE_IDS[key]


def deleted(**ids: Any) -> dict[str, Any]:
    return {"deleted": True, **ids}


def add_tool(
    registry,
    name: str,
    description: str,
    model: type[BaseModel],
    handler: Handler,
    *,
    write: bool = False,
    delete: Callable[[Any], str] | None = None,
    preview: Callable[[Any], str] | None = None,
) -> None:
    """Register one ``fitness_<name>`` tool.

    * default: a read.
    * ``write=True``: a mutating tool that only touches the caller's own wger records, so it
      runs directly (LOW). The user can raise it on the access page.
    * ``delete=<preview>``: a destructive tool; MEDIUM, so the user is asked in chat first,
      with the preview text as the question.
    * ``preview=<fn>`` (with ``write=True``): the question shown if the user raises this tool to
      MEDIUM on the access page; it changes nothing while the tool stays LOW.
    """
    mutating = write or delete is not None
    registry.add(
        ToolSpec(
            name=f"fitness_{name}",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING if mutating else RiskLevel.READ,
            description=description,
            input_model=model,
            handler=handler,
            preview_builder=delete or preview,
            requires_confirmation=False if write and delete is None else None,
        )
    )
