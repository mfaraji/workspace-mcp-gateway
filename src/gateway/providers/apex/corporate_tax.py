"""Apex corporate tax (T2) for the incorporated business: import last year, draft this year.

Wraps Apex's ``/api/corporate-tax`` REST API (capability ``corporateTaxYears``, BUSINESS
workspaces; scopes ``apex:tax.read`` / ``apex:tax.write``):

* ``GET /years`` and ``/years/{year}``: stored fiscal years and one year's working papers.
* ``POST /import``: Apex reads a filed T2 return or year-end financial statements (PDF) and stores
  its GIFI lines, Schedule 8 and carry-forwards.
* ``PATCH /years/{year}``: corrections after import (never a finalized year).
* ``POST /years/{year}/draft``: builds the draft for a year from invoices, expenses and assets,
  chained to the prior year.
* ``GET /years/{year}/pdf``: the draft working papers as a PDF (staged as a ``file_ref``).
* ``GET /years/{year}/lines/{code}``: the bookkeeping records behind one line's computed amount.
* ``GET /years/{year}/draft-preview``: what generating the draft would store (stores nothing).

Every GIFI line carries three figures: ``computed_amount`` (from bookkeeping in the year's exact
dates, never stored), ``claimed_amount`` (what the person reports or reported; stored) and their
``variance``, with ``source`` (COMPUTED, MANUAL, IMPORTED), ``override_reason`` and
``expense_count``. ``amount`` stays as an alias of the claimed amount.

Apex does the reading, the accounting and every number; nothing is filed with the CRA and
finalizing a year stays in the Apex app. The model and the gateway only report what Apex returns.
Files travel as ``file_ref`` handles (``staged_files``) or inline base64, never through the model
as free text.
"""

from __future__ import annotations

import base64
import re
import uuid
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.crypto.tokens import get_cipher
from gateway.db.models import ReceiptUpload
from gateway.providers.apex.client import (
    CAP_CORPORATE_TAX,
    SCOPE_TAX_READ,
    SCOPE_TAX_WRITE,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
    apex_download,
    apex_upload,
)
from gateway.providers.apex.expenses import decode_inline_receipt
from gateway.providers.apex.receipt_uploads import UPLOAD_TTL, _curl, _now, purge_expired, sign
from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.registry import ToolError
from gateway.storage.staged_files import MAX_FILE_BYTES, stage, take

_NOT_FILED = (
    "This produces working papers only: nothing is sent to the CRA, and a person finalizes and "
    "files the return. Report every figure exactly as returned; never compute or adjust totals."
)
_WORKFLOW = (
    "Workflow: (1) import last year's filed return, (2) read the result's tieOuts and fix any "
    "that fail with apex_tax_update_year, (3) generate this year's draft (apex_tax_preview_draft "
    "shows what it would change first), (4) go through the draft's checklist, readiness blockers "
    "and reconciliation items with the user (action items first), (5) export the PDF."
)
_COMPUTED_VS_CLAIMED = (
    "Each GIFI line has computed_amount (what bookkeeping gives for the year's exact dates; null "
    "when there is no bookkeeping coverage, never 0), claimed_amount (what the user reports or "
    "reported; `amount` is the same figure), variance (claimed minus computed), source "
    "(COMPUTED, MANUAL or IMPORTED), override_reason and expense_count. An imported filed return "
    "is shown as reported; missing bookkeeping for it is a coverage note, not an error. Ask "
    "apex_tax_get_line_detail for the records behind a computed amount, grouped by category "
    "(use it on Other expenses, 9270, to see which categories end up there). A draft being "
    "prepared always carries computed amounts; they are read from bookkeeping every time and "
    "never stored. Expenses go to the GIFI line their category is mapped to "
    "(apex_list_category_gifi; apex_set_category_gifi changes it); a category in a capital "
    "line (such as Capital Equipment) is not expensed but added to Schedule 8 and the balance "
    "sheet."
)
_IMPORT_MIMES = {"application/pdf", "image/png", "image/jpeg"}
# Marks a ``receipt_uploads`` row as a T2 import, so the receipt tools cannot complete it.
TAX_IMPORT_TARGET = "tax-import"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DATES_NOTE = (
    "A fiscal year is labelled by the calendar year it ends in. Its dates default to the "
    "workspace's fiscal year end setting (month and day; see apex_get_business_settings)."
)

YearField = Field(..., ge=2000, le=2100, description="Calendar year in which the fiscal year ends.")


def _both_dates(start: date | None, end: date | None, year: int | None = None) -> None:
    if (start is None) != (end is None):
        raise ValueError("give fiscal_year_start and fiscal_year_end together")
    if start and end:
        if start > end:
            raise ValueError("fiscal_year_end cannot be before fiscal_year_start")
        if year is not None and end.year != year:
            raise ValueError(
                f"a fiscal year is labelled by the year it ends in; {end} is not in {year}"
            )


def _date_fields(start: date | None, end: date | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if start and end:
        out = {"fiscalYearStart": start.isoformat(), "fiscalYearEnd": end.isoformat()}
    return out


class ListYearsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


class GetYearInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField
    compare_with_bookkeeping: bool | None = Field(
        None,
        description=(
            "Whether to return the amounts Apex computes from bookkeeping next to the claimed "
            "ones. Leave it out to let Apex decide: a draft or manual year being prepared "
            "always carries computed amounts (and a variance wherever the claim differs), a "
            "year imported from a filed return is shown as reported because missing "
            "bookkeeping is not an error. true forces the comparison, false turns it off."
        ),
    )


class GetLineDetailInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField
    code: int = Field(
        ...,
        ge=1000,
        le=9999,
        description="GIFI code of the line, as returned by apex_tax_get_year.",
    )


class PreviewDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField
    fiscal_year_start: date | None = Field(
        None, description="Preview for these exact dates (give both)."
    )
    fiscal_year_end: date | None = Field(None, description="Last day; it must fall in `year`.")

    @model_validator(mode="after")
    def _dates(self) -> PreviewDraftInput:
        _both_dates(self.fiscal_year_start, self.fiscal_year_end, self.year)
        return self


class TaxDocument(BaseModel):
    """The filed return: a file_ref (e.g. from an email or Drive download) or inline base64."""

    model_config = ConfigDict(extra="forbid")

    fileName: str | None = Field(None, min_length=1, max_length=255, description="File name.")
    contentMimeType: Literal["application/pdf", "image/png", "image/jpeg"] | None = Field(
        None, description="Required with base64Content."
    )
    base64Content: str | None = Field(
        None, description="The file, base64 encoded (max 10 MB decoded)."
    )
    file_ref: str | None = Field(
        None,
        description=(
            "A file_ref from an email attachment or Drive file download, instead of base64Content."
        ),
    )

    @model_validator(mode="after")
    def _one_source(self) -> TaxDocument:
        if bool(self.base64Content) == bool(self.file_ref):
            raise ValueError("send the document in exactly one of base64Content or file_ref")
        if self.base64Content and not self.contentMimeType:
            raise ValueError("contentMimeType is required with base64Content")
        return self


class ImportReturnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    document: TaxDocument = Field(
        ..., description="The filed T2 return or year-end financial statements (PDF)."
    )
    year: int | None = Field(
        None,
        ge=2000,
        le=2100,
        description=(
            "The fiscal year the document is for (year it ends). Optional: it is read from the "
            "document, and a mismatch is refused."
        ),
    )
    replace: bool = Field(
        False,
        description=(
            "Overwrite figures already stored for that year (imported or manual). Only when the "
            "user asked; a finalized year is never replaced."
        ),
    )
    fiscal_year_start: date | None = Field(
        None,
        description=(
            "Override the period dates printed on the return (give both). Normally leave "
            "these out: the dates are read from the document, and a mismatch with the "
            "workspace setting is returned as a warning."
        ),
    )
    fiscal_year_end: date | None = Field(None, description="See fiscal_year_start.")

    @model_validator(mode="after")
    def _dates(self) -> ImportReturnInput:
        _both_dates(self.fiscal_year_start, self.fiscal_year_end, self.year)
        return self


class TaxLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: int = Field(..., ge=1000, le=9999, description="GIFI code, as printed on the return.")
    description: str | None = Field(
        None,
        max_length=200,
        description=(
            "Leave out: Apex fills in the official CRA description (RC4088) for the code and "
            "always shows it. Only a code the CRA list does not have keeps the text given here."
        ),
    )
    amount: float | None = Field(
        None,
        description=(
            "This year's claimed amount (null clears it). Same as claimed_amount, kept so "
            "existing callers keep working; give one of the two."
        ),
    )
    claimed_amount: float | None = Field(
        None,
        description=(
            "The amount to report for this line (null removes the line). On a year prepared "
            "from bookkeeping, an amount that differs from computed_amount needs "
            "override_reason; the computed amount is never overwritten and the claim is never "
            "replaced when bookkeeping changes."
        ),
    )
    override_reason: str | None = Field(
        None,
        max_length=500,
        description=(
            "Why the claimed amount differs from computed_amount (e.g. 'accountant adjustment: "
            "personal portion removed'). Required on a prepared year when they differ."
        ),
    )
    reset_to_computed: bool = Field(
        False,
        description=(
            "Put the amount computed from bookkeeping back as the claimed amount and clear the "
            "override. Do not combine with amount or claimed_amount."
        ),
    )
    prior_amount: float | None = Field(None, description="Prior-year comparative amount.")

    @model_validator(mode="after")
    def _one_claim(self) -> TaxLine:
        given = {"amount", "claimed_amount"} & self.model_fields_set
        if len(given) == 2 and self.amount != self.claimed_amount:
            raise ValueError("amount and claimed_amount differ; give only claimed_amount")
        if self.reset_to_computed and (given or "override_reason" in self.model_fields_set):
            raise ValueError("reset_to_computed cannot be combined with an amount or a reason")
        return self


class CcaClass(BaseModel):
    model_config = ConfigDict(extra="forbid")

    class_number: str = Field(
        ..., min_length=1, max_length=8, description="CCA class, e.g. 8, 10, 50."
    )
    description: str | None = Field(None, max_length=200)
    cca_rate: float | None = Field(None, ge=0, le=100)
    opening_ucc: float
    additions: float
    disposals: float
    cca_claimed: float
    closing_ucc: float | None = Field(
        None, description="Default: opening + additions - disposals - CCA claimed."
    )


class TaxAttributes(BaseModel):
    """Carry-forwards and filing facts GIFI does not hold (CAD)."""

    model_config = ConfigDict(extra="forbid")

    nonCapitalLossesAvailable: float | None = Field(None, ge=0)
    netCapitalLossesAvailable: float | None = Field(None, ge=0)
    donationsCarriedForward: float | None = Field(None, ge=0)
    instalmentsPaid: float | None = Field(None, ge=0, description="Tax instalments paid this year.")
    dividendsPaid: float | None = Field(None, ge=0)
    hasAssociatedCorporations: bool | None = None
    paidUpCapital: float | None = Field(None, ge=0)
    taxableIncome: float | None = None
    federalTaxPayable: float | None = Field(None, description="As printed on the filed return.")
    provincialTaxPayable: float | None = Field(None, description="As printed on the filed return.")
    totalTaxPayable: float | None = Field(None, description="As printed on the filed return.")
    balanceOwing: float | None = Field(None, description="As printed; negative is a refund.")
    grip: float | None = None
    rdtoh: float | None = None
    cda: float | None = None
    # Explicit assumptions of the tax calculation (Apex never assumes silently).
    isCcpc: bool | None = Field(
        None, description="Canadian-controlled private corporation. Only true is supported."
    )
    province: str | None = Field(
        None, min_length=2, max_length=2, description="Province of the permanent establishment."
    )
    businessLimitAllocated: float | None = Field(
        None,
        ge=0,
        description="Small business limit allocated to this corporation (Schedule 23).",
    )
    priorYearAaii: float | None = Field(
        None, ge=0, description="Adjusted aggregate investment income of the prior year."
    )
    priorYearTaxableCapital: float | None = Field(
        None,
        ge=0,
        description="Taxable capital employed in Canada last year (default: under $10M).",
    )
    incomeClassOverrides: (
        dict[
            str,
            Literal["ACTIVE", "INTEREST", "RENTAL", "ROYALTY", "CAPITAL_GAIN", "DIVIDEND", "OTHER"],
        ]
        | None
    ) = Field(
        None,
        description=(
            "How a revenue GIFI code is taxed, keyed by the 4-digit code, e.g. "
            '{"8090": "INTEREST"}. Apex classifies by the code; use this only to correct it.'
        ),
    )
    # Balance sheet facts Apex cannot know.
    capitalContributions: float | None = Field(
        None, ge=0, description="Share capital issued during the year."
    )
    shareholderLoan: float | None = Field(
        None, description="Due to shareholder(s) at year end; negative means due FROM them."
    )
    gstHstPayable: float | None = Field(None, ge=0, description="GST/HST owing at year end.")
    donationsThisYear: float | None = Field(None, ge=0)
    priorYearTaxableIncome: float | None = None


class UpdateYearInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField
    lines: list[TaxLine] | None = Field(
        None, max_length=300, description="GIFI lines to add or change (by code)."
    )
    remove_codes: list[int] | None = Field(
        None, max_length=300, description="GIFI codes to delete."
    )
    cca: list[CcaClass] | None = Field(
        None, max_length=30, description="Replaces the year's whole Schedule 8."
    )
    tax_attributes: TaxAttributes | None = Field(
        None, description="Carry-forwards to set (only the keys given change)."
    )
    notes: str | None = Field(None, max_length=2000)
    fiscal_year_start: date | None = Field(
        None,
        description=(
            "First day of this fiscal year (give with fiscal_year_end). Sets the dates of a "
            "new year or re-dates a stored one, e.g. a year that runs Dec 2 to Dec 1. "
            + _DATES_NOTE
        ),
    )
    fiscal_year_end: date | None = Field(
        None, description="Last day of this fiscal year; it must fall in `year`."
    )

    @model_validator(mode="after")
    def _something_changes(self) -> UpdateYearInput:
        if all(
            v is None
            for v in (
                self.lines,
                self.remove_codes,
                self.cca,
                self.tax_attributes,
                self.notes,
                self.fiscal_year_start,
                self.fiscal_year_end,
            )
        ):
            raise ValueError("give at least one change")
        _both_dates(self.fiscal_year_start, self.fiscal_year_end, self.year)
        return self

    def apex_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if self.lines is not None:
            body["lines"] = [_line_body(line) for line in self.lines]
        if self.remove_codes is not None:
            body["removeCodes"] = self.remove_codes
        if self.cca is not None:
            body["cca"] = [
                {
                    k: v
                    for k, v in {
                        "classNumber": c.class_number,
                        "description": c.description,
                        "ccaRate": c.cca_rate,
                        "openingUcc": c.opening_ucc,
                        "additions": c.additions,
                        "disposals": c.disposals,
                        "ccaClaimed": c.cca_claimed,
                        "closingUcc": c.closing_ucc,
                    }.items()
                    if v is not None
                }
                for c in self.cca
            ]
        if self.tax_attributes is not None:
            body["taxAttributes"] = self.tax_attributes.model_dump(
                exclude_unset=True, exclude_none=True
            )
        if "notes" in self.model_fields_set:
            body["notes"] = self.notes
        body.update(_date_fields(self.fiscal_year_start, self.fiscal_year_end))
        return body


def _line_body(line: TaxLine) -> dict[str, Any]:
    """Only the fields the caller set (null amount clears it)."""
    out: dict[str, Any] = {"code": line.code}
    if line.reset_to_computed:
        out["resetToComputed"] = True
    for field, key in (
        ("description", "description"),
        ("amount", "amount"),
        ("claimed_amount", "claimedAmount"),
        ("override_reason", "overrideReason"),
        ("prior_amount", "priorAmount"),
    ):
        if field in line.model_fields_set:
            out[key] = getattr(line, field)
    return out


class GenerateDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField
    fiscal_year_start: date | None = Field(
        None,
        description=(
            "Optional: draft for these exact dates (give both) instead of the stored year's "
            "or the workspace setting's. Transactions, expenses and invoices are read only "
            "from this range."
        ),
    )
    fiscal_year_end: date | None = Field(None, description="Last day; it must fall in `year`.")

    @model_validator(mode="after")
    def _dates(self) -> GenerateDraftInput:
        _both_dates(self.fiscal_year_start, self.fiscal_year_end, self.year)
        return self


class ExportPdfInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField


class ListCategoryGifiInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


class SetCategoryGifiInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    category_id: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="The business expense category's id, from apex_list_category_gifi.",
    )
    gifi_code: int | None = Field(
        ...,
        ge=1000,
        le=9999,
        description=(
            "The GIFI line to report this category's expenses on: an expense line (8300 to "
            "9367, for example 9110 Sub-contracts) or a capital property cost line (for example "
            "1774 Computer equipment/software), whose purchases go to Schedule 8 instead of "
            "being expensed. null removes this business's choice and goes back to Apex's "
            "built-in line. Totals, revenue and balance sheet lines other than capital property "
            "are refused."
        ),
    )


def _creds(ctx: CallContext, workspace_id: str, scope: str):
    return apex_credentials(
        get_settings(), ctx, scopes=[scope], workspace_id=workspace_id, capability=CAP_CORPORATE_TAX
    )


def list_years(args: ListYearsInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_READ),
        "GET",
        "/api/corporate-tax/years",
    )


def get_year(args: GetYearInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_READ),
        "GET",
        f"/api/corporate-tax/years/{args.year}",
        params=(
            None
            if args.compare_with_bookkeeping is None
            else {"compare": "true" if args.compare_with_bookkeeping else "false"}
        ),
    )


def list_category_gifi(args: ListCategoryGifiInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_READ),
        "GET",
        "/api/corporate-tax/category-gifi",
    )


def set_category_gifi(args: SetCategoryGifiInput, ctx: CallContext, session: Session) -> Any:
    # A path segment from the model: never let it carry a slash or a query.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.category_id):
        raise ToolError("invalid_input", "category_id must be an id from apex_list_category_gifi")
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_WRITE),
        "PUT",
        f"/api/corporate-tax/category-gifi/{args.category_id}",
        json={"gifiCode": args.gifi_code},
    )


def get_line_detail(args: GetLineDetailInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_READ),
        "GET",
        f"/api/corporate-tax/years/{args.year}/lines/{args.code}",
    )


def preview_draft(args: PreviewDraftInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_READ),
        "GET",
        f"/api/corporate-tax/years/{args.year}/draft-preview",
        params=_date_fields(args.fiscal_year_start, args.fiscal_year_end) or None,
    )


def import_return(args: ImportReturnInput, ctx: CallContext, session: Session) -> Any:
    doc = args.document
    if doc.file_ref:
        staged = take(session, ctx.user_id, doc.file_ref)
    else:
        staged = decode_inline_receipt(doc.base64Content or "", doc.contentMimeType, doc.fileName)
    if staged.mime_type not in _IMPORT_MIMES:
        raise ToolError(
            "invalid_input", f"{staged.mime_type} is not supported; send a PDF, PNG or JPEG."
        )
    fields: dict[str, str] = {}
    if args.year is not None:
        fields["year"] = str(args.year)
    if args.replace:
        fields["replace"] = "true"
    fields.update(_date_fields(args.fiscal_year_start, args.fiscal_year_end))
    return apex_upload(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_WRITE),
        "/api/corporate-tax/import",
        filename=doc.fileName or staged.filename,
        mime_type=staged.mime_type,
        data=staged.data,
        fields=fields,
    )


def update_year(args: UpdateYearInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_WRITE),
        "PATCH",
        f"/api/corporate-tax/years/{args.year}",
        json=args.apex_body(),
    )


def generate_draft(args: GenerateDraftInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_WRITE),
        "POST",
        f"/api/corporate-tax/years/{args.year}/draft",
        json=_date_fields(args.fiscal_year_start, args.fiscal_year_end) or None,
    )


def export_pdf(args: ExportPdfInput, ctx: CallContext, session: Session) -> Any:
    data, content_type = apex_download(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_TAX_READ),
        f"/api/corporate-tax/years/{args.year}/pdf",
    )
    if not content_type.startswith("application/pdf"):
        raise ToolError("provider_error", "Apex did not return a PDF.")
    filename = f"T2-draft-{args.year}.pdf"
    file_ref, expires_at = stage(
        session,
        ctx.user_id,
        filename=filename,
        mime_type="application/pdf",
        data=data,
        source="apex",
    )
    return {
        "file_ref": file_ref,
        "filename": filename,
        "size": len(data),
        "expires_at": expires_at.isoformat(),
        "note": (
            "Draft working papers, not filed. Pass file_ref to a Drive or email upload tool "
            "within 15 minutes to save it."
        ),
    }


class CreateImportUploadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    fileName: str = Field(..., min_length=1, max_length=255, description="The return's file name.")
    contentMimeType: Literal["application/pdf", "image/png", "image/jpeg"] = Field(
        ..., description="The file's MIME type; the PUT must send the same Content-Type."
    )
    size_bytes: int = Field(..., ge=1, le=MAX_FILE_BYTES, description="Exact size in bytes.")
    sha256: str = Field(
        ...,
        pattern=_SHA256.pattern,
        description="Lowercase hex SHA-256 of the file (e.g. `sha256sum file`).",
    )


class CompleteImportUploadInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upload_id: str = Field(
        ..., min_length=1, max_length=64, description="upload_id from the create tool."
    )
    year: int | None = Field(None, ge=2000, le=2100, description="Same as apex_tax_import_return.")
    replace: bool = Field(False, description="Same as apex_tax_import_return.")
    fiscal_year_start: date | None = Field(None, description="Same as apex_tax_import_return.")
    fiscal_year_end: date | None = Field(None, description="Same as apex_tax_import_return.")

    @model_validator(mode="after")
    def _dates(self) -> CompleteImportUploadInput:
        _both_dates(self.fiscal_year_start, self.fiscal_year_end, self.year)
        return self


def create_import_upload(args: CreateImportUploadInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    _creds(ctx, args.workspace_id, SCOPE_TAX_WRITE)  # the caller's workspace, with T2 support
    purge_expired(session)
    row = ReceiptUpload(
        id=uuid.uuid4(),
        user_id=ctx.user_id,
        workspace_id=args.workspace_id,
        expense_id=TAX_IMPORT_TARGET,
        filename=args.fileName,
        mime_type=args.contentMimeType,
        size=args.size_bytes,
        sha256=args.sha256,
        status="pending",
        expires_at=_now() + UPLOAD_TTL,
    )
    session.add(row)
    session.flush()
    url = f"{settings.base_url.rstrip('/')}/uploads/{row.id}?sig={sign(settings, row)}"
    return {
        "upload_id": str(row.id),
        "upload_url": url,
        "method": "PUT",
        "headers": {"Content-Type": args.contentMimeType},
        "expires_at": row.expires_at.isoformat(),
        "example": _curl(url, args.contentMimeType),
        "next": "PUT the file, then call apex_tax_complete_import_upload with the upload_id.",
    }


def complete_import_upload(
    args: CompleteImportUploadInput, ctx: CallContext, session: Session
) -> Any:
    try:
        upload_id = uuid.UUID(args.upload_id)
    except ValueError:
        raise ToolError("not_found", "upload not found or expired") from None
    row = session.scalars(
        select(ReceiptUpload).where(ReceiptUpload.id == upload_id).with_for_update()
    ).first()
    if (
        row is None
        or row.user_id != ctx.user_id
        or row.expense_id != TAX_IMPORT_TARGET
        or row.expires_at < _now()
    ):
        raise ToolError("not_found", "upload not found or expired")
    if row.status != "uploaded" or row.content is None:
        raise ToolError(
            "invalid_input",
            "No file has been uploaded for this upload_id yet; PUT it to upload_url first.",
        )
    data = base64.b64decode(get_cipher().decrypt(row.content))
    fields: dict[str, str] = {}
    if args.year is not None:
        fields["year"] = str(args.year)
    if args.replace:
        fields["replace"] = "true"
    fields.update(_date_fields(args.fiscal_year_start, args.fiscal_year_end))
    result = apex_upload(
        get_settings(),
        _creds(ctx, row.workspace_id, SCOPE_TAX_WRITE),
        "/api/corporate-tax/import",
        filename=row.filename,
        mime_type=row.mime_type,
        data=data,
        fields=fields,
    )
    session.delete(row)
    session.flush()
    return result


def _set_category_gifi_preview(args: SetCategoryGifiInput) -> str:
    if args.gifi_code is None:
        what = "go back to Apex's built-in line"
    else:
        what = f"be reported on GIFI line {args.gifi_code}"
    return (
        f"Make business expense category {args.category_id} {what} in this business's corporate "
        "tax figures? Every expense in the category moves with it the next time amounts are "
        "computed or a draft is generated; a draft already prepared keeps its claimed amounts "
        "until it is refreshed. Nothing is filed with the CRA."
    )


def _update_preview(args: UpdateYearInput) -> str:
    parts: list[str] = []
    if args.lines:
        reset = [str(line.code) for line in args.lines if line.reset_to_computed]
        claimed = [str(line.code) for line in args.lines if not line.reset_to_computed]
        if claimed:
            parts.append("set the claimed amount of GIFI lines " + ", ".join(claimed))
        if reset:
            parts.append("reset GIFI lines " + ", ".join(reset) + " to the computed amount")
    if args.remove_codes:
        parts.append("remove GIFI lines " + ", ".join(str(c) for c in args.remove_codes))
    if args.cca is not None:
        parts.append(f"replace Schedule 8 with {len(args.cca)} class(es)")
    if args.tax_attributes is not None:
        parts.append(
            "set " + ", ".join(sorted(args.tax_attributes.model_fields_set)) + " carry-forwards"
        )
    if "notes" in args.model_fields_set:
        parts.append("change the notes")
    if args.fiscal_year_start and args.fiscal_year_end:
        parts.append(
            f"set the fiscal year to {args.fiscal_year_start.isoformat()} to "
            f"{args.fiscal_year_end.isoformat()}"
        )
    return (
        f"Correct the stored {args.year} corporate tax figures in Apex, or create the year as a "
        f"manual year if none is stored: {'; '.join(parts)}? A claimed amount is never replaced "
        "when bookkeeping changes; a year recorded as filed is refused until an amendment is "
        "started in Apex."
    )


def register(registry) -> None:
    """Register the Apex corporate tax tools."""
    common = {
        "provider": TRANSACTIONS_PROVIDER,
        "required_capability": CAP_CORPORATE_TAX,
    }
    registry.add(
        ToolSpec(
            name="apex_tax_list_years",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List the corporate tax (T2) fiscal years stored in an incorporated Business "
                "workspace: year, fiscalYearStart and fiscalYearEnd, status (DRAFT/FINALIZED), "
                "source (IMPORTED from a filed return, GENERATED draft, or MANUAL), revenue, "
                "expenses and net income before tax. Start here to see which years exist. "
                + _WORKFLOW
            ),
            input_model=ListYearsInput,
            handler=list_years,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_get_year",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "One stored fiscal year's T2 working papers: fiscalYearStart and fiscalYearEnd, "
                "income statement and balance sheet "
                "as GIFI lines with prior-year comparatives (Schedules 125 and 100), Schedule 8 "
                "(CCA by class), Schedule 1 (net income for tax), the estimated federal and "
                "Ontario tax and due dates, carry-forwards, tie-out checks and the draft's "
                "checklist of what still needs a person (action items first), the record kind "
                "(imported return, partial return, comparative figures, entered by hand or "
                "prepared from bookkeeping), filing status, readiness blockers and the balance "
                "sheet reconciliation. Tell the user every action, check and blocker. "
                + _COMPUTED_VS_CLAIMED
                + " "
                + _NOT_FILED
            ),
            input_model=GetYearInput,
            handler=get_year,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_get_line_detail",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "The bookkeeping behind one GIFI line's computed amount for a fiscal year: each "
                "contributing expense or invoice with its original amount and currency, the "
                "business-use share, the GST/HST (input tax credit) adjustment, the currency "
                "conversion and the amount it contributes. The contributions add up to the "
                "computed amount, so use it to explain or check a variance. Also lists expenses "
                "that could not be mapped or have no category. Read-only. Pass the code from "
                "apex_tax_get_year. " + _NOT_FILED
            ),
            input_model=GetLineDetailInput,
            handler=get_line_detail,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_preview_draft",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Preview what apex_tax_generate_draft would store for a year, line by line "
                "against what is stored now (current, proposed, change; claimed amounts the "
                "user overrode are kept and flagged), with the tax calculation. Stores nothing. "
                "Call it before generating or refreshing a draft so the user sees the effect. "
                + _NOT_FILED
            ),
            input_model=PreviewDraftInput,
            handler=preview_draft,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_import_return",
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Import a filed T2 return or year-end financial statements (PDF) into Apex so "
                "last year's figures become the opening balances, comparatives, UCC and loss "
                "carry-forwards for the next draft. Apex reads the GIFI lines (Schedules 100 "
                "and 125), Schedule 8 and carry-forwards, links the year to the prior one and "
                "returns tieOuts (balance sheet balances, retained earnings roll forward). If "
                "a tie-out fails, compare with the document and fix it with apex_tax_update_year. "
                "Send the file as a file_ref from an email attachment or Drive download (best) "
                "or inline base64; a file over the inline limit from any other source goes "
                "through apex_tax_create_import_upload. The fiscal year dates are read from the "
                "document and a mismatch with the workspace setting comes back as a warning. A "
                "year that already holds imported or manual figures is refused unless "
                "replace=true, which you set only when the user asked. " + _NOT_FILED
            ),
            input_model=ImportReturnInput,
            handler=import_return,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_create_import_upload",
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Step 1 of importing a large filed return (PDF/image up to 10 MB) without "
                "sending base64, for any file that is over the inline limit and did not come "
                "from an email or Drive download. Give the file name, MIME type, exact size in "
                "bytes and sha256. Returns upload_url: PUT the raw file bytes to it from a "
                "shell within 15 minutes (single use; the Content-Type must match), e.g. "
                "`curl -sS -X PUT -H 'Content-Type: application/pdf' --data-binary "
                "@return.pdf '<upload_url>'`. Then call apex_tax_complete_import_upload with "
                "the upload_id. A wrong size, type or hash is refused and the URL is spent. "
                + _NOT_FILED
            ),
            input_model=CreateImportUploadInput,
            handler=create_import_upload,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_complete_import_upload",
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Step 2: after PUTting the file to the upload_url from "
                "apex_tax_create_import_upload, import it. Same result, rules and options "
                "(year, replace, fiscal year dates) as apex_tax_import_return: tieOuts and "
                "warnings come back, and imported or manual figures are refused unless "
                "replace=true. " + _NOT_FILED
            ),
            input_model=CompleteImportUploadInput,
            handler=complete_import_upload,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_list_category_gifi",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "The business expense categories and the GIFI (T2 Schedule 125) line each one "
                "goes to in this business: category id, name, gifi_code and description, source "
                "(CUSTOM = chosen for this business, BUILT_IN = Apex's mapping, UNMAPPED = falls "
                "to Other expenses, 9270), capital (true when purchases are claimed through "
                "Schedule 8 instead of expensed) with its CCA class, and the built-in code. Use "
                "it to answer 'why is this on Other expenses' and to find the category_id for "
                "apex_set_category_gifi. " + _NOT_FILED
            ),
            input_model=ListCategoryGifiInput,
            handler=list_category_gifi,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_set_category_gifi",
            risk=RiskLevel.MUTATING,
            description=(
                "Choose the GIFI line a business expense category is reported on in this "
                "business's corporate tax figures (for example Contractor / Subcontractor "
                "Payments on 9110 Sub-contracts), or go back to Apex's built-in line with "
                "gifi_code null. A capital property line such as 1774 makes the category's "
                "purchases Schedule 8 additions, not expenses. Only expense lines and capital "
                "cost lines are accepted. It changes how bookkeeping is mapped from now on; "
                "stored years are not rewritten, so a prepared draft keeps its claimed amounts "
                "until apex_tax_generate_draft refreshes it (apex_tax_preview_draft shows the "
                "effect first). Returns the category before and after. Ask the user to confirm "
                "the category and the line. " + _NOT_FILED
            ),
            input_model=SetCategoryGifiInput,
            handler=set_category_gifi,
            preview_builder=_set_category_gifi_preview,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_update_year",
            risk=RiskLevel.MUTATING,
            description=(
                "Correct a stored fiscal year after an import or draft, or create it when none "
                "is stored (a MANUAL year, so a filed return can be entered without a PDF): set "
                "or remove GIFI lines by code, replace Schedule 8, set carry-forwards such as "
                "instalments paid, dividends paid, losses available and associated corporations, "
                "or set the year's dates (fiscal_year_start and fiscal_year_end). On a line give "
                "claimed_amount (or amount), with override_reason when it differs from "
                "computed_amount on a year prepared from bookkeeping, or reset_to_computed to put "
                "the computed amount back; computed amounts are never overwritten and a claim is "
                "never replaced when bookkeeping changes. Only what you pass changes; a year "
                "recorded as filed externally or assessed is refused (an amendment is started in "
                "the Apex app). Enter total and subtotal lines "
                "(8299, 9368, 2599, 3499, 3620, 3640 ...) as printed: they are kept as reported "
                "figures and checked against the detail lines, never added into any sum. Use it "
                "to fix a failed tie-out or to give the draft facts it asked for in its "
                "checklist; the checklist and tie-outs are recomputed after every update. "
                + _DATES_NOTE
                + " "
                + _NOT_FILED
            ),
            input_model=UpdateYearInput,
            handler=update_year,
            preview_builder=_update_preview,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_generate_draft",
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Build or refresh the draft T2 for a fiscal year from the business's own data: "
                "revenue from invoices issued (before GST/HST, in CAD), expenses by GIFI code "
                "from approved and pending business expenses (net of input tax credits), "
                "capital cost allowance continuing from last year's closing UCC, a balance "
                "sheet at year-end, Schedule 1, the tax estimate and a checklist of what is "
                "missing (uncategorized or unreceipted expenses, no prior year, unbalanced "
                "balance sheet, owner pay). Data is read only from the fiscal year's date "
                "range. It saves a DRAFT year and returns it. It replaces only an earlier "
                "generated draft, never imported, manual (including a draft that was edited) "
                "or filed figures, refuses a year with no bookkeeping rather than showing zeros, "
                "and keeps claimed amounts the user overrode. " + _DATES_NOTE + " "
                "Import last year first for opening balances. Walk the user through the "
                "checklist. " + _NOT_FILED
            ),
            input_model=GenerateDraftInput,
            handler=generate_draft,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_export_pdf",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Export a stored fiscal year as PDF working papers (cover with due dates and "
                "checklist, GIFI schedules with comparatives, Schedules 1 and 8, tax estimate), "
                "every page marked as preparation working papers, not a filing. Returns a file_ref "
                "(valid 15 minutes) to hand to a Drive or email tool; the file never passes "
                "through the model. " + _NOT_FILED
            ),
            input_model=ExportPdfInput,
            handler=export_pdf,
            **common,
        )
    )
