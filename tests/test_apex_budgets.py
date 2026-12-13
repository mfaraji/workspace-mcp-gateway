"""Apex budget envelopes: history, recommendations, save/remove mapping, tiers and audit."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from gateway.audit.log import summarize_input
from gateway.config import Settings
from gateway.providers.apex import budgets
from gateway.providers.apex import client as apex_client
from gateway.providers.base import CallContext, RiskLevel, RiskTier
from gateway.providers.registry import ToolRegistry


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
    monkeypatch.setattr(budgets, "get_settings", _settings)
    monkeypatch.setattr(budgets, "apex_credentials", fake_credentials)
    return calls


def _specs():
    registry = ToolRegistry()
    budgets.register(registry)
    return {spec.name: spec for spec in registry._specs}


def test_summarize_with_an_envelope_returns_its_history(captured):
    budgets.summarize_budgets(
        budgets.SummarizeBudgetsInput(
            workspace_id="w1", budget_line_id="line-1", months=6, month="2026-11"
        ),
        _ctx(),
        None,
    )
    assert captured[0] == dict(
        method="GET",
        path="/api/budgets/lines/line-1/history",
        params={"months": 6, "month": "2026-11"},
        json=None,
    )
    assert captured.credentials[0]["scopes"] == ["apex:budgets.read"]


def test_recommend_reads_only(captured):
    budgets.recommend_budgets(
        budgets.RecommendBudgetsInput(workspace_id="w1", lookback_months=6), _ctx(), None
    )
    assert captured[0]["method"] == "GET"
    assert captured[0]["path"] == "/api/budgets/recommendations"
    assert captured[0]["params"] == {"lookbackMonths": 6}
    assert captured.credentials[0]["scopes"] == ["apex:budgets.read"]
    assert captured.credentials[0]["capability"] == "budgets"


def test_save_sends_only_the_fields_given_with_the_write_scope(captured):
    budgets.save_envelope(
        budgets.SaveEnvelopeInput(
            workspace_id="w1",
            budget_line_id="line-1",
            group="SINKING",
            monthly_allocation=800,
            effective_month="2027-01",
        ),
        _ctx(),
        None,
    )
    assert captured[0] == dict(
        method="PUT",
        path="/api/budgets/lines",
        params=None,
        json={
            "id": "line-1",
            "group": "SINKING",
            "monthlyAllocation": 800,
            "effectiveMonth": "2027-01",
        },
    )
    assert captured.credentials[0]["scopes"] == ["apex:budgets.write"]


def test_create_needs_categories_and_an_allocation():
    with pytest.raises(ValidationError):
        budgets.SaveEnvelopeInput(workspace_id="w1", category_ids=["c1"])
    with pytest.raises(ValidationError):
        budgets.SaveEnvelopeInput(workspace_id="w1", monthly_allocation=100)
    with pytest.raises(ValidationError):
        budgets.SaveEnvelopeInput(
            workspace_id="w1", kind="RESIDUAL", category_ids=["c1"], monthly_allocation=1
        )
    with pytest.raises(ValidationError):
        budgets.SaveEnvelopeInput(workspace_id="w1", budget_line_id="l", group="ESSENTIAL")
    # Everything Else needs no categories.
    budgets.SaveEnvelopeInput(workspace_id="w1", kind="RESIDUAL", monthly_allocation=150)


def test_remove_from_a_month(captured):
    budgets.remove_envelope(
        budgets.RemoveEnvelopeInput(
            workspace_id="w1", budget_line_id="line-1", effective_month="2026-12"
        ),
        _ctx(),
        None,
    )
    assert captured[0] == dict(
        method="DELETE",
        path="/api/budgets/lines/line-1",
        params={"effectiveMonth": "2026-12"},
        json=None,
    )
    assert captured.credentials[0]["scopes"] == ["apex:budgets.write"]


def test_reads_run_directly_and_writes_ask_first():
    specs = _specs()
    assert specs["apex_budgets_summarize"].risk is RiskLevel.READ
    assert specs["apex_budgets_recommend"].risk is RiskLevel.READ
    assert specs["apex_budgets_annual"].risk is RiskLevel.READ
    assert specs["apex_budgets_save_envelope"].default_tier is RiskTier.MEDIUM
    assert specs["apex_budgets_remove_envelope"].default_tier is RiskTier.MEDIUM
    assert all(s.required_capability == "budgets" for s in specs.values())


def test_previews_say_what_changes_and_from_when():
    save = budgets._save_preview(
        budgets.SaveEnvelopeInput(
            workspace_id="w1",
            name="Vacation",
            group="SINKING",
            category_ids=["travel"],
            monthly_allocation=800,
        )
    )
    assert save.startswith("Create a new envelope")
    assert "800.00 a month" in save and "this month" in save
    remove = budgets._remove_preview(
        budgets.RemoveEnvelopeInput(workspace_id="w1", budget_line_id="l1")
    )
    assert "Everything Else" in remove


def test_audit_records_ids_enums_and_flags_never_names_amounts_or_text():
    record = summarize_input(
        "apex_budgets_save_envelope",
        {
            "workspace_id": "w1",
            "budget_line_id": "l1",
            "name": "Kids' activities",
            "description": "Soccer and piano",
            "group": "FLEXIBLE",
            "monthly_allocation": 400,
            "funding_target": 2000,
            "rollover_enabled": False,
            "effective_month": "2027-01",
        },
    )
    assert "Kids" not in record and "Soccer" not in record
    assert "400" not in record and "2000" not in record
    assert "group='FLEXIBLE'" in record and "budget_line_id='l1'" in record


def test_recommend_sizes_everything_else_for_the_picked_proposals(captured):
    budgets.recommend_budgets(
        budgets.RecommendBudgetsInput(workspace_id="w1", selected=[0, 3]), _ctx(), None
    )
    assert captured[0]["params"] == {"lookbackMonths": 12, "selected": "0,3"}


def test_merge_goes_to_apex_as_one_save_with_balances(captured):
    budgets.save_envelope(
        budgets.SaveEnvelopeInput(
            workspace_id="w1",
            budget_line_id="food",
            category_ids=["food"],
            merge_budget_line_ids=["snacks"],
            rollover_enabled=True,
        ),
        _ctx(),
        None,
    )
    assert captured[0]["json"] == {
        "id": "food",
        "categoryIds": ["food"],
        "rolloverEnabled": True,
        "mergeBudgetLineIds": ["snacks"],
    }
    with pytest.raises(ValidationError):
        budgets.SaveEnvelopeInput(workspace_id="w1", merge_budget_line_ids=["snacks"])


def test_merge_preview_says_balances_move_or_are_dropped():
    keep = budgets._save_preview(
        budgets.SaveEnvelopeInput(
            workspace_id="w1", budget_line_id="food", merge_budget_line_ids=["a", "b"]
        )
    )
    assert "merging 2 envelopes into it with the balances they carry" in keep
    drop = budgets._save_preview(
        budgets.SaveEnvelopeInput(
            workspace_id="w1",
            budget_line_id="food",
            merge_budget_line_ids=["a"],
            discard_merged_balances=True,
        )
    )
    assert "dropping the balances they carry" in drop


def test_annual_reads_the_year_with_the_read_scope(captured):
    budgets.annual_budget(budgets.AnnualBudgetInput(workspace_id="w1", year=2026), _ctx(), None)
    assert captured[0] == dict(
        method="GET", path="/api/budgets/annual", params={"year": 2026}, json=None
    )
    assert captured.credentials[0]["scopes"] == ["apex:budgets.read"]
    assert captured.credentials[0]["capability"] == "budgets"


def test_annual_defaults_to_this_year_and_refuses_odd_years(captured):
    budgets.annual_budget(budgets.AnnualBudgetInput(workspace_id="w1"), _ctx(), None)
    assert captured[0]["params"] is None
    with pytest.raises(ValidationError):
        budgets.AnnualBudgetInput(workspace_id="w1", year=1999)
    with pytest.raises(ValidationError):
        budgets.AnnualBudgetInput(workspace_id="w1", year=2026, month="2026-01")


def test_annual_audit_records_workspace_and_year_only():
    record = summarize_input("apex_budgets_annual", {"workspace_id": "w1", "year": 2026})
    assert "workspace_id='w1'" in record and "year=2026" in record
