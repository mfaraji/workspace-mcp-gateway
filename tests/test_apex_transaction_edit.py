"""Apex transaction edits and budgets: request mapping, errors, tiers and audit."""

from __future__ import annotations

import uuid

import httpx
import pytest

from gateway.audit.log import summarize_input
from gateway.config import Settings
from gateway.providers.apex import budgets, transaction_edit
from gateway.providers.apex import client as apex_client
from gateway.providers.base import CallContext, RiskLevel, RiskTier
from gateway.providers.registry import ToolError, ToolRegistry


def _settings() -> Settings:
    return Settings(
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


def _ctx() -> CallContext:
    return CallContext(user_id=uuid.uuid4(), external_user_id="user-1", request_id="req-1")


class _Calls(list):
    """The Apex requests made, plus the credentials requested for them."""

    def __init__(self) -> None:
        super().__init__()
        self.credentials: list[dict] = []


@pytest.fixture
def captured(monkeypatch):
    calls = _Calls()

    def fake_apex_request(
        settings, token, method, path, params=None, json=None, extra_headers=None
    ):
        calls.append(dict(method=method, path=path, params=params, json=json))
        return {"ok": True}

    def fake_credentials(settings, ctx, **kwargs):
        calls.credentials.append(kwargs)
        return apex_client.ApexCredentials("tok", {"X-Workspace-Id": kwargs["workspace_id"]})

    monkeypatch.setattr(apex_client, "apex_request", fake_apex_request)
    for module in (transaction_edit, budgets):
        monkeypatch.setattr(module, "get_settings", _settings)
        monkeypatch.setattr(module, "apex_credentials", fake_credentials)
    return calls


# --- accounts -------------------------------------------------------------------


def test_list_accounts_reads_with_the_transactions_read_scope(captured):
    args = transaction_edit.ListAccountsInput(workspace_id="w1")
    assert transaction_edit.list_accounts(args, _ctx(), None) == {"ok": True}
    assert captured == [
        dict(method="GET", path="/api/transactions/accounts", params=None, json=None)
    ]
    assert captured.credentials[0]["scopes"] == ["apex:transactions.read"]
    assert captured.credentials[0]["capability"] == "transactionInsights"


# --- create ---------------------------------------------------------------------


def test_create_sends_the_required_fields_and_only_set_optional_ones(captured):
    args = transaction_edit.CreateTransactionInput(
        workspace_id="w1",
        account_id="acc-1",
        date="2026-12-01",
        amount=-42.5,
        merchant="Farmers market",
        category_id="cat-1",
        tags=[],
    )
    transaction_edit.create_transaction(args, _ctx(), None)
    assert captured[0]["method"] == "POST"
    assert captured[0]["path"] == "/api/transactions/agent"
    assert captured[0]["json"] == {
        "accountId": "acc-1",
        "date": "2026-12-01",
        "amount": -42.5,
        "merchant": "Farmers market",
        "categoryId": "cat-1",
        "tags": [],
    }
    assert captured.credentials[0]["scopes"] == ["apex:transactions.write"]


def test_create_refuses_a_zero_amount_without_calling_apex(captured):
    args = transaction_edit.CreateTransactionInput(
        workspace_id="w1", account_id="a", date="2026-12-01", amount=0, merchant="m"
    )
    with pytest.raises(ToolError) as exc:
        transaction_edit.create_transaction(args, _ctx(), None)
    assert exc.value.error_code == "invalid_input"
    assert captured == []


def test_create_reports_apexs_409_as_a_duplicate(monkeypatch):
    def conflict(settings, token, method, path, params=None, json=None, extra_headers=None):
        apex_client._raise_for_apex_status(
            httpx.Response(409, json={"statusCode": 409, "message": "exists", "error": "Conflict"})
        )

    monkeypatch.setattr(apex_client, "apex_request", conflict)
    monkeypatch.setattr(transaction_edit, "get_settings", _settings)
    monkeypatch.setattr(
        transaction_edit,
        "apex_credentials",
        lambda settings, ctx, **kw: apex_client.ApexCredentials("tok", {}),
    )
    args = transaction_edit.CreateTransactionInput(
        workspace_id="w1", account_id="a", date="2026-12-01", amount=-5, merchant="m"
    )
    with pytest.raises(ToolError) as exc:
        transaction_edit.create_transaction(args, _ctx(), None)
    assert exc.value.error_code == "duplicate"


# --- update ---------------------------------------------------------------------


def test_update_sends_only_the_fields_given(captured):
    args = transaction_edit.UpdateTransactionInput(
        workspace_id="w1",
        transaction_id="tx-1",
        category_id="cat-2",
        description="GIC maturity",
        exclude_from_budget=False,
        property_id="prop-1",
        review_status="APPROVED",
    )
    transaction_edit.update_transaction(args, _ctx(), None)
    assert captured[0]["method"] == "PATCH"
    assert captured[0]["path"] == "/api/transactions/tx-1"
    assert captured[0]["json"] == {
        "categoryId": "cat-2",
        "description": "GIC maturity",
        "excludeFromBudget": False,
        "assetId": "prop-1",
        "reviewStatus": "APPROVED",
    }


def test_update_applies_to_the_merchant_only_with_a_category(captured):
    args = transaction_edit.UpdateTransactionInput(
        workspace_id="w1", transaction_id="tx-1", category_id="c", apply_to_merchant=True
    )
    transaction_edit.update_transaction(args, _ctx(), None)
    assert captured[0]["json"] == {"categoryId": "c", "applyToMerchant": True}

    bad = transaction_edit.UpdateTransactionInput(
        workspace_id="w1", transaction_id="tx-1", merchant="x", apply_to_merchant=True
    )
    with pytest.raises(ToolError) as exc:
        transaction_edit.update_transaction(bad, _ctx(), None)
    assert exc.value.error_code == "invalid_input"


def test_update_with_nothing_to_change_is_refused(captured):
    args = transaction_edit.UpdateTransactionInput(workspace_id="w1", transaction_id="tx-1")
    with pytest.raises(ToolError) as exc:
        transaction_edit.update_transaction(args, _ctx(), None)
    assert exc.value.error_code == "invalid_input"
    assert captured == []


def test_update_preview_names_the_fields_and_the_merchant_wide_change():
    args = transaction_edit.UpdateTransactionInput(
        workspace_id="w1", transaction_id="tx-1", category_id="c", apply_to_merchant=True
    )
    text = transaction_edit._update_preview(args)
    assert "category id" in text and "tx-1" in text
    assert "every other transaction from the same merchant" in text


# --- budgets --------------------------------------------------------------------


def test_budgets_summarize_reads_one_month(captured):
    budgets.summarize_budgets(
        budgets.SummarizeBudgetsInput(workspace_id="w1", month="2026-11"), _ctx(), None
    )
    assert captured[0] == dict(
        method="GET", path="/api/budgets/summary", params={"month": "2026-11"}, json=None
    )
    assert captured.credentials[0]["scopes"] == ["apex:budgets.read"]
    assert captured.credentials[0]["capability"] == "budgets"


def test_budgets_summarize_defaults_to_this_month(captured):
    budgets.summarize_budgets(budgets.SummarizeBudgetsInput(workspace_id="w1"), _ctx(), None)
    assert captured[0]["params"] is None


def test_budgets_month_must_be_a_real_month():
    with pytest.raises(ValueError):
        budgets.SummarizeBudgetsInput(workspace_id="w1", month="2026-13")


# --- registration, tiers and audit ------------------------------------------------


def _specs():
    registry = ToolRegistry()
    transaction_edit.register(registry)
    budgets.register(registry)
    return {spec.name: spec for spec in registry._specs}


def test_risk_tiers():
    specs = _specs()
    assert specs["apex_transactions_list_accounts"].risk is RiskLevel.READ
    assert specs["apex_budgets_summarize"].risk is RiskLevel.READ
    # Lands in the review inbox, which is the human gate.
    assert specs["apex_transactions_create"].default_tier is RiskTier.LOW
    # Changes booked data (or a whole merchant): asks first.
    assert specs["apex_transactions_update"].default_tier is RiskTier.MEDIUM
    assert specs["apex_budgets_summarize"].required_capability == "budgets"


def test_audit_never_records_merchant_amounts_dates_or_text():
    create = summarize_input(
        "apex_transactions_create",
        {
            "workspace_id": "w1",
            "account_id": "a1",
            "date": "2026-12-01",
            "amount": -42.5,
            "merchant": "Farmers market",
            "description": "note",
            "tags": ["x"],
            "category_id": "c1",
        },
    )
    assert create == "account_id='a1', category_id='c1', workspace_id='w1'"
    update = summarize_input(
        "apex_transactions_update",
        {
            "workspace_id": "w1",
            "transaction_id": "t1",
            "amount": 10,
            "merchant": "m",
            "business_share_percent": 50,
            "apply_to_merchant": True,
        },
    )
    assert update == "apply_to_merchant=True, transaction_id='t1', workspace_id='w1'"
