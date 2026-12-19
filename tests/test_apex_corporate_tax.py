"""Apex corporate tax tools: request mapping, scopes, file handling, tiers and audit."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from gateway.audit.log import summarize_input
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import corporate_tax as tax
from gateway.providers.base import CallContext, RiskLevel, RiskTier
from gateway.providers.registry import ToolError, ToolRegistry
from gateway.storage.staged_files import StagedContent

PDF = b"%PDF-1.4 fake"


def _ctx() -> CallContext:
    return CallContext(user_id=uuid.uuid4(), external_user_id="user-1", request_id="req-1")


@pytest.fixture
def sent(monkeypatch):
    calls = type("Sent", (list,), {})()
    creds: list[dict] = []
    calls.credentials = creds

    def fake_call(settings, c, method, path, params=None, json=None):
        calls.append(
            {"kind": "call", "method": method, "path": path, "json": json, "params": params}
        )
        return {"ok": True}

    def fake_upload(settings, c, path, **kwargs):
        calls.append({"kind": "upload", "path": path, **kwargs})
        return {"imported": {}}

    def fake_download(settings, c, path):
        calls.append({"kind": "download", "path": path})
        return PDF, "application/pdf"

    def fake_credentials(settings, ctx, **kwargs):
        creds.append(kwargs)
        return apex_client.ApexCredentials("tok", {})

    monkeypatch.setattr(tax, "get_settings", lambda: None)
    monkeypatch.setattr(tax, "apex_call", fake_call)
    monkeypatch.setattr(tax, "apex_upload", fake_upload)
    monkeypatch.setattr(tax, "apex_download", fake_download)
    monkeypatch.setattr(tax, "apex_credentials", fake_credentials)
    return calls


def _specs():
    registry = ToolRegistry()
    tax.register(registry)
    return {spec.name: spec for spec in registry._specs}


def test_reads_use_the_tax_read_scope_and_capability(sent):
    tax.list_years(tax.ListYearsInput(workspace_id="w1"), _ctx(), None)
    tax.get_year(tax.GetYearInput(workspace_id="w1", year=2025), _ctx(), None)
    assert [c["path"] for c in sent] == [
        "/api/corporate-tax/years",
        "/api/corporate-tax/years/2025",
    ]
    assert all(c["scopes"] == ["apex:tax.read"] for c in sent.credentials)
    assert all(c["capability"] == "corporateTaxYears" for c in sent.credentials)


def test_import_sends_inline_pdf_as_multipart_with_flags(sent):
    args = tax.ImportReturnInput(
        workspace_id="w1",
        year=2024,
        replace=True,
        document={
            "fileName": "t2-2024.pdf",
            "contentMimeType": "application/pdf",
            "base64Content": base64.b64encode(PDF).decode(),
        },
    )
    tax.import_return(args, _ctx(), None)
    (call,) = sent
    assert call["kind"] == "upload"
    assert call["path"] == "/api/corporate-tax/import"
    assert call["data"] == PDF
    assert call["mime_type"] == "application/pdf"
    assert call["fields"] == {"year": "2024", "replace": "true"}
    assert sent.credentials[0]["scopes"] == ["apex:tax.write"]


def test_import_takes_a_staged_file_ref_and_rejects_other_types(sent, monkeypatch):
    staged = StagedContent(filename="return.pdf", mime_type="application/pdf", data=PDF, sha256="x")
    monkeypatch.setattr(tax, "take", lambda session, user_id, ref: staged)
    tax.import_return(
        tax.ImportReturnInput(workspace_id="w1", document={"file_ref": "abc"}), _ctx(), None
    )
    assert sent[0]["fields"] == {}
    bad = StagedContent(filename="a.zip", mime_type="application/zip", data=b"x", sha256="x")
    monkeypatch.setattr(tax, "take", lambda session, user_id, ref: bad)
    with pytest.raises(ToolError):
        tax.import_return(
            tax.ImportReturnInput(workspace_id="w1", document={"file_ref": "abc"}), _ctx(), None
        )


def test_document_needs_exactly_one_source():
    with pytest.raises(ValidationError):
        tax.TaxDocument()
    with pytest.raises(ValidationError):
        tax.TaxDocument(file_ref="a", base64Content="b", contentMimeType="application/pdf")
    with pytest.raises(ValidationError):
        tax.TaxDocument(base64Content="b")


def test_update_sends_only_what_was_set(sent):
    args = tax.UpdateYearInput(
        workspace_id="w1",
        year=2025,
        lines=[{"code": 8810, "amount": 1200.5}, {"code": 9270, "description": "Other"}],
        remove_codes=[8999],
        cca=[
            {
                "class_number": "8",
                "opening_ucc": 100,
                "additions": 0,
                "disposals": 0,
                "cca_claimed": 20,
            }
        ],
        tax_attributes={"instalmentsPaid": 500},
    )
    tax.update_year(args, _ctx(), None)
    (call,) = sent
    assert call["method"] == "PATCH"
    assert call["path"] == "/api/corporate-tax/years/2025"
    assert call["json"] == {
        "lines": [{"code": 8810, "amount": 1200.5}, {"code": 9270, "description": "Other"}],
        "removeCodes": [8999],
        "cca": [
            {
                "classNumber": "8",
                "openingUcc": 100,
                "additions": 0,
                "disposals": 0,
                "ccaClaimed": 20,
            }
        ],
        "taxAttributes": {"instalmentsPaid": 500},
    }
    assert sent.credentials[0]["scopes"] == ["apex:tax.write"]


def test_update_carries_the_tax_figures_printed_on_a_filed_return(sent):
    """Reported tax stays separate from Apex's calculation, and a refund keeps its sign."""
    args = tax.UpdateYearInput(
        workspace_id="w1",
        year=2024,
        tax_attributes={
            "taxableIncome": 79000,
            "federalTaxPayable": 7000,
            "provincialTaxPayable": 2638,
            "totalTaxPayable": 9638,
            "balanceOwing": -12,
        },
    )
    tax.update_year(args, _ctx(), None)
    (call,) = sent
    assert call["json"]["taxAttributes"] == {
        "taxableIncome": 79000,
        "federalTaxPayable": 7000,
        "provincialTaxPayable": 2638,
        "totalTaxPayable": 9638,
        "balanceOwing": -12,
    }


def test_update_validates():
    with pytest.raises(ValidationError):
        tax.UpdateYearInput(workspace_id="w", year=2025)
    with pytest.raises(ValidationError):
        tax.UpdateYearInput(workspace_id="w", year=2025, tax_attributes={"madeUp": 1})
    with pytest.raises(ValidationError):
        tax.UpdateYearInput(workspace_id="w", year=1999, notes="x")


def test_generate_draft_posts_with_write_scope(sent):
    tax.generate_draft(tax.GenerateDraftInput(workspace_id="w1", year=2025), _ctx(), None)
    assert sent[0]["method"] == "POST"
    assert sent[0]["path"] == "/api/corporate-tax/years/2025/draft"
    assert sent.credentials[0]["scopes"] == ["apex:tax.write"]


def test_export_stages_the_pdf_and_returns_only_a_handle(sent, monkeypatch):
    staged: dict = {}

    def fake_stage(session, user_id, **kwargs):
        staged.update(kwargs)
        return "ref-1", datetime(2026, 12, 18, tzinfo=UTC)

    monkeypatch.setattr(tax, "stage", fake_stage)
    result = tax.export_pdf(tax.ExportPdfInput(workspace_id="w1", year=2025), _ctx(), None)
    assert sent[0]["path"] == "/api/corporate-tax/years/2025/pdf"
    assert staged["data"] == PDF and staged["mime_type"] == "application/pdf"
    assert result["file_ref"] == "ref-1"
    assert "data" not in result and PDF.decode() not in str(result)
    assert sent.credentials[0]["scopes"] == ["apex:tax.read"]


def test_export_refuses_a_non_pdf(sent, monkeypatch):
    monkeypatch.setattr(tax, "apex_download", lambda *a, **k: (b"<html>", "text/html"))
    with pytest.raises(ToolError):
        tax.export_pdf(tax.ExportPdfInput(workspace_id="w1", year=2025), _ctx(), None)


def test_tiers():
    specs = _specs()
    for name in ("apex_tax_list_years", "apex_tax_get_year", "apex_tax_export_pdf"):
        assert specs[name].risk is RiskLevel.READ
    assert specs["apex_tax_import_return"].default_tier is RiskTier.LOW
    assert specs["apex_tax_generate_draft"].default_tier is RiskTier.LOW
    assert specs["apex_tax_update_year"].default_tier is RiskTier.MEDIUM
    assert all(s.required_capability == "corporateTaxYears" for s in specs.values())


def test_update_preview_names_the_codes():
    args = tax.UpdateYearInput(
        workspace_id="w", year=2025, lines=[{"code": 8810, "amount": 1}], remove_codes=[9270]
    )
    text = tax._update_preview(args)
    assert "8810" in text and "9270" in text and "2025" in text


def test_audit_records_workspace_year_and_flag_only():
    summary = summarize_input(
        "apex_tax_import_return",
        {
            "workspace_id": "w1",
            "year": 2024,
            "replace": True,
            "document": {"base64Content": "AAAA", "fileName": "t2.pdf"},
        },
    )
    assert summary == "replace=True, workspace_id='w1', year=2024"
    update = summarize_input(
        "apex_tax_update_year",
        {"workspace_id": "w1", "year": 2025, "lines": [{"code": 8810, "amount": 9}], "notes": "x"},
    )
    assert "amount" not in update and "notes" not in update and "8810" not in update


# --- fiscal year dates, create-by-update, the import upload route ----------------------------


def test_update_creates_or_redates_a_year_with_its_dates(sent):
    args = tax.UpdateYearInput(
        workspace_id="w1",
        year=2025,
        lines=[{"code": 8000, "amount": 100000}, {"code": 8299, "amount": 100000}],
        fiscal_year_start=date(2024, 12, 2),
        fiscal_year_end=date(2025, 12, 1),
    )
    tax.update_year(args, _ctx(), None)
    (call,) = sent
    assert call["method"] == "PATCH" and call["path"] == "/api/corporate-tax/years/2025"
    assert call["json"]["fiscalYearStart"] == "2024-12-02"
    assert call["json"]["fiscalYearEnd"] == "2025-12-01"
    # totals go through as reported lines, like any other line
    assert {"code": 8299, "amount": 100000} in call["json"]["lines"]


def test_dates_alone_are_a_valid_update_and_must_come_as_a_pair_in_the_right_year():
    tax.UpdateYearInput(
        workspace_id="w",
        year=2025,
        fiscal_year_start=date(2024, 12, 2),
        fiscal_year_end=date(2025, 12, 1),
    )
    with pytest.raises(ValidationError):
        tax.UpdateYearInput(workspace_id="w", year=2025, fiscal_year_end=date(2025, 12, 1))
    with pytest.raises(ValidationError):  # the end must fall in the labelled year
        tax.UpdateYearInput(
            workspace_id="w",
            year=2025,
            fiscal_year_start=date(2025, 12, 2),
            fiscal_year_end=date(2026, 12, 1),
        )
    with pytest.raises(ValidationError):
        tax.UpdateYearInput(
            workspace_id="w",
            year=2025,
            fiscal_year_start=date(2025, 12, 2),
            fiscal_year_end=date(2025, 1, 1),
        )


def test_generate_draft_sends_the_dates_only_when_given(sent):
    tax.generate_draft(tax.GenerateDraftInput(workspace_id="w1", year=2025), _ctx(), None)
    assert sent[0]["json"] is None
    tax.generate_draft(
        tax.GenerateDraftInput(
            workspace_id="w1",
            year=2025,
            fiscal_year_start=date(2024, 12, 2),
            fiscal_year_end=date(2025, 12, 1),
        ),
        _ctx(),
        None,
    )
    assert sent[1]["json"] == {"fiscalYearStart": "2024-12-02", "fiscalYearEnd": "2025-12-01"}


def test_import_can_override_the_printed_dates(sent):
    args = tax.ImportReturnInput(
        workspace_id="w1",
        document={
            "contentMimeType": "application/pdf",
            "base64Content": base64.b64encode(PDF).decode(),
        },
        fiscal_year_start=date(2024, 12, 2),
        fiscal_year_end=date(2025, 12, 1),
    )
    tax.import_return(args, _ctx(), None)
    assert sent[0]["fields"] == {"fiscalYearStart": "2024-12-02", "fiscalYearEnd": "2025-12-01"}


def test_new_tools_are_registered_and_describe_totals_dates_and_create():
    specs = _specs()
    update = specs["apex_tax_update_year"].description
    assert "create it when none is stored" in update and "never added into any sum" in update
    assert "recomputed after every update" in update
    for name in ("apex_tax_create_import_upload", "apex_tax_complete_import_upload"):
        assert specs[name].default_tier is RiskTier.LOW
        assert specs[name].required_capability == "corporateTaxYears"
        assert "nothing is sent to the CRA" in specs[name].description
    assert "fiscalYearStart" in specs["apex_tax_get_year"].description
    assert "fiscalYearStart" in specs["apex_tax_list_years"].description


def test_audit_keeps_dates_but_not_amounts():
    out = summarize_input(
        "apex_tax_update_year",
        {
            "workspace_id": "w1",
            "year": 2025,
            "fiscal_year_start": "2024-12-02",
            "fiscal_year_end": "2025-12-01",
            "lines": [{"code": 8299, "amount": 5}],
        },
    )
    assert "2024-12-02" in out and "2025-12-01" in out and "8299" not in out and "amount" not in out


# --- computed vs claimed, line detail, preview ----------------------------------------------


def test_get_year_leaves_the_comparison_to_apex_unless_told(sent):
    """Unset sends nothing, so Apex compares a draft by default; true/false force it."""
    tax.get_year(tax.GetYearInput(workspace_id="w1", year=2025), _ctx(), None)
    tax.get_year(
        tax.GetYearInput(workspace_id="w1", year=2025, compare_with_bookkeeping=True), _ctx(), None
    )
    tax.get_year(
        tax.GetYearInput(workspace_id="w1", year=2025, compare_with_bookkeeping=False), _ctx(), None
    )
    assert [c["params"] for c in sent] == [None, {"compare": "true"}, {"compare": "false"}]
    assert [c["path"] for c in sent] == ["/api/corporate-tax/years/2025"] * 3


def test_line_detail_is_a_read_on_the_line_route(sent):
    spec = _specs()["apex_tax_get_line_detail"]
    assert spec.risk is RiskLevel.READ
    out = tax.get_line_detail(
        tax.GetLineDetailInput(workspace_id="w1", year=2025, code=8523), _ctx(), None
    )
    assert out == {"ok": True}
    assert sent[0]["method"] == "GET"
    assert sent[0]["path"] == "/api/corporate-tax/years/2025/lines/8523"
    assert sent.credentials[0]["scopes"] == ["apex:tax.read"]
    assert sent.credentials[0]["capability"] == "corporateTaxYears"


def test_line_detail_rejects_a_non_gifi_code():
    for bad in (999, 10000):
        with pytest.raises(ValidationError):
            tax.GetLineDetailInput(workspace_id="w1", year=2025, code=bad)
    with pytest.raises(ValidationError):
        tax.GetLineDetailInput(workspace_id="w1", year=2025, code=8523, extra=1)


def test_preview_is_a_read_that_stores_nothing(sent):
    spec = _specs()["apex_tax_preview_draft"]
    assert spec.risk is RiskLevel.READ
    tax.preview_draft(tax.PreviewDraftInput(workspace_id="w1", year=2026), _ctx(), None)
    assert sent[0]["method"] == "GET"
    assert sent[0]["path"] == "/api/corporate-tax/years/2026/draft-preview"
    assert sent.credentials[0]["scopes"] == ["apex:tax.read"]
    with pytest.raises(ValidationError):
        tax.PreviewDraftInput(workspace_id="w1", year=2026, fiscal_year_start=date(2025, 12, 2))


def test_claimed_amount_reason_and_reset_reach_apex_under_apex_names(sent):
    args = tax.UpdateYearInput(
        workspace_id="w1",
        year=2026,
        lines=[
            {"code": 8523, "claimed_amount": 120.5, "override_reason": "personal meals removed"},
            {"code": 8760, "reset_to_computed": True},
            {"code": 8000, "amount": 500},
        ],
    )
    tax.update_year(args, _ctx(), None)
    assert sent[0]["json"]["lines"] == [
        {"code": 8523, "claimedAmount": 120.5, "overrideReason": "personal meals removed"},
        {"code": 8760, "resetToComputed": True},
        {"code": 8000, "amount": 500},  # backward compatible: `amount` still works
    ]


def test_a_claim_cannot_contradict_itself():
    with pytest.raises(ValidationError, match="differ"):
        tax.TaxLine(code=8000, amount=1, claimed_amount=2)
    tax.TaxLine(code=8000, amount=1, claimed_amount=1)
    with pytest.raises(ValidationError, match="reset_to_computed"):
        tax.TaxLine(code=8000, reset_to_computed=True, claimed_amount=5)
    with pytest.raises(ValidationError, match="reset_to_computed"):
        tax.TaxLine(code=8000, reset_to_computed=True, override_reason="x")


def test_update_preview_names_claims_and_resets_apart():
    args = tax.UpdateYearInput(
        workspace_id="w1",
        year=2026,
        lines=[
            {"code": 8523, "claimed_amount": 1, "override_reason": "r"},
            {"code": 8760, "reset_to_computed": True},
        ],
    )
    text = tax._update_preview(args)
    assert "claimed amount of GIFI lines 8523" in text
    assert "reset GIFI lines 8760 to the computed amount" in text
    assert "never replaced" in text


def test_new_tax_assumptions_are_accepted_and_sent_only_when_set(sent):
    tax.update_year(
        tax.UpdateYearInput(
            workspace_id="w1",
            year=2026,
            tax_attributes={
                "isCcpc": True,
                "province": "ON",
                "businessLimitAllocated": 250000,
                "incomeClassOverrides": {"8090": "INTEREST"},
                "capitalContributions": 100,
                "shareholderLoan": -50,
                "gstHstPayable": 0,
            },
        ),
        _ctx(),
        None,
    )
    assert sent[0]["json"]["taxAttributes"] == {
        "isCcpc": True,
        "province": "ON",
        "businessLimitAllocated": 250000,
        "incomeClassOverrides": {"8090": "INTEREST"},
        "capitalContributions": 100,
        "shareholderLoan": -50,
        "gstHstPayable": 0,
    }
    with pytest.raises(ValidationError):
        tax.TaxAttributes(incomeClassOverrides={"8090": "SALARY"})
    with pytest.raises(ValidationError):
        tax.TaxAttributes(notAField=1)


def test_the_new_tools_are_discoverable_with_contracts_in_their_schemas():
    from gateway.providers.registry import published_schema

    specs = _specs()
    for name in ("apex_tax_get_line_detail", "apex_tax_preview_draft"):
        schema = published_schema(specs[name])
        assert {"workspace_id", "year"} <= set(schema["properties"])
        assert "confirmation_token" not in schema["properties"]  # read tools
    update = published_schema(specs["apex_tax_update_year"])
    line = update["properties"]["lines"]["items"]["properties"]
    assert {"amount", "claimed_amount", "override_reason", "reset_to_computed"} <= set(line)
    assert "confirmation_token" in update["properties"]
    get_year_text = specs["apex_tax_get_year"].description
    for word in (
        "computed_amount",
        "claimed_amount",
        "variance",
        "override_reason",
        "expense_count",
    ):
        assert word in get_year_text
    assert "amount" in get_year_text  # alias kept
    for name, spec in specs.items():
        if name != "apex_tax_list_years":
            assert "CRA" in spec.description  # working papers only, never implies filing


def test_audit_never_records_figures_reasons_or_codes_beyond_the_whitelist():
    out = summarize_input(
        "apex_tax_update_year",
        {
            "workspace_id": "w1",
            "year": 2026,
            "lines": [{"code": 8523, "claimed_amount": 9, "override_reason": "private note"}],
        },
    )
    assert out == "workspace_id='w1', year=2026"
    detail = summarize_input(
        "apex_tax_get_line_detail", {"workspace_id": "w1", "year": 2025, "code": 8523}
    )
    assert sorted(detail.split(", ")) == ["code=8523", "workspace_id='w1'", "year=2025"]


# --- category -> GIFI mapping -----------------------------------------------------------------


def test_list_category_gifi_is_a_read_on_the_category_route(sent):
    spec = _specs()["apex_list_category_gifi"]
    assert spec.risk is RiskLevel.READ
    tax.list_category_gifi(tax.ListCategoryGifiInput(workspace_id="w1"), _ctx(), None)
    assert sent[0]["method"] == "GET"
    assert sent[0]["path"] == "/api/corporate-tax/category-gifi"
    assert sent.credentials[0]["scopes"] == ["apex:tax.read"]
    assert sent.credentials[0]["capability"] == "corporateTaxYears"


def test_set_category_gifi_is_medium_and_sends_the_code(sent):
    spec = _specs()["apex_set_category_gifi"]
    assert spec.risk is RiskLevel.MUTATING
    assert spec.default_tier is RiskTier.MEDIUM
    tax.set_category_gifi(
        tax.SetCategoryGifiInput(workspace_id="w1", category_id="cat-1", gifi_code=9110),
        _ctx(),
        None,
    )
    assert sent[0]["method"] == "PUT"
    assert sent[0]["path"] == "/api/corporate-tax/category-gifi/cat-1"
    assert sent[0]["json"] == {"gifiCode": 9110}
    assert sent.credentials[0]["scopes"] == ["apex:tax.write"]


def test_set_category_gifi_null_goes_back_to_the_built_in_line(sent):
    tax.set_category_gifi(
        tax.SetCategoryGifiInput(workspace_id="w1", category_id="cat-1", gifi_code=None),
        _ctx(),
        None,
    )
    assert sent[0]["json"] == {"gifiCode": None}


def test_set_category_gifi_requires_a_code_or_an_explicit_null():
    with pytest.raises(ValueError):
        tax.SetCategoryGifiInput(workspace_id="w1", category_id="cat-1")
    with pytest.raises(ValueError):
        tax.SetCategoryGifiInput(workspace_id="w1", category_id="cat-1", gifi_code=12)
    with pytest.raises(ValueError):
        tax.SetCategoryGifiInput(workspace_id="w1", category_id="cat-1", gifi_code=9110, extra="x")


def test_set_category_gifi_never_lets_the_id_change_the_path(sent):
    for bad in ("../years/2025", "a/b", "a?x=1", "a b"):
        with pytest.raises(ToolError):
            tax.set_category_gifi(
                tax.SetCategoryGifiInput(workspace_id="w1", category_id=bad, gifi_code=9110),
                _ctx(),
                None,
            )
    assert sent == []


def test_set_category_gifi_asks_before_it_changes_anything():
    spec = _specs()["apex_set_category_gifi"]
    q = spec.preview_builder(
        tax.SetCategoryGifiInput(workspace_id="w1", category_id="cat-1", gifi_code=9110)
    )
    assert "cat-1" in q and "9110" in q and "CRA" in q
    back = spec.preview_builder(
        tax.SetCategoryGifiInput(workspace_id="w1", category_id="cat-1", gifi_code=None)
    )
    assert "built-in" in back
    for name in ("apex_list_category_gifi", "apex_set_category_gifi"):
        assert "CRA" in _specs()[name].description  # working papers, never a filing


def test_category_gifi_audit_records_ids_and_the_code_only():
    out = summarize_input(
        "apex_set_category_gifi",
        {
            "workspace_id": "w1",
            "category_id": "cat-1",
            "gifi_code": 9110,
            "confirmation_token": "t",
        },
    )
    assert sorted(out.split(", ")) == ["category_id='cat-1'", "gifi_code=9110", "workspace_id='w1'"]
