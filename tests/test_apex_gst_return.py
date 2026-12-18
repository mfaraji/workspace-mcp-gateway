"""Apex GST/HST return tools: request mapping, scopes, file handling, tiers, audit."""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from gateway.audit.log import summarize_input
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import gst_return as gst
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

    monkeypatch.setattr(gst, "get_settings", lambda: None)
    monkeypatch.setattr(gst, "apex_call", fake_call)
    monkeypatch.setattr(gst, "apex_upload", fake_upload)
    monkeypatch.setattr(gst, "apex_download", fake_download)
    monkeypatch.setattr(gst, "apex_credentials", fake_credentials)
    return calls


def _specs():
    registry = ToolRegistry()
    gst.register(registry)
    return {spec.name: spec for spec in registry._specs}


def test_reads_use_the_gst_read_scope_and_capability(sent):
    gst.list_periods(gst.ListPeriodsInput(workspace_id="w1"), _ctx(), None)
    gst.get_period(
        gst.GetPeriodInput(workspace_id="w1", period_end=date(2026, 9, 30)), _ctx(), None
    )
    assert [c["path"] for c in sent] == [
        "/api/gst-returns/periods",
        "/api/gst-returns/periods/2026-09-30",
    ]
    assert all(c["scopes"] == ["apex:gst.read"] for c in sent.credentials)
    assert all(c["capability"] == "gstReturns" for c in sent.credentials)
    assert all(c["workspace_id"] == "w1" for c in sent.credentials)


def test_import_sends_inline_pdf_with_period_and_replace(sent):
    args = gst.ImportReturnInput(
        workspace_id="w1",
        period_end=date(2026, 9, 30),
        replace=True,
        document={
            "fileName": "gst.pdf",
            "contentMimeType": "application/pdf",
            "base64Content": base64.b64encode(PDF).decode(),
        },
    )
    gst.import_return(args, _ctx(), None)
    (call,) = sent
    assert call["kind"] == "upload" and call["path"] == "/api/gst-returns/import"
    assert call["data"] == PDF
    assert call["fields"] == {"periodEnd": "2026-09-30", "replace": "true"}
    assert sent.credentials[0]["scopes"] == ["apex:gst.write"]


def test_import_takes_a_file_ref_and_rejects_other_types(sent, monkeypatch):
    staged = StagedContent(filename="r.pdf", mime_type="application/pdf", data=PDF, sha256="x")
    monkeypatch.setattr(gst, "take", lambda session, user_id, ref: staged)
    gst.import_return(
        gst.ImportReturnInput(workspace_id="w1", document={"file_ref": "abc"}), _ctx(), None
    )
    assert sent[0]["fields"] == {}
    bad = StagedContent(filename="a.zip", mime_type="application/zip", data=b"x", sha256="x")
    monkeypatch.setattr(gst, "take", lambda session, user_id, ref: bad)
    with pytest.raises(ToolError):
        gst.import_return(
            gst.ImportReturnInput(workspace_id="w1", document={"file_ref": "abc"}), _ctx(), None
        )


def test_update_sends_only_what_was_set_keyed_by_gst34_line(sent):
    args = gst.UpdatePeriodInput(
        workspace_id="w1",
        period_end=date(2026, 9, 30),
        lines={"line_106": 12.5, "line_113a": 7, "line_104": None},
        instalments=[{"paid_date": date(2026, 8, 1), "amount": 100}],
        payment_date=date(2026, 10, 20),
    )
    gst.update_period(args, _ctx(), None)
    (call,) = sent
    assert call["method"] == "PATCH"
    assert call["path"] == "/api/gst-returns/periods/2026-09-30"
    assert call["json"] == {
        "lines": {"104": None, "106": 12.5, "113A": 7},
        "instalments": [{"paidDate": "2026-08-01", "amount": 100}],
        "paymentDate": "2026-10-20",
    }
    assert sent.credentials[0]["scopes"] == ["apex:gst.write"]


def test_update_validates():
    with pytest.raises(ValidationError):
        gst.UpdatePeriodInput(workspace_id="w", period_end=date(2026, 9, 30))
    with pytest.raises(ValidationError):
        gst.UpdatePeriodInput(workspace_id="w", period_end=date(2026, 9, 30), lines={"line_999": 1})
    with pytest.raises(ValidationError):  # no business number or other identifier field exists
        gst.UpdatePeriodInput(
            workspace_id="w", period_end=date(2026, 9, 30), business_number="123456789"
        )


def test_generate_draft_posts_the_period_with_write_scope(sent):
    gst.generate_draft(
        gst.GenerateDraftInput(
            workspace_id="w1", period_start=date(2026, 7, 1), period_end=date(2026, 9, 30)
        ),
        _ctx(),
        None,
    )
    assert sent[0]["method"] == "POST"
    assert sent[0]["path"] == "/api/gst-returns/periods/draft"
    assert sent[0]["json"] == {"periodStart": "2026-07-01", "periodEnd": "2026-09-30"}
    assert sent.credentials[0]["scopes"] == ["apex:gst.write"]


def test_generate_draft_rejects_bad_periods():
    with pytest.raises(ValidationError):
        gst.GenerateDraftInput(
            workspace_id="w", period_start=date(2026, 9, 30), period_end=date(2026, 7, 1)
        )
    with pytest.raises(ValidationError):
        gst.GenerateDraftInput(
            workspace_id="w", period_start=date(2025, 1, 1), period_end=date(2026, 6, 1)
        )


def test_export_stages_the_pdf_and_returns_only_a_handle(sent, monkeypatch):
    staged: dict = {}

    def fake_stage(session, user_id, **kwargs):
        staged.update(kwargs)
        return "ref-1", datetime(2026, 12, 18, tzinfo=UTC)

    monkeypatch.setattr(gst, "stage", fake_stage)
    result = gst.export_pdf(
        gst.ExportPdfInput(workspace_id="w1", period_end=date(2026, 9, 30)), _ctx(), None
    )
    assert sent[0]["path"] == "/api/gst-returns/periods/2026-09-30/pdf"
    assert staged["filename"] == "GST-HST-draft-2026-09-30.pdf"
    assert result["file_ref"] == "ref-1"
    assert "data" not in result and PDF.decode() not in str(result)
    assert sent.credentials[0]["scopes"] == ["apex:gst.read"]


def test_export_refuses_a_non_pdf(sent, monkeypatch):
    monkeypatch.setattr(gst, "apex_download", lambda *a, **k: (b"<html>", "text/html"))
    with pytest.raises(ToolError):
        gst.export_pdf(
            gst.ExportPdfInput(workspace_id="w1", period_end=date(2026, 9, 30)), _ctx(), None
        )


def test_tiers_and_capability():
    specs = _specs()
    assert set(specs) == {
        "apex_gst_list_periods",
        "apex_gst_get_period",
        "apex_gst_import_return",
        "apex_gst_update_period",
        "apex_gst_generate_draft",
        "apex_gst_export_pdf",
    }
    for name in ("apex_gst_list_periods", "apex_gst_get_period", "apex_gst_export_pdf"):
        assert specs[name].risk is RiskLevel.READ
    assert specs["apex_gst_import_return"].default_tier is RiskTier.LOW
    assert specs["apex_gst_generate_draft"].default_tier is RiskTier.LOW
    assert specs["apex_gst_update_period"].default_tier is RiskTier.MEDIUM
    assert all(s.required_capability == "gstReturns" for s in specs.values())


def test_every_description_says_working_papers_only_and_a_person_files():
    for spec in _specs().values():
        text = spec.description
        assert "working papers only" in text
        assert "nothing is sent to the CRA" in text
        assert "a person" in text and "files the return" in text


def test_update_preview_names_the_lines():
    args = gst.UpdatePeriodInput(
        workspace_id="w", period_end=date(2026, 9, 30), lines={"line_106": 1, "line_113a": 2}
    )
    text = gst._update_preview(args)
    assert "106" in text and "113A" in text and "2026-09-30" in text


def test_audit_records_workspace_dates_and_flag_only():
    summary = summarize_input(
        "apex_gst_import_return",
        {
            "workspace_id": "w1",
            "period_end": "2026-09-30",
            "replace": True,
            "document": {"base64Content": "AAAA", "fileName": "gst.pdf"},
        },
    )
    assert summary == "period_end='2026-09-30', replace=True, workspace_id='w1'"
    update = summarize_input(
        "apex_gst_update_period",
        {
            "workspace_id": "w1",
            "period_end": "2026-09-30",
            "lines": {"106": 9},
            "notes": "x",
            "payment_date": "2026-10-01",
        },
    )
    assert "106" not in update and "notes" not in update and "payment" not in update
