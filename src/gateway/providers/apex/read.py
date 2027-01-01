"""Apex read-only tools: clients, timesheets and invoice revenue."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    SCOPE_CLIENTS_READ,
    SCOPE_INVOICING_READ,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
)
from gateway.providers.apex.transactions import Period
from gateway.providers.apex.ui import BILLING_NOTE, BILLING_UI
from gateway.providers.base import CallContext, RiskLevel, ToolSpec

PROVIDER = "apex"


class ListClientsInput(BaseModel):
    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


class ListTimesheetsInput(BaseModel):
    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    client_id: str | None = Field(
        None, description="Filter to one client's timesheets, by client UUID."
    )


class GetLastTimesheetInput(BaseModel):
    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    client_id: str = Field(..., description="Client UUID to look up the latest timesheet for.")


class RevenueSummaryInput(BaseModel):
    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    period: Period | None = Field(
        None,
        description=(
            "Preset window; defaults to ytd (this year so far). 'this_year' is the calendar "
            "year, 'last_year' the full previous one, 'fiscal_ytd' the fiscal year so far. "
            "Ignored when from_date is given."
        ),
    )
    from_date: date | None = Field(
        None, description="Inclusive start date (YYYY-MM-DD). Overrides period."
    )
    to_date: date | None = Field(
        None, description="Inclusive end date (YYYY-MM-DD); defaults to today. Needs from_date."
    )
    currency: Literal["CAD", "USD", "separate"] = Field(
        "CAD",
        description=(
            "CAD (default): every invoice converted to CAD. USD: every invoice converted to "
            "USD. separate: CAD and USD invoices totalled on their own, no conversion. Use "
            "USD or separate only when the user asks for it."
        ),
    )
    basis: Literal["paid", "invoiced"] = Field(
        "paid",
        description=(
            "paid (default): paid invoices, by payment date. invoiced: sent and paid "
            "invoices, by issue date (include unpaid ones)."
        ),
    )
    client_id: str | None = Field(
        None,
        description="Only this client (UUID from apex_list_clients). Omit for all clients.",
    )

    @model_validator(mode="after")
    def _range(self):
        if self.to_date and not self.from_date:
            raise ValueError("to_date needs from_date")
        if self.from_date and self.to_date and self.from_date > self.to_date:
            raise ValueError("from_date must not be after to_date")
        return self


def list_clients(args: ListClientsInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_CLIENTS_READ],
        workspace_id=args.workspace_id,
        capability="clients",
    )
    return apex_call(settings, creds, "GET", "/api/clients")


def list_timesheets(args: ListTimesheetsInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_INVOICING_READ],
        workspace_id=args.workspace_id,
        capability="invoicing",
    )
    params = {"clientId": args.client_id} if args.client_id else None
    return apex_call(settings, creds, "GET", "/api/timesheets", params=params)


def get_last_timesheet(args: GetLastTimesheetInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_INVOICING_READ],
        workspace_id=args.workspace_id,
        capability="invoicing",
    )
    return apex_call(
        settings, creds, "GET", "/api/timesheets/last", params={"clientId": args.client_id}
    )


def revenue_summary(args: RevenueSummaryInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_INVOICING_READ],
        workspace_id=args.workspace_id,
        capability="invoicing",
    )
    params = {
        "period": args.period,
        "from": args.from_date.isoformat() if args.from_date else None,
        "to": args.to_date.isoformat() if args.to_date else None,
        "currency": args.currency,
        "basis": args.basis,
        "clientId": args.client_id,
    }
    return apex_call(
        settings,
        creds,
        "GET",
        "/api/invoices/revenue",
        params={k: v for k, v in params.items() if v is not None},
    )


def register(registry) -> None:
    """Register Apex read tools with the tool registry."""
    registry.add(
        ToolSpec(
            name="apex_list_clients",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List clients in the Apex workspace, including id, billing mode (DIRECT "
                "or TIMESHEET), hourly rate, and HST setting. Use this to find a client's "
                "id and billing mode before creating an invoice. " + BILLING_NOTE
            ),
            input_model=ListClientsInput,
            handler=list_clients,
            required_capability="clients",
            ui_resource=BILLING_UI,
            ui_app_callable=True,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_list_timesheets",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description="List Apex timesheets, optionally filtered to one client. Timesheets "
            "only cover clients billed by timesheet: for revenue or income use "
            "apex_revenue_summary. " + BILLING_NOTE,
            input_model=ListTimesheetsInput,
            handler=list_timesheets,
            required_capability="invoicing",
            ui_resource=BILLING_UI,
            ui_app_callable=True,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_get_last_timesheet",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Get the most recent timesheet for a client, by latest period end. Useful "
                "for defaulting the next billing period's start date (day after the last "
                "period's end). " + BILLING_NOTE
            ),
            input_model=GetLastTimesheetInput,
            handler=get_last_timesheet,
            required_capability="invoicing",
            ui_resource=BILLING_UI,
            ui_app_callable=True,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_revenue_summary",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Business revenue from invoices, for every client of the workspace unless "
                "client_id is given: total, totals per invoice currency and a per-client "
                "breakdown, calculated by Apex (never add up invoices yourself). Revenue is "
                "invoice subtotals before GST/HST. Totals are in CAD unless the user asks for "
                "USD (currency='USD') or for each currency on its own (currency='separate'). "
                "Use it for 'my revenue/income/sales in 2026' in a BUSINESS workspace (pass "
                "period='this_year'). When you answer, state interpretation.period, the basis "
                "and the currency, and mention leftOut (drafts, unpaid invoices)."
            ),
            input_model=RevenueSummaryInput,
            handler=revenue_summary,
            required_capability="invoicing",
        )
    )
