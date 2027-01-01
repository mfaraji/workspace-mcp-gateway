"""Apex expense edit (``apex_update_expense``): change an expense and/or attach its receipt.

Wraps Apex's ``PATCH /api/expenses`` (multipart; scope ``apex:expenses.write``). Apex finds
the target itself (an expense-inbox item by ``expense_id``, or a booked transaction by the
``transaction_id`` a transactions search returns, approved or not), checks it belongs to the
workspace, and applies the patch and the receipt in one write: both or neither. Approval and
review status never change, no expense is ever created, and a receipt is not scanned, so it
cannot overwrite amounts, categories or tax fields. A different receipt replaces the old one
(Apex keeps one receipt per transaction); the same file again is ``already_attached``.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_TRANSACTIONS,
    PROVIDER,
    SCOPE_EXPENSES_READ,
    SCOPE_EXPENSES_WRITE,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
    apex_upload,
    apex_user_credentials,
)
from gateway.providers.apex.expenses import InlineMime, decode_inline_receipt
from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.registry import ToolError
from gateway.storage.staged_files import take

# Tool field -> Apex patch key. Only these can change.
_PATCH_KEYS = {
    "merchant": "merchant",
    "description": "description",
    "notes": "notes",
    "category_id": "categoryId",
    "date": "date",
    "amount": "amount",
    "currency": "currency",
    "business_share_percent": "businessSharePercent",
    "gst_percent": "gstPercent",
}
# Fields that null clears; null on any other field is refused.
_NULLABLE = frozenset({"description", "notes", "category_id"})


class ExpensePatch(BaseModel):
    """Fields to change. Omitted = unchanged; null clears description, notes or category_id."""

    model_config = ConfigDict(extra="forbid")

    merchant: str | None = Field(None, min_length=1, max_length=200, description="Payee.")
    description: str | None = Field(
        None, max_length=1000, description="Free-text description; null clears it."
    )
    notes: str | None = Field(
        None,
        max_length=2000,
        description="Notes on the expense-inbox item (only expenses that have one); null clears.",
    )
    category_id: str | None = Field(
        None,
        description=(
            "Category id from apex_transactions_find_categories or "
            "apex_list_expense_categories; null clears it."
        ),
    )
    date: str | None = Field(
        None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="YYYY-MM-DD. Only for an expense not booked yet; a booked date is fixed.",
    )
    amount: float | None = Field(
        None,
        description=(
            "Amount as a positive number; the booked sign is kept (an expense stays money out)."
        ),
    )
    currency: str | None = Field(
        None,
        pattern=r"^[A-Za-z]{3}$",
        description=(
            "ISO code. Only for an expense not booked yet; a booked transaction is in its "
            "account's currency."
        ),
    )
    business_share_percent: float | None = Field(
        None, ge=0, le=100, description="Business share of the amount, 0-100."
    )
    gst_percent: float | None = Field(
        None, ge=0, le=100, description="GST/HST included in the amount, percent; 0 = none."
    )

    @model_validator(mode="after")
    def _nulls(self):
        bad = sorted(
            name
            for name in self.model_fields_set
            if getattr(self, name) is None and name not in _NULLABLE
        )
        if bad:
            raise ValueError(f"null is only allowed for {', '.join(sorted(_NULLABLE))}: {bad}")
        return self

    def apex_body(self) -> dict[str, Any]:
        return {_PATCH_KEYS[name]: getattr(self, name) for name in sorted(self.model_fields_set)}


class ReceiptFile(BaseModel):
    """The receipt: inline base64 (+ contentMimeType) or a file_ref."""

    model_config = ConfigDict(extra="forbid")

    fileName: str | None = Field(None, min_length=1, max_length=255, description="File name.")
    contentMimeType: InlineMime | None = Field(
        None, description="Required with base64Content: the file's MIME type."
    )
    base64Content: str | None = Field(
        None, description="The file, base64 encoded (max 10 MB decoded)."
    )
    file_ref: str | None = Field(
        None, description="A file_ref from an email attachment download, instead of base64Content."
    )

    @model_validator(mode="after")
    def _one_source(self):
        if bool(self.base64Content) == bool(self.file_ref):
            raise ValueError("send the receipt in exactly one of base64Content or file_ref")
        if self.base64Content and not self.contentMimeType:
            raise ValueError("contentMimeType is required with base64Content")
        return self


class UpdateExpenseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    expense_id: str | None = Field(
        None, description="Expense id (from creating the expense). Give this or transaction_id."
    )
    transaction_id: str | None = Field(
        None,
        description=(
            "Transaction id from apex_transactions_search (for a rental row, its "
            "transactionId), approved or not. Give this or expense_id."
        ),
    )
    patch: ExpensePatch | None = Field(None, description="Fields to change.")
    receipt: ReceiptFile | None = Field(None, description="Receipt file to attach.")
    only_if_missing: bool = Field(
        False,
        description=(
            "With receipt: never overwrite. If a different receipt is already attached, "
            "nothing is stored and receipt.status is kept_existing (with a patch too, the "
            "whole call is refused and nothing changes)."
        ),
    )

    @model_validator(mode="after")
    def _target_and_change(self):
        if bool(self.expense_id) == bool(self.transaction_id):
            raise ValueError("give exactly one of expense_id or transaction_id")
        if not (self.patch and self.patch.model_fields_set) and self.receipt is None:
            raise ValueError("send a non-empty patch, a receipt, or both")
        if self.only_if_missing and self.receipt is None:
            raise ValueError("only_if_missing needs a receipt")
        return self


def update_expense(args: UpdateExpenseInput, ctx: CallContext, session: Session) -> Any:
    staged = None
    if args.receipt is not None:
        r = args.receipt
        if r.file_ref:
            staged = take(session, ctx.user_id, r.file_ref)
        else:
            staged = decode_inline_receipt(r.base64Content or "", r.contentMimeType, r.fileName)
    settings = get_settings()
    creds = apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_EXPENSES_WRITE],
        workspace_id=args.workspace_id,
        capability=CAP_TRANSACTIONS,
    )
    fields = {
        "expenseId" if args.expense_id else "transactionId": (
            args.expense_id or args.transaction_id or ""
        )
    }
    patch = args.patch.apex_body() if args.patch else {}
    if patch:
        fields["patch"] = json.dumps(patch)
    if args.only_if_missing:
        fields["onlyIfMissing"] = "true"
    if staged is None:
        return apex_upload(settings, creds, "/api/expenses", fields=fields, method="PATCH")
    if staged.mime_type not in InlineMime.__args__:  # type: ignore[attr-defined]
        raise ToolError("invalid_input", f"Receipt type {staged.mime_type} is not supported.")
    return apex_upload(
        settings,
        creds,
        "/api/expenses",
        filename=staged.filename,
        mime_type=staged.mime_type,
        data=staged.data,
        fields=fields,
        method="PATCH",
    )


class ListUnbookedExpensesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str | None = Field(
        None,
        description=(
            "Only expenses filed for this workspace (from apex_list_workspaces). Omit for all."
        ),
    )


def list_unbooked_expenses(
    args: ListUnbookedExpensesInput, ctx: CallContext, session: Session
) -> Any:
    settings = get_settings()
    creds = apex_user_credentials(settings, ctx, scopes=[SCOPE_EXPENSES_READ])
    params = {"workspaceId": args.workspace_id} if args.workspace_id else None
    return apex_call(settings, creds, "GET", "/api/expense-inbox/unbooked", params=params)


class ListReviewInboxInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


def list_review_inbox(args: ListReviewInboxInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = apex_user_credentials(settings, ctx, scopes=[SCOPE_EXPENSES_READ])
    return apex_call(settings, creds, "GET", "/api/expense-inbox/review")


def _preview(args: UpdateExpenseInput) -> str:
    target = (
        f"expense {args.expense_id}" if args.expense_id else f"transaction {args.transaction_id}"
    )
    parts = []
    if args.patch and args.patch.model_fields_set:
        parts.append("change " + ", ".join(sorted(args.patch.model_fields_set)))
    if args.receipt is not None:
        parts.append(
            "attach the receipt only if it has none"
            if args.only_if_missing
            else "attach the receipt (replacing any other receipt on it)"
        )
    return f"In Apex, {' and '.join(parts)} on {target} (workspace {args.workspace_id})."


def register(registry) -> None:
    """Register ``apex_update_expense``."""
    registry.add(
        ToolSpec(
            name="apex_update_expense",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                "Edit one existing expense and/or attach its receipt. Target it by expense_id "
                "or by transaction_id from apex_transactions_search (works for approved "
                "transactions too). patch changes only the fields you pass: merchant, "
                "description, notes, category_id, date, amount, currency, "
                "business_share_percent, gst_percent (date and currency only before the "
                "expense is booked). receipt attaches a file without reading it, so amounts, "
                "category and tax stay as booked; a different file replaces the current "
                "receipt unless only_if_missing is set (then kept_existing: nothing is "
                "overwritten), the same file again is already_attached. Set only_if_missing "
                "when attaching in a batch. Patch and receipt apply "
                "together or not at all, review status never changes and nothing new is "
                "created. Returns expenseId, transactionId, changed (from/to) and receipt "
                "status. A booked transaction's amount stays in its account's currency: to "
                "file a foreign-currency invoice, attach it without changing the amount."
            ),
            input_model=UpdateExpenseInput,
            handler=update_expense,
            required_capability=CAP_TRANSACTIONS,
            preview_builder=_preview,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_list_review_inbox",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List the user's whole Apex review inbox, the same list as the Inbox page. "
                "The inbox belongs to the user, not to one workspace: no workspace_id is "
                "needed. Includes items already booked as a needs-review transaction "
                "(booked=true, with transactionId and workspaceId where it lives) and drafts "
                "with no transaction yet (booked=false, with missing). Each has id, merchant, "
                "amount, currency, date, categoryId, source, suggestedWorkspaceIds and "
                "receiptStatus (attached or missing). Use this first to answer what is in "
                "the inbox or which items lack a receipt. Use id as expense_id (unbooked) or "
                "transactionId as transaction_id (booked) with apex_update_expense, with the "
                "workspace_id from the row (or one of suggestedWorkspaceIds for a draft)."
            ),
            input_model=ListReviewInboxInput,
            handler=list_review_inbox,
            required_capability="receiptReview",
        )
    )
    registry.add(
        ToolSpec(
            name="apex_list_unbooked_expenses",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List expenses waiting in the user's Apex review inbox that are not booked "
                "yet, so apex_transactions_search cannot find them (usually a draft still "
                "missing its amount or date). Each has id, merchant, amount, currency, date, "
                "categoryId, receiptStatus (attached or missing) and missing (what it still "
                "needs). Booked expenses, approved or not, are found with "
                "apex_transactions_search instead. Use the id as expense_id with "
                "apex_update_expense."
            ),
            input_model=ListUnbookedExpensesInput,
            handler=list_unbooked_expenses,
            required_capability="receiptReview",
        )
    )
