"""apex_update_expense: input rules, the multipart request to Apex, tier, preview and audit."""

from __future__ import annotations

import base64
import json
import uuid

import pytest
from pydantic import ValidationError

from gateway.audit.log import summarize_input
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import expense_edit
from gateway.providers.base import CallContext, RiskLevel, RiskTier
from gateway.providers.registry import ToolError, ToolRegistry

PDF = b"%PDF-1.4 invoice"


def _ctx() -> CallContext:
    return CallContext(user_id=uuid.uuid4(), external_user_id="user-1", request_id="req-1")


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []
    creds: list[dict] = []

    def fake_upload(settings, c, path, **kwargs):
        calls.append({"path": path, **kwargs})
        return {"transactionId": "t1", "changed": {}, "receipt": None}

    def fake_credentials(settings, ctx, **kwargs):
        creds.append(kwargs)
        return apex_client.ApexCredentials("tok", {})

    monkeypatch.setattr(expense_edit, "get_settings", lambda: None)
    monkeypatch.setattr(expense_edit, "apex_upload", fake_upload)
    monkeypatch.setattr(expense_edit, "apex_credentials", fake_credentials)
    calls_obj = type("Sent", (list,), {})()
    calls_obj.credentials = creds
    calls_obj.calls = calls
    return calls_obj


def _args(**kw):
    return expense_edit.UpdateExpenseInput(workspace_id="w1", **kw)


def test_receipt_only_by_transaction_id_sends_the_file_and_no_patch(sent):
    receipt = {
        "fileName": "invoice.pdf",
        "contentMimeType": "application/pdf",
        "base64Content": base64.b64encode(PDF).decode(),
    }
    expense_edit.update_expense(_args(transaction_id="t1", receipt=receipt), _ctx(), None)
    (call,) = sent.calls
    assert call["path"] == "/api/expenses"
    assert call["method"] == "PATCH"
    assert call["fields"] == {"transactionId": "t1"}
    assert call["data"] == PDF
    assert call["filename"] == "invoice.pdf"
    assert call["mime_type"] == "application/pdf"
    assert sent.credentials == [
        {
            "scopes": ["apex:expenses.write"],
            "workspace_id": "w1",
            "capability": "transactionInsights",
        }
    ]


def test_patch_only_sends_only_the_given_fields_with_apex_names(sent):
    args = _args(
        expense_id="e1",
        patch={"merchant": "Figma", "category_id": None, "business_share_percent": 50},
    )
    expense_edit.update_expense(args, _ctx(), None)
    (call,) = sent.calls
    assert call["fields"]["expenseId"] == "e1"
    assert json.loads(call["fields"]["patch"]) == {
        "merchant": "Figma",
        "categoryId": None,
        "businessSharePercent": 50,
    }
    assert "data" not in call


@pytest.mark.parametrize(
    "kwargs",
    [
        {"transaction_id": "t1"},  # nothing to change
        {"transaction_id": "t1", "patch": {}},
        {"patch": {"merchant": "a"}},  # no target
        {"transaction_id": "t1", "expense_id": "e1", "patch": {"merchant": "a"}},
        {"transaction_id": "t1", "patch": {"reviewStatus": "APPROVED"}},  # unknown field
        {"transaction_id": "t1", "patch": {"merchant": None}},  # not nullable
        {"transaction_id": "t1", "patch": {"amount": None}},
        {"transaction_id": "t1", "patch": {"date": "Nov 3"}},
        {"transaction_id": "t1", "patch": {"merchant": "a"}, "account_id": "x"},
        {"transaction_id": "t1", "receipt": {"fileName": "a.pdf"}},  # no content
        {"transaction_id": "t1", "receipt": {"base64Content": "QQ=="}},  # no mime type
    ],
)
def test_bad_input_is_refused_before_anything_is_sent(kwargs):
    with pytest.raises(ValidationError):
        _args(**kwargs)


def test_invalid_receipt_content_fails_without_calling_apex(sent):
    receipt = {"contentMimeType": "application/pdf", "base64Content": "not base64!!"}
    with pytest.raises(ToolError) as exc:
        expense_edit.update_expense(
            _args(transaction_id="t1", patch={"merchant": "a"}, receipt=receipt), _ctx(), None
        )
    assert exc.value.error_code == "invalid_input"
    assert sent.calls == []


def test_registered_as_medium_with_a_preview_and_audit_of_ids_only():
    registry = ToolRegistry()
    expense_edit.register(registry)
    spec = next(s for s in registry._specs if s.name == "apex_update_expense")
    assert spec.risk is RiskLevel.MUTATING
    assert spec.default_tier is RiskTier.MEDIUM
    args = _args(
        transaction_id="t1",
        patch={"amount": 12.5},
        receipt={"contentMimeType": "application/pdf", "base64Content": "QQ=="},
    )
    preview = spec.preview_builder(args)
    assert "amount" in preview and "receipt" in preview and "t1" in preview
    summary = summarize_input(
        "apex_update_expense",
        {
            "workspace_id": "w1",
            "transaction_id": "t1",
            "patch": {"merchant": "Secret Cafe", "amount": 12.5},
            "receipt": {"base64Content": "QQ=="},
        },
    )
    assert "t1" in summary and "w1" in summary
    assert "Secret" not in summary and "QQ==" not in summary and "12.5" not in summary


def test_only_if_missing_is_sent_and_needs_a_receipt(sent):
    receipt = {"contentMimeType": "application/pdf", "base64Content": "QQ=="}
    expense_edit.update_expense(
        _args(transaction_id="t1", receipt=receipt, only_if_missing=True), _ctx(), None
    )
    assert sent.calls[0]["fields"] == {"transactionId": "t1", "onlyIfMissing": "true"}
    with pytest.raises(ValidationError):
        _args(transaction_id="t1", patch={"merchant": "a"}, only_if_missing=True)
    preview = expense_edit._preview(
        _args(transaction_id="t1", receipt=receipt, only_if_missing=True)
    )
    assert "only if it has none" in preview


def test_list_unbooked_expenses_reads_the_inbox_with_user_credentials(monkeypatch):
    calls = []
    monkeypatch.setattr(expense_edit, "get_settings", lambda: None)
    monkeypatch.setattr(
        expense_edit,
        "apex_user_credentials",
        lambda settings, ctx, **kw: calls.append(kw) or apex_client.ApexCredentials("t", {}),
    )
    monkeypatch.setattr(
        expense_edit,
        "apex_call",
        lambda settings, creds, method, path, **kw: calls.append((method, path, kw)) or {},
    )
    expense_edit.list_unbooked_expenses(
        expense_edit.ListUnbookedExpensesInput(workspace_id="w1"), _ctx(), None
    )
    assert calls == [
        {"scopes": ["apex:expenses.read"]},
        ("GET", "/api/expense-inbox/unbooked", {"params": {"workspaceId": "w1"}}),
    ]
    registry = ToolRegistry()
    expense_edit.register(registry)
    spec = next(s for s in registry._specs if s.name == "apex_list_unbooked_expenses")
    assert spec.risk is RiskLevel.READ
    assert summarize_input("apex_list_unbooked_expenses", {"workspace_id": "w1"}) == (
        "workspace_id='w1'"
    )


def test_list_review_inbox_is_user_level_and_needs_no_workspace(monkeypatch):
    calls = []
    monkeypatch.setattr(expense_edit, "get_settings", lambda: None)
    monkeypatch.setattr(
        expense_edit,
        "apex_user_credentials",
        lambda settings, ctx, **kw: calls.append(kw) or apex_client.ApexCredentials("t", {}),
    )
    monkeypatch.setattr(
        expense_edit,
        "apex_call",
        lambda settings, creds, method, path, **kw: calls.append((method, path, kw)) or {},
    )
    expense_edit.list_review_inbox(expense_edit.ListReviewInboxInput(), _ctx(), None)
    assert calls == [
        {"scopes": ["apex:expenses.read"]},
        ("GET", "/api/expense-inbox/review", {}),
    ]
    registry = ToolRegistry()
    expense_edit.register(registry)
    spec = next(s for s in registry._specs if s.name == "apex_list_review_inbox")
    assert spec.risk is RiskLevel.READ
    assert "workspace_id" not in spec.input_model.model_fields
    assert summarize_input("apex_list_review_inbox", {}) == ""
