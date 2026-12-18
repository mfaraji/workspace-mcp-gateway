"""Apex corporate tax tools: request mapping, scopes, file handling, tiers and audit."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime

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
        calls.append({"kind": "call", "method": method, "path": path, "json": json})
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
