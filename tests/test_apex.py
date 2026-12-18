"""Tests for the Apex invoicing/timesheet provider."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import httpx
import pytest

from gateway.config import Settings
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import read, write
from gateway.providers.base import CallContext, RiskLevel, RiskTier
from gateway.providers.registry import ToolError, ToolRegistry


def _settings(**overrides) -> Settings:
    base = dict(
        database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
        base_url="http://localhost:8000",
        google_client_id="cid",
        google_client_secret="secret",
        apex_base_url="http://apex.local",
        token_encryption_key="x" * 43 + "=",
        gateway_shared_secret="shared-secret-value",
        trusted_open_webui_origin="https://openwebui.internal",
        session_secret="sess",
    )
    base.update(overrides)
    return Settings(**base)


def _ctx() -> CallContext:
    return CallContext(user_id=uuid.uuid4(), external_user_id="user-1", request_id="req-1")


class _FakeResponse:
    def __init__(self, status_code: int, json_body=None, text: str = ""):
        self.status_code = status_code
        self._json_body = json_body
        self.content = text.encode() if json_body is None else b"x"
        self.text = text

    def json(self):
        return self._json_body


def test_apex_request_sends_bearer_auth_and_returns_json(monkeypatch):
    captured = {}

    def fake_request(method, url, params=None, json=None, headers=None, timeout=None):
        captured.update(method=method, url=url, params=params, json=json, headers=headers)
        return _FakeResponse(200, json_body={"ok": True})

    monkeypatch.setattr(apex_client.httpx, "request", fake_request)

    result = apex_client.apex_request(
        _settings(), "pk_live_test", "GET", "/api/clients", params={"clientId": "c1"}
    )

    assert result == {"ok": True}
    assert captured["method"] == "GET"
    assert captured["url"] == "http://apex.local/api/clients"
    assert captured["headers"] == {"Authorization": "Bearer pk_live_test"}
    assert captured["params"] == {"clientId": "c1"}


@pytest.mark.parametrize(
    "status,expected_code",
    [
        (401, "unauthorized"),
        (403, "forbidden"),
        (404, "not_found"),
        (429, "rate_limited"),
        (500, "provider_error"),
    ],
)
def test_apex_request_classifies_http_errors(monkeypatch, status, expected_code):
    monkeypatch.setattr(
        apex_client.httpx,
        "request",
        lambda *a, **k: _FakeResponse(status, text="boom"),
    )

    with pytest.raises(ToolError) as exc_info:
        apex_client.apex_request(_settings(), "pk_live_test", "GET", "/api/clients")

    assert exc_info.value.error_code == expected_code


def test_apex_request_wraps_transport_errors(monkeypatch):
    def raise_error(*a, **k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(apex_client.httpx, "request", raise_error)

    with pytest.raises(ToolError) as exc_info:
        apex_client.apex_request(_settings(), "pk_live_test", "GET", "/api/clients")

    assert exc_info.value.error_code == "provider_error"


def test_list_timesheets_passes_client_id_filter(monkeypatch):
    captured = {}

    def fake_apex_request(
        settings, api_key, method, path, params=None, json=None, extra_headers=None
    ):
        captured.update(method=method, path=path, params=params)
        return {"timesheets": []}

    monkeypatch.setattr(apex_client, "apex_request", fake_apex_request)
    monkeypatch.setattr(read, "get_settings", lambda: _settings())
    monkeypatch.setattr(
        read, "apex_credentials", lambda *a, **k: apex_client.ApexCredentials("tok")
    )

    args = read.ListTimesheetsInput(workspace_id="w1", client_id="c1")
    result = read.list_timesheets(args, _ctx(), None)

    assert result == {"timesheets": []}
    assert captured == {"method": "GET", "path": "/api/timesheets", "params": {"clientId": "c1"}}


def test_create_invoice_requires_exactly_one_billing_payload():
    with pytest.raises(ValueError):
        write.CreateInvoiceInput(workspace_id="w1", client_id="c1", issue_date="2026-07-31")

    with pytest.raises(ValueError):
        write.CreateInvoiceInput(
            workspace_id="w1",
            client_id="c1",
            issue_date="2026-07-31",
            line_items=[{"description": "Consulting", "quantity": 2, "rate": 150}],
            timesheet={
                "periodStart": "2026-07-01",
                "periodEnd": "2026-07-14",
                "entries": [{"workDate": "2026-07-01", "description": "Work", "hours": 6}],
            },
        )


def test_create_invoice_builds_timesheet_body(monkeypatch):
    captured = {}

    def fake_apex_request(
        settings, api_key, method, path, params=None, json=None, extra_headers=None
    ):
        captured.update(method=method, path=path, json=json)
        return {"id": "inv1"}

    monkeypatch.setattr(apex_client, "apex_request", fake_apex_request)
    monkeypatch.setattr(write, "get_settings", lambda: _settings())
    monkeypatch.setattr(
        write, "apex_credentials", lambda *a, **k: apex_client.ApexCredentials("tok")
    )

    args = write.CreateInvoiceInput(
        workspace_id="w1",
        client_id="c1",
        issue_date="2026-07-31",
        timesheet=write.InlineTimesheetInput(
            period_start="2026-07-01",
            period_end="2026-07-14",
            entries=[
                write.TimesheetEntryInput(
                    work_date="2026-07-01", description="Implementation", hours=6
                )
            ],
        ),
    )
    result = write.create_invoice(args, _ctx(), None)

    assert result == {"id": "inv1"}
    assert captured["method"] == "POST"
    assert captured["path"] == "/api/invoices"
    assert captured["json"] == {
        "clientId": "c1",
        "issueDate": "2026-07-31",
        "timesheet": {
            "periodStart": "2026-07-01",
            "periodEnd": "2026-07-14",
            "notes": None,
            "entries": [{"workDate": "2026-07-01", "description": "Implementation", "hours": 6.0}],
        },
    }


def test_update_timesheet_builds_partial_body(monkeypatch):
    captured = {}

    def fake_apex_request(
        settings, api_key, method, path, params=None, json=None, extra_headers=None
    ):
        captured.update(method=method, path=path, json=json)
        return {"id": "ts1"}

    monkeypatch.setattr(apex_client, "apex_request", fake_apex_request)
    monkeypatch.setattr(write, "get_settings", lambda: _settings())
    monkeypatch.setattr(
        write, "apex_credentials", lambda *a, **k: apex_client.ApexCredentials("tok")
    )

    args = write.UpdateTimesheetInput(workspace_id="w1", timesheet_id="ts1", notes="Updated")
    result = write.update_timesheet(args, _ctx(), None)

    assert result == {"id": "ts1"}
    assert captured == {
        "method": "PUT",
        "path": "/api/timesheets/ts1",
        "json": {"notes": "Updated"},
    }


def _capture_apex(monkeypatch, captured, response):
    def fake_apex_request(
        settings, api_key, method, path, params=None, json=None, extra_headers=None
    ):
        captured.update(method=method, path=path, json=json)
        return response

    monkeypatch.setattr(apex_client, "apex_request", fake_apex_request)
    monkeypatch.setattr(write, "get_settings", lambda: _settings())
    monkeypatch.setattr(
        write, "apex_credentials", lambda *a, **k: apex_client.ApexCredentials("tok")
    )


def test_update_invoice_status_paid_patches_the_invoice(monkeypatch):
    captured = {}
    _capture_apex(monkeypatch, captured, {"id": "inv1", "status": "PAID"})

    args = write.UpdateInvoiceStatusInput(
        workspace_id="w1",
        invoice_id="inv/1",
        status="PAID",
        paid_date="2026-08-05",
        paid_amount=339,
    )
    assert write.update_invoice_status(args, _ctx(), None)["status"] == "PAID"
    assert captured == {
        "method": "PATCH",
        "path": "/api/invoices/inv%2F1",
        "json": {"status": "PAID", "paidDate": "2026-08-05", "paidAmount": 339},
    }
    paid = write.UpdateInvoiceStatusInput(workspace_id="w1", invoice_id="inv1", status="PAID")
    write.update_invoice_status(paid, _ctx(), None)
    assert captured["json"] == {"status": "PAID"}
    assert "full invoice total" in write._invoice_status_preview(paid)


def test_update_invoice_status_sent_emails_the_client(monkeypatch):
    captured = {}
    _capture_apex(monkeypatch, captured, {"id": "inv1", "status": "SENT"})

    sent = write.UpdateInvoiceStatusInput(workspace_id="w1", invoice_id="inv1", status="SENT")
    assert write.update_invoice_status(sent, _ctx(), None)["status"] == "SENT"
    assert captured == {"method": "PATCH", "path": "/api/invoices/inv1", "json": {"status": "SENT"}}
    preview = write._invoice_status_preview(sent)
    assert "SEND" in preview and "email" in preview and "inv1" in preview


def test_update_invoice_status_validation():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        write.UpdateInvoiceStatusInput(
            workspace_id="w1", invoice_id="i", status="SENT", paid_amount=5
        )
    with pytest.raises(ValidationError):
        write.UpdateInvoiceStatusInput(workspace_id="w1", invoice_id="i", status="VOID")


def test_read_and_write_tools_registered_with_expected_risk():
    registry = ToolRegistry()
    read.register(registry)
    write.register(registry)
    specs = {spec.name: spec for spec in registry._specs}

    assert set(specs) == {
        "apex_list_clients",
        "apex_list_timesheets",
        "apex_revenue_summary",
        "apex_get_last_timesheet",
        "apex_create_invoice",
        "apex_create_timesheet",
        "apex_update_invoice_status",
        "apex_update_timesheet",
    }
    assert specs["apex_update_invoice_status"].risk is RiskLevel.MUTATING
    assert specs["apex_update_invoice_status"].required_capability == "invoicing"
    assert specs["apex_update_invoice_status"].default_tier is RiskTier.MEDIUM
    assert specs["apex_list_clients"].risk is RiskLevel.READ
    assert specs["apex_create_invoice"].risk is RiskLevel.MUTATING
    assert specs["apex_update_timesheet"].risk is RiskLevel.MUTATING


def test_revenue_summary_defaults_to_cad_for_every_client(monkeypatch):
    seen = {}

    def fake_creds(settings, ctx, *, scopes, workspace_id, capability):
        seen["creds"] = (scopes, workspace_id, capability)
        return SimpleNamespace(token="t", headers={})

    def fake_call(settings, creds, method, path, *, params=None, json=None):
        seen["call"] = (method, path, params)
        return {"total": 1}

    monkeypatch.setattr(read, "apex_credentials", fake_creds)
    monkeypatch.setattr(read, "apex_call", fake_call)
    monkeypatch.setattr(read, "get_settings", lambda: None)
    args = read.RevenueSummaryInput(workspace_id="w1", period="this_year")
    assert read.revenue_summary(args, None, None) == {"total": 1}
    assert seen["creds"][1:] == ("w1", "invoicing")
    assert seen["call"] == (
        "GET",
        "/api/invoices/revenue",
        {"period": "this_year", "currency": "CAD", "basis": "paid"},
    )


def test_revenue_summary_passes_currency_range_and_client(monkeypatch):
    from datetime import date

    seen = {}
    monkeypatch.setattr(
        read, "apex_credentials", lambda *a, **k: SimpleNamespace(token="t", headers={})
    )
    monkeypatch.setattr(
        read, "apex_call", lambda s, c, m, p, *, params=None, json=None: seen.update(params)
    )
    monkeypatch.setattr(read, "get_settings", lambda: None)
    args = read.RevenueSummaryInput(
        workspace_id="w1",
        from_date=date(2026, 1, 1),
        to_date=date(2026, 6, 30),
        currency="separate",
        basis="invoiced",
        client_id="c1",
    )
    read.revenue_summary(args, None, None)
    assert seen == {
        "from": "2026-01-01",
        "to": "2026-06-30",
        "currency": "separate",
        "basis": "invoiced",
        "clientId": "c1",
    }


def test_revenue_summary_rejects_bad_input():
    from datetime import date

    with pytest.raises(ValueError):
        read.RevenueSummaryInput(workspace_id="w1", currency="EUR")
    with pytest.raises(ValueError):
        read.RevenueSummaryInput(workspace_id="w1", to_date=date(2026, 1, 1))


def test_revenue_audit_records_enums_and_ids_only():
    from gateway.audit.log import summarize_input

    out = summarize_input(
        "apex_revenue_summary",
        {
            "workspace_id": "w1",
            "period": "this_year",
            "currency": "USD",
            "from_date": "2026-01-01",
        },
    )
    assert "w1" in str(out) and "USD" in str(out)
    assert "2026-01-01" not in str(out)
