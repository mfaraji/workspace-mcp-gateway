"""Apex transaction edits: list the workspace's accounts, add a transaction, edit one.

These wrap Apex's agent transaction routes (``GET /api/transactions/accounts``,
``POST /api/transactions/agent``, ``PATCH /api/transactions/{id}``). Create and update are separate
tools on purpose: transactions have no natural key, so an upsert would turn a wrong id into a
silent duplicate. Apex runs the same create/update the app uses (account and category
ownership, the duplicate check, rental and amount rules) and only reaches the workspace's own
accounts.

A created transaction lands in the user's Apex review inbox (needs review) until approved,
so create is LOW. Update changes booked data (and, with ``apply_to_merchant``, every
transaction from that merchant), so it asks first (MEDIUM) unless the user lowers it.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_TRANSACTIONS,
    SCOPE_TRANSACTIONS_READ,
    SCOPE_TRANSACTIONS_WRITE,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec

ReviewStatus = Literal["APPROVED", "NEEDS_REVIEW"]
PaymentType = Literal["DIRECT", "REIMBURSABLE", "REIMBURSED"]

_AMOUNT_HELP = (
    "Signed like the bank shows it: purchases and money out are negative, money in is "
    "positive. In the account's own currency."
)
_CATEGORY_HELP = "Category id from apex_transactions_find_categories."
_PROPERTY_HELP = "Rental property id from apex_transactions_list_properties."


class _WorkspaceInput(BaseModel):
    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


class ListAccountsInput(_WorkspaceInput):
    pass


class _TransactionFields(BaseModel):
    """Optional fields shared by create and update. Omitted (or null) = not set/unchanged."""

    category_id: str | None = Field(None, description=_CATEGORY_HELP)
    description: str | None = Field(None, max_length=1000, description="Free-text note.")
    tags: list[str] | None = Field(
        None, max_length=20, description="Replaces the transaction's tags; [] clears them."
    )
    is_pending: bool | None = Field(None, description="Still pending at the bank.")
    exclude_from_budget: bool | None = Field(
        None, description="Leave this transaction out of budgets and spending totals."
    )
    property_id: str | None = Field(None, description=_PROPERTY_HELP)
    business_share_percent: float | None = Field(
        None, ge=0, le=100, description="Business share, 0-100 (business workspaces)."
    )
    includes_gst: bool | None = Field(None, description="The amount includes GST/HST.")
    gst_percent: float | None = Field(
        None, ge=0, le=100, description="GST/HST rate included in the amount, e.g. 13."
    )
    payment_type: PaymentType | None = Field(
        None,
        description=(
            "Business expenses: DIRECT (paid by the business), REIMBURSABLE (paid "
            "personally, to be repaid) or REIMBURSED."
        ),
    )


class CreateTransactionInput(_WorkspaceInput, _TransactionFields):
    account_id: str = Field(..., description="Account id from apex_transactions_list_accounts.")
    date: str = Field(..., pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD.")
    amount: float = Field(..., description=_AMOUNT_HELP)
    merchant: str = Field(
        ..., min_length=1, max_length=200, description="Payee, as it should appear."
    )


class UpdateTransactionInput(_WorkspaceInput, _TransactionFields):
    transaction_id: str = Field(..., description="Transaction id from apex_transactions_search.")
    merchant: str | None = Field(None, min_length=1, max_length=200, description="New payee.")
    amount: float | None = Field(
        None,
        description=(
            f"New amount. {_AMOUNT_HELP} Refused while the transaction has rental "
            "allocations or reimbursements."
        ),
    )
    review_status: ReviewStatus | None = Field(
        None, description="APPROVED, or NEEDS_REVIEW to send it back to the review inbox."
    )
    apply_to_merchant: bool = Field(
        False,
        description=(
            "With category_id: also recategorise every other transaction from the same "
            "merchant in this workspace and remember it as a rule for future imports."
        ),
    )


# Tool field -> Apex body key. Order is kept in the request.
_SHARED_FIELDS = {
    "category_id": "categoryId",
    "description": "description",
    "tags": "tags",
    "is_pending": "isPending",
    "exclude_from_budget": "excludeFromBudget",
    "property_id": "assetId",
    "business_share_percent": "businessSharePercent",
    "includes_gst": "includesGst",
    "gst_percent": "gstPercent",
    "payment_type": "paymentType",
}
_UPDATE_FIELDS = {
    **_SHARED_FIELDS,
    "merchant": "merchant",
    "amount": "amount",
    "review_status": "reviewStatus",
}


def _body(args: BaseModel, fields: dict[str, str]) -> dict[str, Any]:
    """Apex body from the set fields only (an empty tags list is a real value)."""
    body: dict[str, Any] = {}
    for name, key in fields.items():
        value = getattr(args, name)
        if value is not None:
            body[key] = value
    return body


def _creds(ctx: CallContext, workspace_id: str, scope: str):
    return apex_credentials(
        get_settings(),
        ctx,
        scopes=[scope],
        workspace_id=workspace_id,
        capability=CAP_TRANSACTIONS,
    )


def list_accounts(args: ListAccountsInput, ctx: CallContext, session: Session) -> Any:
    creds = _creds(ctx, args.workspace_id, SCOPE_TRANSACTIONS_READ)
    return apex_call(get_settings(), creds, "GET", "/api/transactions/accounts")


def create_transaction(args: CreateTransactionInput, ctx: CallContext, session: Session) -> Any:
    from gateway.providers.registry import ToolError

    if args.amount == 0:
        raise ToolError("invalid_input", "amount must not be 0.")
    body = {
        "accountId": args.account_id,
        "date": args.date,
        "amount": args.amount,
        "merchant": args.merchant,
        **_body(args, _SHARED_FIELDS),
    }
    creds = _creds(ctx, args.workspace_id, SCOPE_TRANSACTIONS_WRITE)
    try:
        return apex_call(get_settings(), creds, "POST", "/api/transactions/agent", json=body)
    except ToolError as exc:
        # Apex refuses a same account/day/amount/merchant repeat with 409.
        if "(409)" in str(exc):
            raise ToolError(
                "duplicate",
                "A transaction with the same account, date, amount and merchant already "
                "exists; nothing was created.",
            ) from exc
        raise


def update_transaction(args: UpdateTransactionInput, ctx: CallContext, session: Session) -> Any:
    from gateway.providers.registry import ToolError

    body = _body(args, _UPDATE_FIELDS)
    if not body:
        raise ToolError("invalid_input", "Give at least one field to change.")
    if args.apply_to_merchant:
        if args.category_id is None:
            raise ToolError("invalid_input", "apply_to_merchant needs a category_id.")
        body["applyToMerchant"] = True
    if args.amount == 0:
        raise ToolError("invalid_input", "amount must not be 0.")
    creds = _creds(ctx, args.workspace_id, SCOPE_TRANSACTIONS_WRITE)
    return apex_call(
        get_settings(),
        creds,
        "PATCH",
        f"/api/transactions/{args.transaction_id}",
        json=body,
    )


def _changed_fields(args: UpdateTransactionInput) -> list[str]:
    return [name for name in _UPDATE_FIELDS if getattr(args, name) is not None]


def _create_preview(args: CreateTransactionInput) -> str:
    return (
        f"Add a transaction '{args.merchant}' {args.amount:g} on {args.date} to your Apex "
        "review inbox."
    )


def _update_preview(args: UpdateTransactionInput) -> str:
    fields = ", ".join(f.replace("_", " ") for f in _changed_fields(args)) or "nothing"
    text = f"Change {fields} on Apex transaction '{args.transaction_id}'."
    if args.apply_to_merchant:
        text += (
            " Also recategorise every other transaction from the same merchant and save a "
            "rule for future imports."
        )
    return text


def register(registry) -> None:
    """Register the Apex transaction edit tools."""
    registry.add(
        ToolSpec(
            name="apex_transactions_list_accounts",
            provider=TRANSACTIONS_PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List the workspace's own accounts (id, name, bank as financialInstitution, "
                "registration, subtype, currency); no account numbers or balances. Use the id "
                "as account_id when adding a transaction or as account_ids to filter."
            ),
            input_model=ListAccountsInput,
            handler=list_accounts,
            required_capability=CAP_TRANSACTIONS,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_transactions_create",
            provider=TRANSACTIONS_PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                "Add one transaction by hand to one of the workspace's accounts (a cash "
                "purchase, a missing bank row). It lands in the user's Apex review inbox as "
                "needs review until they approve it. account_id comes from "
                "apex_transactions_list_accounts; amount is signed (purchases negative). The "
                "same account, date, amount and merchant as an existing transaction is "
                "refused with error duplicate and nothing is created: tell the user, do not "
                "retry with changed details. Returns the new id, which "
                "apex_transactions_update can change."
            ),
            input_model=CreateTransactionInput,
            handler=create_transaction,
            required_capability=CAP_TRANSACTIONS,
            preview_builder=_create_preview,
            requires_confirmation=False,
            related_tools=(
                (
                    "apex_create_expense",
                    "For a receipt or an expense to file, prefer apex_create_expense.",
                ),
            ),
        )
    )
    registry.add(
        ToolSpec(
            name="apex_transactions_update",
            provider=TRANSACTIONS_PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                "Edit one existing transaction (its id from apex_transactions_search): "
                "category, merchant, description, amount, tags, pending, excluded from "
                "budget, review status, rental property, business share, GST and payment "
                "type. Only the fields you pass change; omitted fields stay as they are. "
                "category_id comes from apex_transactions_find_categories. Set "
                "apply_to_merchant with category_id to recategorise every transaction from "
                "that merchant and remember it for future imports. Returns what changed "
                "(from/to). Receipts cannot be attached here."
            ),
            input_model=UpdateTransactionInput,
            handler=update_transaction,
            required_capability=CAP_TRANSACTIONS,
            preview_builder=_update_preview,
            related_tools=(
                (
                    "apex_upload_expense_receipt",
                    "Attach a receipt with apex_upload_expense_receipt.",
                ),
            ),
        )
    )
