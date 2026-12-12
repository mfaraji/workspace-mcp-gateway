"""Apex budgets (read-only): one month's budget, per category, with rollover.

Wraps ``GET /api/budgets/summary`` (scope ``apex:budgets.read``, capability ``budgets``). Apex
computes every amount (planned = limit plus what rolled over, actual, remaining, percent used);
the model and the gateway only read them.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_BUDGETS,
    SCOPE_BUDGETS_READ,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec


class SummarizeBudgetsInput(BaseModel):
    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    month: str | None = Field(
        None,
        pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        description="Calendar month, YYYY-MM. Defaults to the current month.",
    )


def summarize_budgets(args: SummarizeBudgetsInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_BUDGETS_READ],
        workspace_id=args.workspace_id,
        capability=CAP_BUDGETS,
    )
    params = {"month": args.month} if args.month else None
    return apex_call(settings, creds, "GET", "/api/budgets/summary", params=params)


def register(registry) -> None:
    """Register the Apex budget summary tool."""
    registry.add(
        ToolSpec(
            name="apex_budgets_summarize",
            # Same upstream as the spending tools, so it shares their workspace checks.
            provider=TRANSACTIONS_PROVIDER,
            risk=RiskLevel.READ,
            description=(
                "Get one month's budget (default: this month): totals (planned, actual, "
                "remaining, percent used) and each budgeted category with its limit, planned "
                "amount, spent so far, remaining, status and transaction count. rollover "
                "shows whether it is on and the amount carried in from last month (positive: "
                "unspent money added; negative: last month's overspending taken off; null "
                "when rollover is off). planned = limit + rollover. Apex computes every "
                "amount; report them as returned. Budgets exist in PERSONAL workspaces."
            ),
            input_model=SummarizeBudgetsInput,
            handler=summarize_budgets,
            required_capability=CAP_BUDGETS,
        )
    )
