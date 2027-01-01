"""Apex expense tools: categories, agent-created expenses and receipt upload.

Receipts arrive inline (``base64Content``), as a ``file_ref`` staged by another tool, or
through the two-step same-origin upload in ``receipt_uploads`` for files over ~100 KB.

Expenses created here land in the user's Apex review inbox, which belongs to no
workspace; the user picks the workspace when reviewing. Credentials are user-level
(no ``wid``); see :func:`gateway.providers.apex.client.apex_user_credentials`.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Any, Literal
from urllib.parse import quote

from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    PROVIDER,
    SCOPE_EXPENSES_READ,
    SCOPE_EXPENSES_WRITE,
    apex_call,
    apex_credentials,
    apex_upload,
    apex_user_credentials,
)
from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.registry import ToolError
from gateway.storage.staged_files import MAX_FILE_BYTES, StagedContent, take

_FILE_REFERENCES = (
    "FILE REFERENCES: to upload a file you can read here, don't type its base64; set "
    "base64Content to a file reference, sha256:<64 lowercase hex>:<its absolute path>. "
    "The app fills in the file's content when the call runs. If your app does not fill in "
    "file references, put the file's base64 itself in base64Content. "
)
InlineMime = Literal["application/pdf", "image/jpeg", "image/png", "image/webp", "image/heic"]
_INLINE_MIMES = frozenset(InlineMime.__args__)  # type: ignore[attr-defined]
# base64 inflates by 4/3; allow the padding and a little slack before decoding anything.
_MAX_INLINE_CHARS = (MAX_FILE_BYTES + 2) // 3 * 4 + 4
# A file reference (see _FILE_REFERENCES) that the client app did not replace with content.
_UNRESOLVED_REF = re.compile(r"^sha256:[0-9a-f]{64}:")
_DATA_URL = re.compile(r"^data:[^,;]*(;[^,;]*)*;base64,", re.IGNORECASE)
_WHITESPACE = re.compile(r"\s+")


class _InlineReceipt(BaseModel):
    """Optional inline file, same parameter names as Google Drive's create_file."""

    base64Content: str | None = Field(
        None,
        description=(
            "The receipt file, base64 encoded (max 10 MB decoded). Requires contentMimeType."
        ),
    )
    contentMimeType: InlineMime | None = Field(
        None, description="Required with base64Content: the file's MIME type."
    )
    fileName: str | None = Field(None, min_length=1, max_length=255, description="File name.")

    @model_validator(mode="after")
    def _inline_complete(self):
        if self.base64Content is not None and not self.contentMimeType:
            raise ValueError("contentMimeType is required when base64Content is set")
        return self


def decode_inline_receipt(
    base64_content: str, mime: str | None, file_name: str | None
) -> StagedContent:
    """Decode and check an inline receipt; raises ``ToolError`` with a clear message."""
    if mime not in _INLINE_MIMES:
        raise ToolError(
            "invalid_input",
            "contentMimeType must be one of: " + ", ".join(sorted(_INLINE_MIMES)) + ".",
        )
    text = base64_content.strip()
    if _UNRESOLVED_REF.match(text):
        raise ToolError(
            "invalid_input",
            "base64Content holds a file reference that your app did not replace with the "
            "file's content, so no file was sent. Read the file and send its bytes base64 "
            "encoded in base64Content.",
        )
    # Tolerate what agents commonly send: a data: URL prefix, line breaks, the URL-safe
    # alphabet and missing padding. Anything else is rejected rather than guessed at.
    text = _WHITESPACE.sub("", _DATA_URL.sub("", text, count=1))
    if len(text) > _MAX_INLINE_CHARS:
        raise ToolError("too_large", "File exceeds the 10 MB limit.")
    text = text.replace("-", "+").replace("_", "/")
    text += "=" * (-len(text) % 4)
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise ToolError(
            "invalid_input",
            "base64Content is not valid base64. Send the whole file's bytes base64 encoded "
            "(a data: prefix and line breaks are fine); not a path, URL or text.",
        ) from None
    if not data:
        raise ToolError("invalid_input", "base64Content decodes to an empty file.")
    if len(data) > MAX_FILE_BYTES:
        raise ToolError("too_large", "File exceeds the 10 MB limit.")
    return StagedContent(file_name or "receipt", mime, data, hashlib.sha256(data).hexdigest())


class ListExpenseCategoriesInput(BaseModel):
    kind: Literal["all", "business", "rental"] = Field(
        "all", description="all categories, tax-deductible business ones, or the rental tree."
    )


class CreateExpenseInput(_InlineReceipt):
    merchant: str | None = Field(None, min_length=1, max_length=200)
    amount: float | None = Field(None, gt=0, description="Total amount paid, positive.")
    date: str | None = Field(
        None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="Purchase date, YYYY-MM-DD."
    )
    currency: str | None = Field(
        None, min_length=3, max_length=3, description="ISO code, e.g. CAD."
    )
    category_id: str | None = Field(None, description="From apex_list_expense_categories.")
    description: str | None = Field(None, max_length=500)
    notes: str | None = Field(None, max_length=2000)
    is_business: bool | None = Field(None, description="Hint that this is a business expense.")
    business_share_percent: float | None = Field(
        None,
        ge=0,
        le=100,
        description=(
            "Optional. Percent of the expense that is business (0-100). Defaults to 100. "
            "Applies to business workspaces."
        ),
    )
    gst_percent: float | None = Field(
        None,
        ge=0,
        le=100,
        description=(
            "Optional. GST/HST rate already included in the amount, in percent. Defaults to 13 "
            "(HST, included). Pass 0 when the expense has no GST/HST."
        ),
    )
    workspace_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Required. Apex workspace this expense is for (from apex_list_workspaces; needs "
            "receipt review, i.e. a business or rental workspace). The attached receipt is "
            "scanned and categorized against that workspace's categories and the workspace "
            "is pre-selected at review."
        ),
    )
    also_workspace_ids: list[str] = Field(
        default_factory=list,
        max_length=5,
        description=(
            "Other workspaces (from apex_list_workspaces, receipt review) the same expense also "
            "belongs to, e.g. a business workspace for a rental expense. The expense is booked "
            "once (in the rental workspace when one is involved) and linked to these."
        ),
    )
    receipt_file_ref: str | None = Field(
        None,
        description=(
            "file_ref from an email attachment download, to attach as receipt. Otherwise "
            "send base64Content."
        ),
    )

    @model_validator(mode="after")
    def _details_or_receipt(self):
        missing = [n for n in ("merchant", "amount", "date") if getattr(self, n) is None]
        if missing and not (self.receipt_file_ref or self.base64Content):
            raise ValueError(
                f"{', '.join(missing)} required unless receipt_file_ref or base64Content is given "
                "(Apex scans the receipt to fill them in)"
            )
        return self


class UploadExpenseReceiptInput(_InlineReceipt):
    expense_id: str = Field(
        ..., min_length=1, max_length=128, description="From apex_create_expense."
    )
    workspace_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Required. Apex workspace the expense is for (from apex_list_workspaces; needs "
            "receipt review). The receipt is scanned and categorized against its categories."
        ),
    )
    file_ref: str | None = Field(
        None,
        description=(
            "file_ref from an email attachment download. Otherwise send the file inline in "
            "base64Content."
        ),
    )

    @model_validator(mode="after")
    def _needs_a_file(self):
        if not (self.file_ref or self.base64Content):
            raise ValueError("send the receipt in base64Content (+ contentMimeType) or file_ref")
        return self


def list_categories(args: ListExpenseCategoriesInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = apex_user_credentials(settings, ctx, scopes=[SCOPE_EXPENSES_READ])
    return apex_call(settings, creds, "GET", "/api/expense-categories", params={"kind": args.kind})


def _upload_to_expense(
    settings,
    creds,
    expense_id: str,
    workspace_id: str,
    filename: str,
    mime: str,
    data: bytes,
    *,
    discard_if_duplicate: bool = False,
):
    """Attach a file; Apex refuses duplicates (``duplicate``), deleting a fresh draft if asked."""
    discard = "&discardIfDuplicate=true" if discard_if_duplicate else ""
    return apex_upload(
        settings,
        creds,
        f"/api/expense-inbox/{quote(expense_id, safe='')}/receipt"
        f"?workspaceId={quote(workspace_id, safe='')}{discard}",
        filename=filename,
        mime_type=mime,
        data=data,
    )


def _workspace_credentials(settings, ctx: CallContext, workspace_id: str):
    """Validates the workspace belongs to the user and supports receipt review."""
    return apex_credentials(
        settings,
        ctx,
        scopes=[SCOPE_EXPENSES_WRITE],
        workspace_id=workspace_id,
        capability="receiptReview",
    )


def create_expense(args: CreateExpenseInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    staged = None
    if args.receipt_file_ref:
        staged = take(session, ctx.user_id, args.receipt_file_ref)
    elif args.base64Content is not None:
        staged = decode_inline_receipt(args.base64Content, args.contentMimeType, args.fileName)
    creds = _workspace_credentials(settings, ctx, args.workspace_id)
    also = [w for w in dict.fromkeys(args.also_workspace_ids) if w != args.workspace_id]
    for other in also:  # each must be the user's workspace with receipt review
        _workspace_credentials(settings, ctx, other)
    # Stable key so an agent retry returns the same inbox item instead of a duplicate.
    sha = staged.sha256 if staged else ""
    ref_src = "|".join(
        str(p)
        for p in (
            ctx.user_id,
            args.merchant,
            args.amount,
            args.date,
            args.workspace_id,
            *also,
            args.business_share_percent,
            args.gst_percent,
            sha,
        )
    )
    body: dict[str, Any] = {"externalRef": hashlib.sha256(ref_src.encode()).hexdigest()}
    for key, value in (
        ("merchant", args.merchant),
        ("amount", args.amount),
        ("date", args.date),
        ("currency", args.currency),
        ("categoryId", args.category_id),
        ("description", args.description),
        ("notes", args.notes),
        ("isBusiness", args.is_business),
        ("businessSharePercent", args.business_share_percent),
        ("gstPercent", args.gst_percent),
        ("workspaceId", args.workspace_id),
    ):
        if value is not None:
            body[key] = value
    if also:
        body["suggestedWorkspaceIds"] = also
    if staged is not None:  # lets Apex refuse a receipt file it already has
        body["fileSha256"] = staged.sha256
    # Duplicates (same request, file, or amount/day/merchant) raise ToolError("duplicate").
    expense = apex_call(settings, creds, "POST", "/api/expense-inbox", json=body)
    if staged is None or not isinstance(expense, dict) or not expense.get("id"):
        return expense
    try:
        _upload_to_expense(
            settings,
            creds,
            str(expense["id"]),
            args.workspace_id,
            staged.filename,
            staged.mime_type,
            staged.data,
            discard_if_duplicate=True,  # a duplicate found by the scan is not created
        )
        return {**expense, "receipt_uploaded": True}
    except ToolError as exc:
        if exc.error_code == "duplicate":
            raise
        return {
            **expense,
            "receipt_uploaded": False,
            "receipt_error": exc.error_code,
            "hint": ("Expense created; send the receipt again with apex_upload_expense_receipt."),
        }


def upload_receipt(args: UploadExpenseReceiptInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    creds = _workspace_credentials(settings, ctx, args.workspace_id)
    if args.file_ref:
        staged = take(session, ctx.user_id, args.file_ref)
        return _upload_to_expense(
            settings,
            creds,
            args.expense_id,
            args.workspace_id,
            staged.filename,
            staged.mime_type,
            staged.data,
        )
    if args.base64Content is not None:
        staged = decode_inline_receipt(args.base64Content, args.contentMimeType, args.fileName)
        return _upload_to_expense(
            settings,
            creds,
            args.expense_id,
            args.workspace_id,
            staged.filename,
            staged.mime_type,
            staged.data,
        )
    raise ToolError("invalid_input", "Send the receipt in base64Content or file_ref.")


def _create_preview(args: CreateExpenseInput) -> str:
    what = f"'{args.merchant}' {args.amount:g} on {args.date}" if args.amount else "from a receipt"
    return f"Add expense {what} to your Apex review inbox (workspace {args.workspace_id})."


def _upload_preview(args: UploadExpenseReceiptInput) -> str:
    return f"Attach a receipt file to Apex expense '{args.expense_id}'."


def register(registry) -> None:
    registry.add(
        ToolSpec(
            name="apex_list_expense_categories",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List the user's Apex expense categories (id, name, parent). Business categories "
                "also carry `gifi`: the corporate tax (GIFI) line the category is reported on "
                "(code, description) as Apex maps it by default and whether that mapping is "
                "explicit; explicit=false means the category has no mapping of its own and falls "
                "into Other expenses, so say so when it matters for a T2. A business can choose "
                "its own line: apex_list_category_gifi shows what applies to a business."
            ),
            input_model=ListExpenseCategoriesInput,
            handler=list_categories,
            required_capability="receiptReview",
        )
    )
    registry.add(
        ToolSpec(
            name="apex_create_expense",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                _FILE_REFERENCES + "Create an expense from a receipt file, or from its details. "
                "Books a needs-review expense in the chosen workspace as soon as amount and "
                "date are known (given, or scanned from the receipt); it stays flagged in the "
                "user's Apex inbox until they approve it, and rejecting it there moves it to "
                "the trash. Provide merchant, amount, date and an optional category, e.g. from "
                "an emailed receipt. Pass receipt_file_ref (a file_ref from an email "
                "attachment download) to attach the receipt in the same call, or base64Content "
                "+ contentMimeType for an inline file (file_ref wins when both are given). "
                "Apex scans the receipt with AI, so merchant/amount/date may then be omitted "
                "and are filled from it (values you give win). workspace_id (from "
                "apex_list_workspaces) is required: the scan picks the category from that "
                "workspace's categories, and rental workspaces link the expense to their "
                "default property. Personal workspaces have no receipt review, so this tool is "
                "refused there (forbidden); do not retry it. Only workspaces that list "
                "receiptReview work, e.g. business and rental. Optional business_share_percent "
                "(default 100) and "
                "gst_percent (GST/HST included in the amount, default 13; 0 for none) are "
                "saved on business workspaces. An expense can belong to a rental and a "
                "business workspace: pass the others in also_workspace_ids. Duplicates are "
                "refused with error duplicate and nothing is created: the same receipt file, "
                "or the same amount, day and merchant as an existing expense (also when found "
                "by the receipt scan), or a repeat of the same call. Tell the user which "
                "existing expense it duplicates; do not retry with changed details."
            ),
            input_model=CreateExpenseInput,
            handler=create_expense,
            required_capability="receiptReview",
            preview_builder=_create_preview,
            requires_confirmation=False,
            related_tools=(
                (
                    "apex_transactions_create",
                    "A cash purchase, or any spending in a Personal workspace (no receipt "
                    "review), is a transaction, not an expense: use apex_transactions_create "
                    "with the account it was paid from (ask the user if none fits).",
                ),
            ),
        )
    )
    registry.add(
        ToolSpec(
            name="apex_upload_expense_receipt",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                _FILE_REFERENCES
                + "Attach a receipt file (PDF/image, max 10 MB) to an existing expense (its id "
                "from apex_create_expense); Apex scans it with AI to fill blank details. Send "
                "the file inline in base64Content + contentMimeType (optional fileName), or "
                "pass file_ref (a file_ref from an email attachment download). For a file over "
                "~100 KB do not send base64: use apex_create_receipt_upload, PUT the file "
                "with curl, then apex_complete_receipt_upload. A file already "
                "attached to another expense, or details that duplicate another expense, are "
                "refused with error duplicate and the file is not attached."
            ),
            input_model=UploadExpenseReceiptInput,
            handler=upload_receipt,
            required_capability="receiptReview",
            preview_builder=_upload_preview,
            requires_confirmation=False,
        )
    )
