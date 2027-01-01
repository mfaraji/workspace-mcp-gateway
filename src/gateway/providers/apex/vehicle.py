"""Apex vehicle mileage log: log, correct and review business trips.

Wraps Apex's vehicle REST API (capability ``mileage``, BUSINESS workspaces):

* ``GET /api/vehicle/trips`` and ``GET /api/vehicle/months`` (scope ``apex:mileage.read``).
* ``POST /api/vehicle/trips``, ``PATCH`` and ``DELETE /api/vehicle/trips/{id}`` (scope
  ``apex:mileage.write``).

Apex keeps one reimbursable "Vehicle - <Month>" expense per month in step with the trips at
the CRA tiered rate. An unpaid expense is updated in place. Once it has been reimbursed Apex
never changes it: extra km are filed as a new expense for the difference, and a month that
drops below what was paid reports ``overpaidAmount``. Apex computes every amount; the model and
the gateway only read them.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_MILEAGE,
    SCOPE_MILEAGE_READ,
    SCOPE_MILEAGE_WRITE,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec

DAY = r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$"
MONTH = r"^\d{4}-(0[1-9]|1[0-2])$"

_MONTH_NOTE = (
    "The result's month (businessKm, reimbursableAmount, paidAmount, outstandingAmount, "
    "overpaidAmount, transactions) shows what Apex did with that month's Vehicle expense: an "
    "unpaid one is updated; a reimbursed one is left alone and the difference is filed as a "
    "new expense; overpaidAmount > 0 means more was reimbursed than the km are worth now "
    "(nothing is credited). Report the numbers as returned."
)


class ListTripsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int | None = Field(None, ge=2000, le=2100, description="Calendar year.")
    month: str | None = Field(None, pattern=MONTH, description="Calendar month, YYYY-MM.")


class MonthlyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int | None = Field(
        None, ge=2000, le=2100, description="Calendar year; defaults to the current year."
    )


class LogTripInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    date: str = Field(..., pattern=DAY, description="Trip date, YYYY-MM-DD.")
    purpose: str = Field(
        ..., min_length=1, max_length=200, description="Where and why (e.g. 'Client visit')."
    )
    kilometers: float = Field(..., ge=0.1, le=5000, description="Distance in km.")
    is_business: bool = Field(
        True, description="False for a personal trip: it is logged but never reimbursed."
    )


class UpdateTripInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    trip_id: str = Field(..., max_length=100, description="Trip id from the trip list.")
    date: str | None = Field(None, pattern=DAY, description="New date, YYYY-MM-DD.")
    purpose: str | None = Field(None, min_length=1, max_length=200)
    kilometers: float | None = Field(None, ge=0.1, le=5000)
    is_business: bool | None = None

    @model_validator(mode="after")
    def _something_changes(self) -> UpdateTripInput:
        if all(v is None for v in (self.date, self.purpose, self.kilometers, self.is_business)):
            raise ValueError("give at least one field to change")
        return self


class DeleteTripInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    trip_id: str = Field(..., max_length=100, description="Trip id from the trip list.")


def _creds(ctx: CallContext, workspace_id: str, scope: str):
    return apex_credentials(
        get_settings(), ctx, scopes=[scope], workspace_id=workspace_id, capability=CAP_MILEAGE
    )


def list_trips(args: ListTripsInput, ctx: CallContext, session: Session) -> Any:
    params: dict[str, Any] = {}
    if args.year:
        params["year"] = args.year
    if args.month:
        params["month"] = args.month
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_MILEAGE_READ),
        "GET",
        "/api/vehicle/trips",
        params=params or None,
    )


def monthly(args: MonthlyInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_MILEAGE_READ),
        "GET",
        "/api/vehicle/months",
        params={"year": args.year} if args.year else None,
    )


def log_trip(args: LogTripInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_MILEAGE_WRITE),
        "POST",
        "/api/vehicle/trips",
        json={
            "date": args.date,
            "purpose": args.purpose,
            "kilometers": args.kilometers,
            "isBusiness": args.is_business,
        },
    )


def update_trip(args: UpdateTripInput, ctx: CallContext, session: Session) -> Any:
    body: dict[str, Any] = {}
    if args.date is not None:
        body["date"] = args.date
    if args.purpose is not None:
        body["purpose"] = args.purpose
    if args.kilometers is not None:
        body["kilometers"] = args.kilometers
    if args.is_business is not None:
        body["isBusiness"] = args.is_business
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_MILEAGE_WRITE),
        "PATCH",
        f"/api/vehicle/trips/{args.trip_id}",
        json=body,
    )


def delete_trip(args: DeleteTripInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_MILEAGE_WRITE),
        "DELETE",
        f"/api/vehicle/trips/{args.trip_id}",
    )


def _update_preview(args: UpdateTripInput) -> str:
    changes = [
        label
        for label, value in (
            ("date", args.date),
            ("purpose", args.purpose),
            ("kilometers", args.kilometers),
            ("business/personal", args.is_business),
        )
        if value is not None
    ]
    return (
        f"Change the {', '.join(changes)} of vehicle trip {args.trip_id}? The month's Vehicle "
        "expense follows (a reimbursed one is left alone and the difference filed separately)."
    )


def _delete_preview(args: DeleteTripInput) -> str:
    return (
        f"Delete vehicle trip {args.trip_id}? The month's Vehicle expense follows (a "
        "reimbursed one is left alone)."
    )


def register(registry) -> None:
    """Register the Apex vehicle trip tools."""
    common = {
        # Same upstream as the spending tools, so they share their workspace checks.
        "provider": TRANSACTIONS_PROVIDER,
        "required_capability": CAP_MILEAGE,
    }
    registry.add(
        ToolSpec(
            name="apex_vehicle_list_trips",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List the vehicle trips logged in a Business workspace (newest first), "
                "optionally for one year or month: id, date, purpose, kilometers and whether "
                "it is business. Use it to find a trip id before changing or deleting one."
            ),
            input_model=ListTripsInput,
            handler=list_trips,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_vehicle_monthly",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Month by month for a year (default: this year): business km, what the km are "
                "worth at the CRA tiered rate (reimbursableAmount), how much has been "
                "reimbursed (paidAmount), what is still outstanding (outstandingAmount), any "
                "overpaidAmount, and the Vehicle expense transactions behind it. Apex "
                "computes every amount; report them as returned."
            ),
            input_model=MonthlyInput,
            handler=monthly,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_vehicle_log_trip",
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Log a vehicle trip (date, purpose, kilometers) in a Business workspace. "
                "Business trips are valued at the CRA two-tier mileage rate and added to the "
                "month's reimbursable Vehicle expense automatically. " + _MONTH_NOTE
            ),
            input_model=LogTripInput,
            handler=log_trip,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_vehicle_update_trip",
            risk=RiskLevel.MUTATING,
            description=("Change a logged vehicle trip (only the fields given). " + _MONTH_NOTE),
            input_model=UpdateTripInput,
            handler=update_trip,
            preview_builder=_update_preview,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_vehicle_delete_trip",
            risk=RiskLevel.MUTATING,
            description=("Delete a logged vehicle trip. Only when the user asked. " + _MONTH_NOTE),
            input_model=DeleteTripInput,
            handler=delete_trip,
            preview_builder=_delete_preview,
            **common,
        )
    )
