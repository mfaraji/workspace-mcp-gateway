"""Apex GST/HST return working papers for the incorporated business.

Wraps Apex's ``/api/gst-returns`` REST API (capability ``gstReturns``, BUSINESS workspaces; scopes
``apex:gst.read`` / ``apex:gst.write``). One record per reporting period holds the GST34 line
figures (101 ... 115), the filing facts, the due date and payment date. No business number,
account number or other identifier is stored or returned.

* ``GET /periods`` and ``/periods/{end}``: stored periods and one period's working papers.
* ``POST /import``: Apex reads a filed GST34 return or CRA notice of assessment and stores the line
  amounts and period only.
* ``PATCH /periods/{end}``: corrections (never a finalized period).
* ``POST /periods/draft``: builds a draft from invoices and expenses.
* ``GET /periods/{end}/pdf``: the working papers as a PDF (staged as a ``file_ref``).

Apex does the reading and every number; nothing is filed with the CRA, a person files the return,
and FINALIZED is set only in the Apex app session, never by these tools.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from gateway.config import get_settings
from gateway.providers.apex.client import (
    CAP_GST_RETURNS,
    SCOPE_GST_READ,
    SCOPE_GST_WRITE,
    TRANSACTIONS_PROVIDER,
    WORKSPACE_ID_DESC,
    apex_call,
    apex_credentials,
    apex_download,
    apex_upload,
)
from gateway.providers.apex.corporate_tax import TaxDocument
from gateway.providers.apex.expenses import decode_inline_receipt
from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.registry import ToolError
from gateway.storage.staged_files import stage, take

_NOT_FILED = (
    "This produces working papers only: nothing is sent to the CRA, and a person reviews and "
    "files the return. Report every figure exactly as returned; never compute or adjust totals."
)
_WORKFLOW = (
    "Workflow: (1) import the last filed return or notice of assessment, (2) read tieOuts and fix "
    "any that fail with apex_gst_update_period, (3) generate the draft for the next period, "
    "(4) go through the checklist with the user (action items first), (5) export the PDF."
)
_IMPORT_MIMES = {"application/pdf", "image/png", "image/jpeg"}

# GST34 line -> field name on the input model.
_LINE_FIELDS = {
    "101": "line_101",
    "103": "line_103",
    "104": "line_104",
    "105": "line_105",
    "106": "line_106",
    "107": "line_107",
    "108": "line_108",
    "109": "line_109",
    "110": "line_110",
    "111": "line_111",
    "112": "line_112",
    "205": "line_205",
    "405": "line_405",
    "113A": "line_113a",
    "113B": "line_113b",
    "113C": "line_113c",
    "114": "line_114",
    "115": "line_115",
}


def _line(desc: str) -> Any:
    return Field(None, description=f"{desc} (null clears it).")


class GstLines(BaseModel):
    """GST34 line amounts in CAD. Only the lines you pass change; null clears a line."""

    model_config = ConfigDict(extra="forbid")

    line_101: float | None = _line("101 total sales and other revenue")
    line_103: float | None = _line("103 GST/HST collected or collectible")
    line_104: float | None = _line("104 adjustments to GST/HST")
    line_105: float | None = _line("105 total GST/HST and adjustments")
    line_106: float | None = _line("106 input tax credits")
    line_107: float | None = _line("107 adjustments to ITCs")
    line_108: float | None = _line("108 total ITCs and adjustments")
    line_109: float | None = _line("109 net tax")
    line_110: float | None = _line("110 instalments and other credits paid")
    line_111: float | None = _line("111 rebates")
    line_112: float | None = _line("112 total other credits")
    line_205: float | None = _line("205 GST/HST due on taxable real property purchases")
    line_405: float | None = _line("405 other GST/HST to self-assess")
    line_113a: float | None = _line("113A balance (109 - 112)")
    line_113b: float | None = _line("113B total other debits")
    line_113c: float | None = _line("113C balance (113A + 113B)")
    line_114: float | None = _line("114 refund claimed")
    line_115: float | None = _line("115 balance owing")

    def apex_body(self) -> dict[str, Any]:
        return {
            number: getattr(self, field)
            for number, field in _LINE_FIELDS.items()
            if field in self.model_fields_set
        }


class Instalment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paid_date: date = Field(..., description="Date the instalment was paid.")
    amount: float = Field(..., ge=0, description="Amount paid, CAD.")


class ListPeriodsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)


class GetPeriodInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    period_end: date = Field(..., description="Last day of the reporting period.")


class ImportReturnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    document: TaxDocument = Field(
        ..., description="The filed GST34 return or CRA notice of assessment (PDF or image)."
    )
    period_end: date | None = Field(
        None,
        description=(
            "Last day of the period the document is for. Optional: it is read from the "
            "document, and a mismatch is refused."
        ),
    )
    replace: bool = Field(
        False,
        description=(
            "Overwrite figures already stored for that period (imported or manual). Only when "
            "the user asked; a finalized period is never replaced."
        ),
    )


class UpdatePeriodInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    period_end: date = Field(..., description="Last day of the stored reporting period.")
    lines: GstLines | None = Field(None, description="Line amounts to set (only those given).")
    instalments: list[Instalment] | None = Field(
        None,
        max_length=24,
        description="Replaces the period's recorded instalments and sets line 110 to their sum.",
    )
    notes: str | None = Field(None, max_length=2000)
    payment_date: date | None = Field(
        None,
        description=(
            "Date the balance owing was paid (null clears it). A paid balance owing is recorded "
            "as a remittance in Apex."
        ),
    )

    @model_validator(mode="after")
    def _something_changes(self) -> UpdatePeriodInput:
        if not self.model_fields_set - {"workspace_id", "period_end"}:
            raise ValueError("give at least one change")
        return self

    def apex_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if self.lines is not None:
            body["lines"] = self.lines.apex_body()
        if self.instalments is not None:
            body["instalments"] = [
                {"paidDate": i.paid_date.isoformat(), "amount": i.amount} for i in self.instalments
            ]
        if "notes" in self.model_fields_set:
            body["notes"] = self.notes
        if "payment_date" in self.model_fields_set:
            body["paymentDate"] = self.payment_date.isoformat() if self.payment_date else None
        return body


class GenerateDraftInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    period_start: date = Field(..., description="First day of the reporting period.")
    period_end: date = Field(..., description="Last day of the reporting period.")

    @model_validator(mode="after")
    def _ordered(self) -> GenerateDraftInput:
        if self.period_end < self.period_start:
            raise ValueError("period_end cannot be before period_start")
        if (self.period_end - self.period_start).days + 1 > 366:
            raise ValueError("a reporting period is at most one year")
        return self


class ExportPdfInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: str = Field(..., description=WORKSPACE_ID_DESC)
    period_end: date = Field(..., description="Last day of the stored reporting period.")


def _creds(ctx: CallContext, workspace_id: str, scope: str):
    return apex_credentials(
        get_settings(), ctx, scopes=[scope], workspace_id=workspace_id, capability=CAP_GST_RETURNS
    )


def list_periods(args: ListPeriodsInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_GST_READ),
        "GET",
        "/api/gst-returns/periods",
    )


def get_period(args: GetPeriodInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_GST_READ),
        "GET",
        f"/api/gst-returns/periods/{args.period_end.isoformat()}",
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
    if args.period_end is not None:
        fields["periodEnd"] = args.period_end.isoformat()
    if args.replace:
        fields["replace"] = "true"
    return apex_upload(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_GST_WRITE),
        "/api/gst-returns/import",
        filename=doc.fileName or staged.filename,
        mime_type=staged.mime_type,
        data=staged.data,
        fields=fields,
    )


def update_period(args: UpdatePeriodInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_GST_WRITE),
        "PATCH",
        f"/api/gst-returns/periods/{args.period_end.isoformat()}",
        json=args.apex_body(),
    )


def generate_draft(args: GenerateDraftInput, ctx: CallContext, session: Session) -> Any:
    return apex_call(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_GST_WRITE),
        "POST",
        "/api/gst-returns/periods/draft",
        json={
            "periodStart": args.period_start.isoformat(),
            "periodEnd": args.period_end.isoformat(),
        },
    )


def export_pdf(args: ExportPdfInput, ctx: CallContext, session: Session) -> Any:
    data, content_type = apex_download(
        get_settings(),
        _creds(ctx, args.workspace_id, SCOPE_GST_READ),
        f"/api/gst-returns/periods/{args.period_end.isoformat()}/pdf",
    )
    if not content_type.startswith("application/pdf"):
        raise ToolError("provider_error", "Apex did not return a PDF.")
    filename = f"GST-HST-draft-{args.period_end.isoformat()}.pdf"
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


def _update_preview(args: UpdatePeriodInput) -> str:
    parts: list[str] = []
    if args.lines is not None:
        parts.append(
            "set lines "
            + ", ".join(n for n, f in _LINE_FIELDS.items() if f in args.lines.model_fields_set)
        )
    if args.instalments is not None:
        parts.append(f"replace the recorded instalments with {len(args.instalments)} item(s)")
    if "payment_date" in args.model_fields_set:
        parts.append("change the payment date")
    if "notes" in args.model_fields_set:
        parts.append("change the notes")
    return (
        f"Correct the stored GST/HST period ending {args.period_end.isoformat()} in Apex: "
        f"{'; '.join(parts)}? Editing a generated draft's figures makes it a manual period that "
        "regenerating will not overwrite."
    )


def register(registry) -> None:
    """Register the Apex GST/HST return tools."""
    common = {"provider": TRANSACTIONS_PROVIDER, "required_capability": CAP_GST_RETURNS}
    registry.add(
        ToolSpec(
            name="apex_gst_list_periods",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "List the GST/HST return periods stored in an incorporated Business workspace: "
                "period dates, filing frequency, status (DRAFT/FINALIZED), source (IMPORTED from "
                "a filed return, GENERATED draft, or MANUAL), net tax (line 109), refund claimed "
                "(114) or balance owing (115), due date and payment date. "
                + _WORKFLOW
                + " "
                + _NOT_FILED
            ),
            input_model=ListPeriodsInput,
            handler=list_periods,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_gst_get_period",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "One stored GST/HST period's full working papers: every GST34 line (101 to 115), "
                "filing method (regular or quick, with the rate), province, due date, payment "
                "date, instalments, tie-out checks (105 = 103 + 104, 108 = 106 + 107, "
                "109 = 105 - 108, 113A/113C math) and the draft's checklist of what still needs "
                "a person (action items first). Tell the user every action and check item. "
                + _NOT_FILED
            ),
            input_model=GetPeriodInput,
            handler=get_period,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_gst_import_return",
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Import a filed GST/HST return (GST34) or a CRA notice of assessment (PDF or "
                "image) into Apex. Apex reads the period and the line amounts only (business "
                "and account numbers are ignored and never stored) and returns tieOuts. If a "
                "tie-out fails, compare with the document and fix it with apex_gst_update_period. "
                "Send the file as a file_ref from an email attachment or Drive download (best) "
                "or inline base64. A period that already holds imported or manual figures is "
                "refused unless replace=true, which you set only when the user asked; a "
                "finalized period is never replaced. " + _NOT_FILED
            ),
            input_model=ImportReturnInput,
            handler=import_return,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_gst_update_period",
            risk=RiskLevel.MUTATING,
            description=(
                "Correct a stored GST/HST period: set or clear GST34 lines, replace the recorded "
                "instalments (line 110), set the payment date or notes. Only what you pass "
                "changes; a finalized period is refused. On a generated draft the totals follow "
                "the inputs; on an imported or manual period pass the printed totals too and use "
                "tieOuts to see what is off. " + _NOT_FILED
            ),
            input_model=UpdatePeriodInput,
            handler=update_period,
            preview_builder=_update_preview,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_gst_generate_draft",
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Build or refresh the draft GST/HST return for a reporting period from the "
                "business's own data: line 101 from invoices issued in the period (before tax, "
                "in CAD; zero-rated foreign-currency clients count in 101 and add no 103), 103 "
                "from the GST/HST charged on them, 106 from the GST/HST in approved and pending "
                "business expenses (business share only, meals at 50%), 110 from recorded "
                "instalments, with the quick method applied when the business uses it. Returns "
                "a checklist of what is missing: expenses with no receipt or tax amount, "
                "invoices with no tax treatment, foreign-currency items with no CAD conversion. "
                "It saves a DRAFT period and replaces only an earlier generated draft, never "
                "imported, manual or finalized figures. Walk the user through the checklist. "
                + _NOT_FILED
            ),
            input_model=GenerateDraftInput,
            handler=generate_draft,
            **common,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_gst_export_pdf",
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "Export a stored GST/HST period as PDF working papers (period, method, due "
                "date, GST34 lines, tie-outs, checklist), every page stamped 'DRAFT - not "
                "filed'. Returns a file_ref (valid 15 minutes) to hand to a Drive or email "
                "tool; the file never passes through the model. " + _NOT_FILED
            ),
            input_model=ExportPdfInput,
            handler=export_pdf,
            **common,
        )
    )
