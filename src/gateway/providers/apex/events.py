"""What happened in Apex that the user may want to act on: overdue invoices, overspent envelopes.

One read-only tool that looks through every workspace of the user. Its ``_meta["dana/events"]``
tells a client such as Dana which kinds of event there are, so that it can ask for them regularly;
the contract is in Dana's ``docs/dana/events.md``. Apex decides what is overdue
(``GET /api/invoices/overdue``) and what is over budget (``GET /api/budgets/summary``).

An event's id is the same as long as it is the same event: an invoice, or an envelope in a month.
``complete`` is false when a workspace could not be read, so its events are not taken for settled.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.auth import NoInput
from gateway.providers.apex.client import (
    CAP_BUDGETS,
    SCOPE_BUDGETS_READ,
    SCOPE_INVOICING_READ,
    apex_call,
    apex_credentials,
    user_workspaces,
    workspace_has,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec

PROVIDER = "apex"
EVERY = 3600  # seconds
KINDS = [
    {"kind": "overdue_invoice", "name": {"en": "Overdue invoice", "fa": "صورت‌حساب پرداخت‌نشده"}},
    {"kind": "over_budget", "name": {"en": "Spending over budget", "fa": "خرج بیشتر از بودجه"}},
]
_FA = str.maketrans("0123456789,.", "۰۱۲۳۴۵۶۷۸۹٬٫")


def _money(amount: float, currency: str) -> tuple[str, str]:
    text = f"{amount:,.2f}"
    return f"{text} {currency}", f"\u2068{text.translate(_FA)} {currency}\u2069"


def _invoices(answer: dict) -> list[dict[str, Any]]:
    events = []
    for row in answer["invoices"]:
        en, fa = _money(row["amountDue"], row["currency"])
        events.append(
            {
                "id": f"invoice:{row['invoiceId']}",
                "kind": "overdue_invoice",
                "title": f"{row['client']['name']}, {row['number']}",
                "reason": {"en": f"{en} not paid", "fa": f"{fa} پرداخت نشده"},
                "due": row["dueDate"],
            }
        )
    return events


def _budgets(answer: dict) -> list[dict[str, Any]]:
    events = []
    for line in answer["lines"]:
        if line.get("status") != "OVER_BUDGET" or not line.get("budgetLineId"):
            continue
        name = line.get("name") or (line.get("category") or {}).get("name")
        if not name:
            continue
        en, fa = _money(abs(line["remaining"]), answer["currency"])
        events.append(
            {
                "id": f"budget:{line['budgetLineId']}:{answer['month']}",
                "kind": "over_budget",
                "title": name,
                "reason": {
                    "en": f"{en} over this month's budget",
                    "fa": f"{fa} بیشتر از بودجهٔ این ماه",
                },
            }
        )
    return events


SOURCES = (
    ("invoicing", SCOPE_INVOICING_READ, "/api/invoices/overdue", _invoices),
    (CAP_BUDGETS, SCOPE_BUDGETS_READ, "/api/budgets/summary", _budgets),
)


def list_events(_args: NoInput, ctx: CallContext, session: Session) -> dict[str, Any]:
    from gateway.providers.registry import ToolError

    settings = get_settings()
    workspaces = user_workspaces(settings, ctx.clerk_subject, ctx.oauth_client_id)
    if workspaces is None:
        raise ToolError("forbidden", "Apex does not recognize your account or is unreachable")
    events: list[dict[str, Any]] = []
    complete, tried, failure = True, 0, None
    for workspace in workspaces:
        for capability, scope, path, read in SOURCES:
            if not workspace_has(workspace, capability):
                continue
            tried += 1
            try:
                creds = apex_credentials(
                    settings,
                    ctx,
                    scopes=[scope],
                    workspace_id=workspace["id"],
                    capability=capability,
                )
                answer = apex_call(settings, creds, "GET", path)
                events += read(answer)
                complete = complete and not answer.get("truncated")
            except ToolError as exc:
                complete, failure = False, exc
                tried -= 1
    if failure is not None and tried == 0:
        raise failure  # nothing at all could be read
    return {"events": events, "complete": complete}


def register(registry) -> None:
    """Register the Apex events tool with the tool registry."""
    registry.add(
        ToolSpec(
            name="apex_list_events",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            description=(
                "What in Apex needs attention now, across all of the user's workspaces: client "
                "invoices past their due date with something still owed, and budget envelopes "
                "spent beyond this month's budget. Each event has an id, kind, title, reason and, "
                "for invoices, the due date. 'complete' is false when a workspace could not be "
                "read. Changes nothing."
            ),
            input_model=NoInput,
            handler=list_events,
            read_only_hint=True,
            extra_meta={"dana/events": {"every": EVERY, "kinds": KINDS}},
        )
    )
