"""Apex budgets: envelopes (budget lines) grouped as fixed, flexible or sinking.

Wraps Apex's budget REST API (capability ``budgets``, PERSONAL workspaces):

* ``GET /api/budgets/summary`` and ``GET /api/budgets/lines/{id}/history`` (scope
  ``apex:budgets.read``): one month's budget, or one envelope month by month.
* ``GET /api/budgets/annual`` (read): a calendar year's allocation, spending and variance by
  month, group and envelope, from the same rollover ledger.
* ``GET /api/budgets/recommendations`` (read): proposed envelopes from spending history.
* ``PUT /api/budgets/lines`` and ``DELETE /api/budgets/lines/{id}`` (scope
  ``apex:budgets.write``): save or remove an envelope the user approved, from a month on;
  earlier months keep the configuration they had.

Apex computes every amount (allocation, rollover, actual, remaining, status); the model and
the gateway only read them.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_BUDGETS,
    SCOPE_BUDGETS_READ,
    SCOPE_BUDGETS_WRITE,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec

MONTH = r"^\d{4}-(0[1-9]|1[0-2])$"
Group = Literal["FIXED", "FLEXIBLE", "SINKING"]


class SummarizeBudgetsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    month: str | None = Field(
        None,
        pattern=MONTH,
        description=(
            "Calendar month, YYYY-MM. Defaults to the current month. With budget_line_id, "
            "the last month of the history."
        ),
    )
    budget_line_id: str | None = Field(
        None,
        max_length=100,
        description=(
            "An envelope's budgetLineId from the summary: returns that envelope month by "
            "month instead (allocation, rollover carried in, available, spent, balance, group "
            "and categories as they were each month)."
        ),
    )
    months: int = Field(12, ge=1, le=60, description="With budget_line_id: months of history.")


def _creds(ctx: CallContext, workspace_id: str, scope: str):
    return apex_credentials(
        get_settings(), ctx, scopes=[scope], workspace_id=workspace_id, capability=CAP_BUDGETS
    )


def summarize_budgets(args: SummarizeBudgetsInput, ctx: CallContext, session: Session) -> Any:
    creds = _creds(ctx, args.workspace_id, SCOPE_BUDGETS_READ)
    if args.budget_line_id:
        params: dict[str, Any] = {"months": args.months}
        if args.month:
            params["month"] = args.month
        return apex_call(
            get_settings(),
            creds,
            "GET",
            f"/api/budgets/lines/{args.budget_line_id}/history",
            params=params,
        )
    params = {"month": args.month} if args.month else None
    return apex_call(get_settings(), creds, "GET", "/api/budgets/summary", params=params)


class AnnualBudgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int | None = Field(
        None,
        ge=2000,
        le=2100,
        description="Calendar year. Defaults to the current year.",
    )


def annual_budget(args: AnnualBudgetInput, ctx: CallContext, session: Session) -> Any:
    creds = _creds(ctx, args.workspace_id, SCOPE_BUDGETS_READ)
    params = {"year": args.year} if args.year else None
    return apex_call(get_settings(), creds, "GET", "/api/budgets/annual", params=params)


class RecommendBudgetsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    lookback_months: int = Field(
        12, ge=3, le=24, description="Complete months of spending to learn from."
    )
    selected: list[int] | None = Field(
        None,
        max_length=50,
        description=(
            "Indexes (0-based, in the order returned) of the proposals the user picked. "
            "Everything Else is then sized for that set; omit when every proposal is applied."
        ),
    )


def recommend_budgets(args: RecommendBudgetsInput, ctx: CallContext, session: Session) -> Any:
    creds = _creds(ctx, args.workspace_id, SCOPE_BUDGETS_READ)
    return apex_call(
        get_settings(),
        creds,
        "GET",
        "/api/budgets/recommendations",
        params={
            "lookbackMonths": args.lookback_months,
            **(
                {"selected": ",".join(str(i) for i in args.selected)}
                if args.selected is not None
                else {}
            ),
        },
    )


class SaveEnvelopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    budget_line_id: str | None = Field(
        None,
        max_length=100,
        description="Envelope to edit (budgetLineId). Omit to create a new envelope.",
    )
    kind: Literal["CATEGORY", "RESIDUAL"] | None = Field(
        None, description="RESIDUAL is Everything Else (no categories). Default CATEGORY."
    )
    name: str | None = Field(None, max_length=120, description="Display name.")
    group: Group | None = Field(
        None,
        description=(
            "FIXED obligations, FLEXIBLE spending or SINKING funds. Presentation only: it "
            "never changes which envelope counts a transaction."
        ),
    )
    category_ids: list[str] | None = Field(
        None,
        max_length=50,
        description=(
            "Every category the envelope covers (each with its subcategories), primary first; "
            "ids from apex_transactions_find_categories. On an edit, omit to keep them."
        ),
    )
    monthly_allocation: float | None = Field(
        None, ge=0, description="Monthly allocation before rollover. Required to create."
    )
    rollover_enabled: bool | None = Field(
        None,
        description=(
            "Carry the balance to next month. Omitted on create: sinking funds on, others off."
        ),
    )
    rollover_resets_annually: bool | None = Field(
        None, description="Restart the carried balance each fiscal year."
    )
    alert_threshold_percent: int | None = Field(None, ge=1, le=100)
    description: str | None = Field(None, max_length=500)
    funding_target: float | None = Field(
        None, ge=0, description="Sinking funds: a balance to build up to."
    )
    effective_month: str | None = Field(
        None,
        pattern=MONTH,
        description=(
            "YYYY-MM the change applies from (default this month). Earlier months keep their "
            "configuration."
        ),
    )

    merge_budget_line_ids: list[str] | None = Field(
        None,
        max_length=20,
        description=(
            "Envelopes to merge into budget_line_id from effective_month: they end there and "
            "the balances they carry (saved or overspent) move into it, all at once. Apex "
            "refuses when the result does not roll over unless discard_merged_balances."
        ),
    )
    discard_merged_balances: bool | None = Field(
        None,
        description=(
            "Merge even though the result does not roll over, dropping the merged balances. "
            "Only when the user explicitly agreed to lose them."
        ),
    )

    @model_validator(mode="after")
    def _check(self) -> SaveEnvelopeInput:
        if self.merge_budget_line_ids and self.budget_line_id is None:
            raise ValueError("merge_budget_line_ids needs the budget_line_id that stays")
        if self.budget_line_id is None and self.monthly_allocation is None:
            raise ValueError("monthly_allocation is required to create an envelope")
        if self.kind == "RESIDUAL" and self.category_ids:
            raise ValueError("Everything Else (RESIDUAL) has no categories")
        if self.budget_line_id is None and self.kind != "RESIDUAL" and not self.category_ids:
            raise ValueError("category_ids are required to create an envelope")
        return self

    def apex_body(self) -> dict[str, Any]:
        mapping = {
            "budget_line_id": "id",
            "kind": "kind",
            "name": "name",
            "group": "group",
            "category_ids": "categoryIds",
            "monthly_allocation": "monthlyAllocation",
            "rollover_enabled": "rolloverEnabled",
            "rollover_resets_annually": "rolloverResetsAnnually",
            "alert_threshold_percent": "alertThresholdPercent",
            "description": "description",
            "funding_target": "fundingTarget",
            "effective_month": "effectiveMonth",
            "merge_budget_line_ids": "mergeBudgetLineIds",
            "discard_merged_balances": "discardMergedBalances",
        }
        return {
            apex: getattr(self, field)
            for field, apex in mapping.items()
            if getattr(self, field) is not None
        }


def save_envelope(args: SaveEnvelopeInput, ctx: CallContext, session: Session) -> Any:
    creds = _creds(ctx, args.workspace_id, SCOPE_BUDGETS_WRITE)
    return apex_call(get_settings(), creds, "PUT", "/api/budgets/lines", json=args.apex_body())


def _save_preview(args: SaveEnvelopeInput) -> str:
    what = f"envelope {args.budget_line_id}" if args.budget_line_id else "a new envelope"
    parts = []
    if args.name:
        parts.append(f"name '{args.name}'")
    if args.group:
        parts.append(f"group {args.group}")
    if args.monthly_allocation is not None:
        parts.append(f"{args.monthly_allocation:,.2f} a month")
    if args.category_ids:
        parts.append(f"{len(args.category_ids)} categories")
    if args.rollover_enabled is not None:
        parts.append("rollover on" if args.rollover_enabled else "rollover off")
    if args.merge_budget_line_ids:
        n = len(args.merge_budget_line_ids)
        parts.append(
            f"merging {n} envelope{'s' if n != 1 else ''} into it"
            + (
                " and dropping the balances they carry"
                if args.discard_merged_balances
                else " with the balances they carry"
            )
        )
    when = args.effective_month or "this month"
    verb = "Change" if args.budget_line_id else "Create"
    detail = f": {', '.join(parts)}" if parts else ""
    return f"{verb} {what} in Apex{detail}, from {when} on (earlier months unchanged)?"


class RemoveEnvelopeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    budget_line_id: str = Field(..., max_length=100, description="Envelope to remove.")
    effective_month: str | None = Field(
        None,
        pattern=MONTH,
        description=(
            "YYYY-MM from which it no longer applies (default this month; not in the future). "
            "Earlier months keep it."
        ),
    )


def remove_envelope(args: RemoveEnvelopeInput, ctx: CallContext, session: Session) -> Any:
    creds = _creds(ctx, args.workspace_id, SCOPE_BUDGETS_WRITE)
    params = {"effectiveMonth": args.effective_month} if args.effective_month else None
    return apex_call(
        get_settings(),
        creds,
        "DELETE",
        f"/api/budgets/lines/{args.budget_line_id}",
        params=params,
    )


def _remove_preview(args: RemoveEnvelopeInput) -> str:
    when = args.effective_month or "this month"
    return (
        f"Remove envelope {args.budget_line_id} from the Apex budget from {when} on? Its "
        "categories go to Everything Else; earlier months keep it."
    )


def register(registry) -> None:
    """Register the Apex budget tools."""
    common = {
        # Same upstream as the spending tools, so they share their workspace checks.
        "provider": TRANSACTIONS_PROVIDER,
        "required_capability": CAP_BUDGETS,
    }
    registry.add(
        ToolSpec(
            name="apex_budgets_summarize",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Get one month's budget (default: this month), organised as envelopes in "
                "groups: FIXED obligations, FLEXIBLE spending, SINKING funds (null = not "
                "grouped yet). Totals keep the monthly allocation (totalAllocated) apart from "
                "balances carried in (totalRollover); totalPlanned = both. groups gives each "
                "group's allocation, rollover, spent, remaining and variance; "
                "unbudgetedCategories lists spending no envelope counts (recurring/significant "
                "flags) and uncategorizedCount what has no category; planning compares the "
                "allocations with reliable income when there is any (null otherwise). Each "
                "envelope (lines) has its limit (monthly allocation), planned, spent, "
                "remaining, status, categories, categoryBreakdown and rollover (amount "
                "carried in; null when off). Sinking fund balances are budget, not cash in "
                "an account. With budget_line_id, returns that envelope month by month "
                "instead. Apex computes every amount; report them as returned. Budgets exist "
                "in PERSONAL workspaces."
            ),
            input_model=SummarizeBudgetsInput,
            handler=summarize_budgets,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_budgets_annual",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Get how the household did against its budget over a calendar year (default: "
                "this year): whether it is over or under, which envelopes are responsible and "
                "how monthly surpluses made up for deficits. state is COMPLETE, YEAR_TO_DATE or "
                "PLANNED. Budget performance covers the budgeted envelopes only: Family Support "
                "is tracked spending, left out of the allocation, the actual and the variance, "
                "and reported in familySupport (never call it an overspend); totalSpendingToDate "
                "is everything spent, Family Support included. annualAllocation is the sum of "
                "each month's own allocation (never today's amount times twelve, never "
                "rollover); allocationToDate and actualToDate cover the months reported "
                "(reportingThrough, the month in progress counted in full) and only months that "
                "had a budget (spending before any budget existed is in spendingBeforeBudget, "
                "not compared). variance = allocationToDate - actualToDate (positive = under "
                "budget), utilization is actual as a percent of allocationToDate. In a "
                "YEAR_TO_DATE year compare actual with allocationToDate, never with "
                "annualAllocation, and say which one you used. completedVariance is the same "
                "without the month in progress, whose provisional figures are in "
                "inProgressMonth: say so when the two differ. months gives each month's "
                "allocated, actual, familySupport, variance and cumulativeVariance (a deficit "
                "one month can be recovered later). groups lists FIXED, FAMILY_SUPPORT, "
                "FLEXIBLE, SINKING and EVERYTHING_ELSE; envelopes give each envelope's "
                "allocation, actual, variance, utilization, openingBalance and endingBalance "
                "(the rollover ledger's balance at the last reported month, null when rollover "
                "is off; balances are read, never added across months) and status (TRACKED for "
                "Family Support); parentRollups combine budgeted envelopes of one group that "
                "share a top-level category (for example Food & Dining); priorYear is last "
                "year's same months, for comparisons; projection is a rough pace-based year-end "
                "guess when the server sends one. Apex computes every amount and excludes "
                "transfers, investments and excluded transactions; report them as returned. "
                "Budgets exist in PERSONAL workspaces."
            ),
            input_model=AnnualBudgetInput,
            handler=annual_budget,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_budgets_recommend",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Propose budget envelopes from the last months of spending: a manageable set "
                "(about 8-15) grouped as FIXED, FLEXIBLE or SINKING, each with categories, a "
                "monthly allocation, an action (CREATE, UPDATE, MERGE or KEEP against the "
                "current envelopes), the spending stats behind it and a rationale; its current "
                "and proposed rollover policy (sinking funds continuous, fixed and flexible "
                "off; a change applies only if the user accepts it); for MERGE the balance the "
                "merged envelopes carry and whether the proposal would drop it "
                "(balanceConflict); plus what to leave in Everything Else. Nothing is saved: "
                "present the proposals and save only the ones the user approves, one "
                "apex_budgets_save_envelope call each (for MERGE: budget_line_id = the first "
                "budgetLineId, merge_budget_line_ids = the others; never remove them one by one, "
                "which would lose their balances). Everything Else's amount assumes every "
                "proposal is applied: call again with selected = the approved indexes to size it "
                "for that set."
            ),
            input_model=RecommendBudgetsInput,
            handler=recommend_budgets,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_budgets_save_envelope",
            risk=RiskLevel.MUTATING,
            description=(
                "Create an envelope (no budget_line_id) or change one: name, group, categories, "
                "monthly allocation, rollover, alert threshold, description or sinking-fund "
                "target. On a change, omitted fields keep their values. Applies from "
                "effective_month (default this month); earlier months keep their numbers. A "
                "category can be on only one envelope at a time (Apex refuses a clash and "
                "names the envelope). Only for changes the user explicitly approved."
            ),
            input_model=SaveEnvelopeInput,
            handler=save_envelope,
            preview_builder=_save_preview,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_budgets_remove_envelope",
            risk=RiskLevel.MUTATING,
            description=(
                "Remove an envelope from effective_month on (default this month); its "
                "spending goes to Everything Else and earlier months keep it. Only when the "
                "user explicitly asked."
            ),
            input_model=RemoveEnvelopeInput,
            handler=remove_envelope,
            preview_builder=_remove_preview,
            **common,
        )
    )
