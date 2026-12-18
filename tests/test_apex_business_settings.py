"""apex_get_business_settings: request mapping, capability, tier and audit."""

from __future__ import annotations

import uuid

import pytest

from gateway.audit.log import summarize_input
from gateway.providers.apex import business_settings as bs
from gateway.providers.apex import client as apex_client
from gateway.providers.base import CallContext, RiskLevel
from gateway.providers.registry import ToolError, ToolRegistry


def _ctx() -> CallContext:
    return CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")


WORKSPACES = [
    {"id": "biz", "name": "Silk Road AI", "kind": "BUSINESS", "capabilities": ["businessSettings"]},
    {"id": "rent", "name": "Rentals", "kind": "RENTAL", "capabilities": ["businessSettings"]},
    {"id": "main", "name": "Main", "kind": "PERSONAL", "capabilities": ["budgets"]},
]


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(bs, "get_settings", lambda: object())
    monkeypatch.setattr(apex_client, "user_workspaces", lambda *a, **k: WORKSPACES)
    monkeypatch.setattr(apex_client, "_mint", lambda *a, **k: ("tok", "jti"))

    def fake_call(settings, creds, method, path, **kwargs):
        calls.append({"method": method, "path": path, "headers": creds.headers})
        return {"workspaceKind": "BUSINESS", "legalName": None}

    monkeypatch.setattr(bs, "apex_call", fake_call)
    return calls


@pytest.mark.parametrize("workspace_id", ["biz", "rent"])
def test_business_and_rental_workspaces_are_read(sent, workspace_id):
    out = bs.get_business_settings(
        bs.GetBusinessSettingsInput(workspace_id=workspace_id), _ctx(), None
    )
    assert out["legalName"] is None  # nulls pass straight through
    assert sent[0]["method"] == "GET" and sent[0]["path"] == "/api/business-settings"


def test_a_personal_workspace_is_not_supported_and_nothing_is_requested(sent):
    with pytest.raises(ToolError) as err:
        bs.get_business_settings(bs.GetBusinessSettingsInput(workspace_id="main"), _ctx(), None)
    assert err.value.error_code == "forbidden"
    assert "does not support this tool" in str(err.value)
    assert sent == []


def test_an_unknown_workspace_is_invalid_input(sent):
    with pytest.raises(ToolError) as err:
        bs.get_business_settings(bs.GetBusinessSettingsInput(workspace_id="nope"), _ctx(), None)
    assert err.value.error_code == "invalid_input"


def test_the_tool_is_read_only_and_describes_the_exclusions():
    registry = ToolRegistry()
    bs.register(registry)
    (spec,) = registry._specs
    assert spec.name == "apex_get_business_settings"
    assert spec.risk is RiskLevel.READ
    assert spec.required_capability == "businessSettings"
    assert "never returned" in spec.description
    assert "Personal" in spec.description
    assert set(spec.input_model.model_fields) == {"workspace_id"}


def test_audit_records_only_the_workspace():
    assert (
        summarize_input("apex_get_business_settings", {"workspace_id": "biz"})
        == "workspace_id='biz'"
    )
