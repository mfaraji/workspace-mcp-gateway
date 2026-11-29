"""wger connector wiring: names, tiers, audit whitelist, mount, credentials."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from gateway.audit.log import _SAFE_FIELDS, summarize_input
from gateway.connectors import upstream
from gateway.connectors.base import AccessMode
from gateway.connectors.registry import CONNECTORS, by_slug, by_spec
from gateway.mcp.server import build_mcp, product_tool_filter
from gateway.providers.base import CallContext, RiskLevel
from gateway.providers.registry import ToolError, ToolRegistry, published_schema
from gateway.providers.wger import client as wger_client
from tests.wger_fakes import BASE, KEY, settings

EXPECTED_TOOLS = 92


@pytest.fixture(scope="module")
def specs():
    registry = ToolRegistry()
    by_slug("fitness").register(registry, settings())
    return registry._specs


def test_connector_is_a_personal_api_key_connector():
    connector = by_slug("fitness")
    assert connector.tool_prefix == "fitness_"
    assert connector.access_mode is AccessMode.PERSONAL
    assert connector.upstream is wger_client.WGER_API_KEY
    assert not connector.hidden
    assert [c.slug for c in CONNECTORS].count("fitness") == 1


def test_every_tool_is_prefixed_and_owned_by_wger(specs):
    assert len(specs) == EXPECTED_TOOLS
    assert len({s.name for s in specs}) == len(specs)
    connector = by_slug("fitness")
    assert all(s.name.startswith("fitness_") and s.provider == "wger" for s in specs)
    assert all(by_spec(s) is connector for s in specs)


def test_every_tool_has_an_audit_whitelist_entry(specs):
    missing = [s.name for s in specs if s.name not in _SAFE_FIELDS]
    assert missing == []


def test_audit_whitelist_only_names_real_input_fields(specs):
    for spec in specs:
        fields = set(spec.input_model.model_fields)
        assert _SAFE_FIELDS[spec.name] <= fields, spec.name


def test_audit_never_records_health_values_or_free_text():
    summary = summarize_input(
        "fitness_log_set",
        {
            "exercise_id": 7,
            "reps": 5,
            "weight": 142.5,
            "rir": 1,
            "notes": "left knee hurt",
            "workout_log_date": "2026-01-02",
            "weight_unit": "kg",
        },
    )
    assert summary == "exercise_id=7, weight_unit='kg'"
    assert "142" not in summary and "knee" not in summary
    bp = summarize_input("fitness_log_blood_pressure", {"systolic": 130, "diastolic": 85})
    assert bp == ""
    assert summarize_input("fitness_search_exercises", {"query": "bench", "limit": 5}) == (
        "limit=5, query=<set>"
    )
    profile = summarize_input(
        "fitness_update_user_profile", {"calories": 2000, "birthdate": "1990-01-01"}
    )
    assert profile == ""


def test_reads_run_directly_and_writes_are_tiered(specs):
    for spec in specs:
        name = spec.name.removeprefix("fitness_")
        if spec.risk is RiskLevel.READ:
            assert spec.default_tier is None, name
            continue
        if name.startswith("delete_"):
            assert spec.default_tier.value == "medium", name
            assert spec.preview_builder is not None, name
        else:
            assert spec.default_tier.value == "low", name


def test_read_tools_are_named_like_reads(specs):
    writes = (
        "log_",
        "create_",
        "update_",
        "delete_",
        "add_",
        "attach_",
        "set_",
        "save_",
        "rebalance_",
    )
    for spec in specs:
        name = spec.name.removeprefix("fitness_")
        if name.startswith(writes):
            # get_/list_/search_/calculate_ never mutate; everything above does.
            assert spec.risk is RiskLevel.MUTATING, name
        else:
            assert spec.risk is RiskLevel.READ, name


def test_delete_previews_name_what_is_deleted(specs):
    from gateway.providers.wger import workout_logs

    spec = next(s for s in specs if s.name == "fitness_delete_workout_log")
    log_id = uuid.uuid4()
    question = spec.preview_builder(workout_logs.LogIdInput(log_id=log_id))
    assert str(log_id) in question


def test_schemas_publish_limits_and_enums(specs):
    log_set = next(s for s in specs if s.name == "fitness_log_set")
    props = published_schema(log_set)["properties"]
    assert "confirmation_token" in props
    assert props["reps_unit"]["anyOf"][0]["enum"][:3] == ["repetitions", "until_failure", "seconds"]
    assert props["rir"]["anyOf"][0]["multipleOf"] == 0.5


def test_descriptions_never_name_dropped_open_food_facts_tools(specs):
    text = " ".join(s.description for s in specs)
    assert "lookup_food" not in text
    assert "open food facts" not in text.lower()


def _names(product: str | None = None) -> set[str]:
    cfg = settings()
    mcp = build_mcp(cfg, product_tool_filter(product)) if product else build_mcp(cfg)
    return set(mcp._tool_manager._tools)


def test_fitness_mount_exposes_exactly_the_fitness_tools_and_system_time():
    names = _names("fitness")
    assert "system_get_current_time" in names
    assert len(names - {"system_get_current_time"}) == EXPECTED_TOOLS
    assert all(n == "system_get_current_time" or n.startswith("fitness_") for n in names)


def test_wger_mount_is_a_hidden_alias_of_the_fitness_mount():
    from gateway.connectors.registry import CONNECTORS

    alias = by_slug("wger")
    assert alias.hidden and alias.alias_of == "fitness"
    assert _names("wger") == _names("fitness")
    assert [c.slug for c in CONNECTORS if not c.hidden].count("wger") == 0


def test_wger_tools_are_on_the_all_tools_endpoint_but_no_other_mount():
    assert {"fitness_log_set", "fitness_get_workout_for_date"} <= _names()
    assert not any(n.startswith("fitness_") for n in _names("finance"))
    assert not any(n.startswith("fitness_") for n in _names("telegram"))


def test_no_stored_key_means_not_connected(monkeypatch):
    monkeypatch.setattr(upstream, "get_active_connection", lambda *a: None)
    ctx = CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")
    with pytest.raises(ToolError) as exc:
        wger_client.build_client(None, ctx, settings())
    assert exc.value.error_code == "not_connected"
    assert KEY not in str(exc.value)


def test_stored_key_is_decrypted_and_bound_to_the_configured_instance(monkeypatch):
    conn = SimpleNamespace(token=SimpleNamespace(encrypted_access_token=b"blob"))
    monkeypatch.setattr(upstream, "get_active_connection", lambda *a: conn)
    monkeypatch.setattr(upstream, "get_cipher", lambda: SimpleNamespace(decrypt=lambda blob: KEY))
    ctx = CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")
    client = wger_client.build_client(None, ctx, settings())
    assert client.base_url == BASE
