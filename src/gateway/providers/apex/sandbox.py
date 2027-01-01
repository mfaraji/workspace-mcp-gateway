"""Simulated investment accounts for an automation client: the twelve ``aim_*`` tools.

Apex owns the contract (``docs/project-plan/ai-investment/contracts/v1`` in the apex repo) and
decides everything: whose account it is, whether this client holds an open grant on it, limits and
prices. The gateway only checks the shape, mints a token for the one scope a tool needs and passes
the answer on unchanged, refusals included, so the client can act on their code. No tool can reach a
real account.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, create_model, model_serializer
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import ApexUpstream, apex_answer, apex_user_credentials
from gateway.providers.base import CallContext, RiskLevel, ToolSpec

PROVIDER = "apex_sandbox"
CAP_SANDBOX = "sandboxInvesting"
SCOPE_READ = "apex:sandbox.read"
SCOPE_TRADE = "apex:sandbox.trade"
APEX_SANDBOX_UPSTREAM = ApexUpstream(upstream_provider=PROVIDER, display_name="Apex Sandbox")


class Wire(BaseModel):
    """Sent to Apex as given: an optional field that is unset or null is left out."""

    model_config = ConfigDict(extra="forbid")

    @model_serializer(mode="wrap")
    def _without_empty(self, handler):
        required = {n for n, f in type(self).model_fields.items() if f.is_required()}
        return {k: v for k, v in handler(self).items() if v is not None or k in required}


# Ids travel in the path of a request, so nothing that could change the path is accepted.
PathId = Annotated[str, Field(pattern=r"^\w[\w:-]{0,199}$")]
Ref = Annotated[str, Field(min_length=1, max_length=200)]
Text = Annotated[str, Field(min_length=1, max_length=4000)]
ShortId = Annotated[str, Field(min_length=1, max_length=64)]
Amount = Annotated[
    str,
    Field(
        pattern=r"^\d{1,15}(\.\d{1,8})?$",
        description="A decimal written as text, above zero, such as '12.50'.",
    ),
]
Key = Annotated[
    str,
    Field(
        pattern=r"^[\w./:-]{8,200}$",
        description="Your own unique key for this request. Repeat it only to retry it.",
    ),
]
Cursor = Annotated[
    str, Field(pattern=r"^\d{1,18}$", description="next_cursor of the previous page.")
]
DateTime = Annotated[str, Field(json_schema_extra={"format": "date-time"})]
Currency = Literal["CAD", "USD"]


class Exits(Wire):
    stop_price: Amount
    take_profit_price: Amount | None = None


class OrderIntent(Wire):
    kind: Literal["ORDER"]
    instrument_id: ShortId
    side: Literal["BUY", "SELL"]
    order_type: Literal["MARKET", "LIMIT", "STOP_LOSS", "TAKE_PROFIT"]
    quantity: Amount
    currency: Currency | None = None
    limit_price: Amount | None = None
    trigger_price: Amount | None = None
    time_in_force: Literal["DAY", "GTC"] = "DAY"
    exits: Exits | None = Field(None, description="Protective stop and target of a buy.")


# ``from`` is a Python keyword, hence the functional form.
FxIntent = create_model(
    "FxIntent",
    __base__=Wire,
    **{
        "kind": (Literal["FX"], ...),
        "from": (Currency, ...),
        "to": (Currency, ...),
        "source_amount": (Amount, ...),
    },
)


class CancelIntent(Wire):
    kind: Literal["CANCEL"]
    order_id: ShortId


class ReplaceExitsIntent(Wire):
    kind: Literal["REPLACE_EXITS"]
    exit_group_id: ShortId
    stop_price: Amount | None = None
    take_profit_price: Amount | None = None


Intent = OrderIntent | FxIntent | CancelIntent | ReplaceExitsIntent


class Versions(Wire):
    account: Ref
    profile: Ref
    policy: Ref
    batch: Ref


class ProposalRef(Wire):
    id: Ref
    version: Ref


class Decision(Wire):
    item_id: Ref
    revision: int = Field(ge=1, le=1000)
    origin: Literal["GENERATED", "INDEPENDENT", "REBALANCE", "PORTFOLIO"]
    action: Literal[
        "ACCEPT", "MODIFY", "REJECT", "DEFER", "BUY", "SELL", "HOLD", "REBALANCE", "FX",
        "KEEP_CASH", "CANCEL", "ADJUST_EXIT",
    ]  # fmt: skip
    instrument_id: Ref | None
    proposal_ref: ProposalRef | None
    thesis: Text
    rationale: Text
    evidence_refs: list[Ref] = Field(max_length=50)
    journal_refs: list[Ref] = Field(default_factory=list, max_length=50)
    alternatives: list[Text] = Field(max_length=20)
    risk_effect: Text
    policy_checks: list[Ref] = Field(default_factory=list, max_length=50)
    invalidation: Text
    next_review_at: DateTime | None
    model_version: Ref
    prompt_version: Ref
    supersedes_id: Ref | None = None
    parent_decision_id: Ref | None = None
    intent: Intent | None = Field(
        None, description="The exact order, conversion, cancellation or exit change it allows."
    )


class NoInput(Wire):
    pass


class AccountInput(Wire):
    account_id: PathId = Field(description="Sandbox account id from aim_accounts.")


class ReviewsInput(AccountInput):
    local_date: date = Field(description="Toronto calendar date, YYYY-MM-DD.")
    slot: Literal["AM", "PM"] = Field(description="AM is 10:00 and PM is 15:00, Toronto time.")


class ReviewInput(AccountInput):
    review_id: PathId = Field(description="Review id from aim_reviews.")


class OpportunitiesInput(ReviewInput):
    cursor: Cursor | None = None


class JournalInput(OpportunitiesInput):
    instrument_id: Ref | None = None
    since: DateTime | None = None


class DecideInput(ReviewInput):
    key: Key
    versions: Versions = Field(description="The versions aim_context returned.")
    decision: Decision


class PreviewInput(ReviewInput):
    decision_id: Ref
    versions: Versions = Field(description="The versions aim_context returned.")
    intent: Intent = Field(description="The same intent as in the decision.")


class SubmitInput(PreviewInput):
    preview_id: Ref
    key: Key


class StatusInput(AccountInput):
    key: Key | None = None
    order_id: Ref | None = None


class FinishInput(ReviewInput):
    key: Key
    status: Literal["COMPLETED", "PARTIAL", "BLOCKED"]
    decision_ids: list[Ref] = Field(max_length=200)
    reason_codes: list[Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{1,63}$")]] = Field(
        default_factory=list, max_length=20
    )


class PerformanceInput(AccountInput):
    period: Literal["DAILY", "WEEKLY", "MONTHLY"]
    end_date: date


class ReportInput(AccountInput):
    snapshot_id: Ref
    key: Key
    narrative: str = Field(min_length=1, max_length=20000)
    evidence_refs: list[Ref] = Field(max_length=50)


def refusal_code(result: object) -> str | None:
    """The contract error code of a refusal, for the audit record."""
    error = result.get("error") if isinstance(result, dict) else None
    return str(error.get("code"))[:40] if isinstance(error, dict) else None


def _handler(method: str, path: str):
    """A call of ``path`` under /api/aim/accounts; inputs not in the path are the query or body."""

    def call(args: BaseModel, ctx: CallContext, _session: Session) -> Any:
        settings = get_settings()
        values = args.model_dump(mode="json", exclude_unset=True)
        names = [part[1:-1] for part in path.split("/") if part.startswith("{")]
        url = path.format(**{n: quote(values.pop(n), safe="") for n in names})
        scope = SCOPE_READ if method == "GET" else SCOPE_TRADE
        creds = apex_user_credentials(settings, ctx, scopes=[scope])
        given = {"params": values} if method == "GET" else {"json": values}
        return apex_answer(settings, creds, method, f"/api/aim/accounts{url}", **given)

    return call


_REVIEW = "/{account_id}/reviews/{review_id}"
_TOOLS: list[tuple[str, type[BaseModel], str, str, str]] = [
    ("aim_accounts", NoInput, "GET", "",
     "List the simulated investment accounts this application may use and its permission on each."),
    ("aim_reviews", ReviewsInput, "GET", "/{account_id}/reviews",
     "Find the review of one account for a date and slot, with its state, deadline and ids. "
     "PENDING means the ideas are not sealed yet: ask again. Every answer may instead carry "
     "error{code,retryable,details}."),
    ("aim_context", ReviewInput, "GET", _REVIEW + "/context",
     "Read what a review decides on: cash, holdings, orders, limits, prices and the versions that "
     "every decision must repeat."),
    ("aim_opportunities", OpportunitiesInput, "GET", _REVIEW + "/opportunities",
     "List the investment ideas sealed for this review, a page at a time."),
    ("aim_journal", JournalInput, "GET", _REVIEW + "/journal",
     "Read earlier decisions of this account and what became of them, a page at a time."),
    ("aim_decide", DecideInput, "POST", "/{account_id}/decisions",
     "Record one decision of a review in the account's permanent journal. It places nothing. A "
     "decision that moves something carries the exact intent it allows."),
    ("aim_preview", PreviewInput, "POST", "/{account_id}/previews",
     "Check a recorded decision's intent against prices, cash and limits. Answers accepted true or "
     "false with the rule that failed. Places nothing."),
    ("aim_submit", SubmitInput, "POST", "/{account_id}/submissions",
     "Carry out an accepted preview in the simulated account: a simulated order, conversion, "
     "cancellation or change of a stop. After a timeout ask aim_status with the key."),
    ("aim_status", StatusInput, "GET", "/{account_id}/status",
     "Find out what became of a request, by its key, or of an order, by order_id. Give one."),
    ("aim_finish", FinishInput, "POST", "/{account_id}/finishes",
     "Close a review once, naming its decisions. Nothing can be submitted in it afterwards."),
    ("aim_performance", PerformanceInput, "GET", "/{account_id}/performance",
     "Read the account's performance snapshot for a day, week or month ending on a date."),
    ("aim_report", ReportInput, "POST", "/{account_id}/reports",
     "Save your written explanation of one performance snapshot."),
]  # fmt: skip


def register(registry) -> None:
    """Register the sandbox tools. Writes touch simulated accounts only, so they default to LOW."""
    for name, model, method, path, description in _TOOLS:
        writes = method == "POST"
        registry.add(
            ToolSpec(
                name=name,
                provider=PROVIDER,
                risk=RiskLevel.MUTATING if writes else RiskLevel.READ,
                description=f"{description} Simulated money only.",
                input_model=model,
                handler=_handler(method, path),
                requires_confirmation=False if writes else None,
                preview_builder=(lambda _args, name=name: f"Run {name} on a simulated account")
                if writes
                else None,
                required_capability=CAP_SANDBOX,
                result_error=refusal_code,
            )
        )
