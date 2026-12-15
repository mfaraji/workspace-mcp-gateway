"""Apex vehicle trips: request mapping, scopes, tiers and audit."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from gateway.audit.log import summarize_input
from gateway.config import Settings
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import vehicle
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
    monkeypatch.setattr(vehicle, "get_settings", _settings)
    monkeypatch.setattr(vehicle, "apex_credentials", fake_credentials)
    return calls


def _specs():
    registry = ToolRegistry()
    vehicle.register(registry)
    return {spec.name: spec for spec in registry._specs}


def test_log_trip_posts_with_the_write_scope_and_mileage_capability(captured):
    vehicle.log_trip(
        vehicle.LogTripInput(
            workspace_id="w1", date="2026-12-14", purpose="Client visit", kilometers=42.5
        ),
        _ctx(),
        None,
    )
    assert captured[0] == dict(
        method="POST",
        path="/api/vehicle/trips",
        params=None,
        json={
            "date": "2026-12-14",
            "purpose": "Client visit",
            "kilometers": 42.5,
            "isBusiness": True,
        },
    )
    assert captured.credentials[0]["scopes"] == ["apex:mileage.write"]
    assert captured.credentials[0]["capability"] == "mileage"
    assert captured.credentials[0]["workspace_id"] == "w1"


def test_reads_use_the_read_scope(captured):
    vehicle.list_trips(vehicle.ListTripsInput(workspace_id="w1", month="2026-11"), _ctx(), None)
    vehicle.monthly(vehicle.MonthlyInput(workspace_id="w1", year=2026), _ctx(), None)
    assert captured[0]["path"] == "/api/vehicle/trips"
    assert captured[0]["params"] == {"month": "2026-11"}
    assert captured[1]["path"] == "/api/vehicle/months"
    assert captured[1]["params"] == {"year": 2026}
    assert all(c["scopes"] == ["apex:mileage.read"] for c in captured.credentials)


def test_update_sends_only_given_fields_and_delete_targets_the_trip(captured):
    vehicle.update_trip(
        vehicle.UpdateTripInput(workspace_id="w1", trip_id="t1", kilometers=30),
        _ctx(),
        None,
    )
    vehicle.delete_trip(vehicle.DeleteTripInput(workspace_id="w1", trip_id="t1"), _ctx(), None)
    assert captured[0] == dict(
        method="PATCH", path="/api/vehicle/trips/t1", params=None, json={"kilometers": 30}
    )
    assert captured[1]["method"] == "DELETE"
    assert captured[1]["path"] == "/api/vehicle/trips/t1"


def test_input_is_validated():
    with pytest.raises(ValidationError):
        vehicle.LogTripInput(workspace_id="w", date="14/12/2026", purpose="x", kilometers=1)
    with pytest.raises(ValidationError):
        vehicle.LogTripInput(workspace_id="w", date="2026-12-14", purpose="x", kilometers=0)
    with pytest.raises(ValidationError):
        vehicle.UpdateTripInput(workspace_id="w", trip_id="t")


def test_tiers():
    specs = _specs()
    assert specs["apex_vehicle_list_trips"].risk is RiskLevel.READ
    assert specs["apex_vehicle_monthly"].risk is RiskLevel.READ
    assert specs["apex_vehicle_log_trip"].default_tier is RiskTier.LOW
    assert specs["apex_vehicle_update_trip"].default_tier is RiskTier.MEDIUM
    assert specs["apex_vehicle_delete_trip"].default_tier is RiskTier.MEDIUM


def test_audit_records_ids_and_flags_only():
    summary = summarize_input(
        "apex_vehicle_log_trip",
        {
            "workspace_id": "w1",
            "date": "2026-12-14",
            "purpose": "Client visit",
            "kilometers": 42.5,
            "is_business": True,
        },
    )
    assert summary == "is_business=True, workspace_id='w1'"
