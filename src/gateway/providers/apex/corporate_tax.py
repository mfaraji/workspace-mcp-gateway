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

Apex does the reading, the accounting and every number; nothing is filed with the CRA and
finalizing a year stays in the Apex app. The model and the gateway only report what Apex returns.
Files travel as ``file_ref`` handles (``staged_files``) or inline base64, never through the model
as free text.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from gateway.config import get_settings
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
from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.registry import ToolError
from gateway.storage.staged_files import stage, take

_NOT_FILED = (
    "This produces working papers only: nothing is sent to the CRA, and a person finalizes and "
    "files the return. Report every figure exactly as returned; never compute or adjust totals."
)
_WORKFLOW = (
    "Workflow: (1) import last year's filed return, (2) read the result's tieOuts and fix any "
    "that fail with apex_tax_update_year, (3) generate this year's draft, (4) go through the "
    "draft's checklist items with the user (action items first), (5) export the PDF."
)
_IMPORT_MIMES = {"application/pdf", "image/png", "image/jpeg"}

YearField = Field(..., ge=2000, le=2100, description="Calendar year in which the fiscal year ends.")


class ListYearsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


class GetYearInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField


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


class TaxLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: int = Field(..., ge=1000, le=9999, description="GIFI code.")
    description: str | None = Field(None, max_length=200)
    amount: float | None = Field(None, description="This year's amount (null clears it).")
    prior_amount: float | None = Field(None, description="Prior-year comparative amount.")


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
    grip: float | None = None
    rdtoh: float | None = None
    cda: float | None = None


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

    @model_validator(mode="after")
    def _something_changes(self) -> UpdateYearInput:
        if all(
            v is None
            for v in (self.lines, self.remove_codes, self.cca, self.tax_attributes, self.notes)
        ):
            raise ValueError("give at least one change")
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
        return body


def _line_body(line: TaxLine) -> dict[str, Any]:
    """Only the fields the caller set (null amount clears it)."""
    out: dict[str, Any] = {"code": line.code}
    for field, key in (
        ("description", "description"),
        ("amount", "amount"),
        ("prior_amount", "priorAmount"),
    ):
        if field in line.model_fields_set:
            out[key] = getattr(line, field)
    return out


class GenerateDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField


class ExportPdfInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    year: int = YearField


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


def _update_preview(args: UpdateYearInput) -> str:
    parts: list[str] = []
    if args.lines:
        parts.append("set GIFI lines " + ", ".join(str(line.code) for line in args.lines))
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
    return (
        f"Correct the stored {args.year} corporate tax figures in Apex: {'; '.join(parts)}? "
        "Editing a generated draft's figures makes it a manual year that regenerating will not "
        "overwrite."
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
            description=(
                "List the corporate tax (T2) fiscal years stored in an incorporated Business "
                "workspace: year, status (DRAFT/FINALIZED), source (IMPORTED from a filed "
                "return, GENERATED draft, or MANUAL), revenue, expenses and net income before "
                "tax. Start here to see which years exist. " + _WORKFLOW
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
            description=(
                "One stored fiscal year's T2 working papers: income statement and balance sheet "
                "as GIFI lines with prior-year comparatives (Schedules 125 and 100), Schedule 8 "
                "(CCA by class), Schedule 1 (net income for tax), the estimated federal and "
                "Ontario tax and due dates, carry-forwards, tie-out checks and the draft's "
                "checklist of what still needs a person (action items first). Tell the user "
                "every action and check item. " + _NOT_FILED
            ),
            input_model=GetYearInput,
            handler=get_year,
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
                "or inline base64. A year that already holds imported or manual figures is "
                "refused unless replace=true, which you set only when the user asked. " + _NOT_FILED
            ),
            input_model=ImportReturnInput,
            handler=import_return,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_tax_update_year",
            risk=RiskLevel.MUTATING,
            description=(
                "Correct a stored fiscal year after an import or draft: set or remove GIFI "
                "lines by code, replace Schedule 8, or set carry-forwards such as instalments "
                "paid, dividends paid, losses available and associated corporations. Only what "
                "you pass changes; a finalized year is refused. Use it to fix a failed tie-out "
                "or to give the draft facts it asked for in its checklist. " + _NOT_FILED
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
                "balance sheet, owner pay). It saves a DRAFT year and returns it. It replaces "
                "only an earlier generated draft, never imported, manual or finalized figures. "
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
            description=(
                "Export a stored fiscal year as PDF working papers (cover with due dates and "
                "checklist, GIFI schedules with comparatives, Schedules 1 and 8, tax estimate), "
                "every page stamped 'DRAFT - not filed'. Returns a file_ref (valid 15 minutes) "
                "to hand to a Drive or email tool; the file never passes through the model. "
                + _NOT_FILED
            ),
            input_model=ExportPdfInput,
            handler=export_pdf,
            **common,
        )
    )
