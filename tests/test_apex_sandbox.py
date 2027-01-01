"""The ``aim_*`` tools: the published contract, pass-through, refusals, and who may see them."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import jwt
import pytest
from pydantic import ValidationError

from gateway.access import labels
from gateway.access.routes import catalog_for_resource
from gateway.audit.log import summarize_input
from gateway.connectors.registry import CONNECTORS, by_slug
from gateway.mcp.server import aggregate_tool_filter, build_mcp, product_tool_filter
from gateway.oauth import downstream
from gateway.providers import registry as pipeline
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import research, sandbox
from gateway.providers.base import RiskLevel, RiskTier
from gateway.providers.registry import ToolError, ToolRegistry, published_schema
from tests.test_apex_downstream import BUSINESS, PERSONAL, _ctx, _settings

CONTRACT = json.loads((Path(__file__).parent / "fixtures" / "aim_requests.json").read_text())
MAIN = {**PERSONAL, "capabilities": ["sandboxInvesting"]}
VERSIONS = {"account": "1", "profile": "p", "policy": "q", "batch": "b"}
DECISION = {
    "item_id": "i1",
    "revision": 1,
    "origin": "PORTFOLIO",
    "action": "FX",
    "instrument_id": None,
    "proposal_ref": None,
    "thesis": "t",
    "rationale": "secret reasoning",
    "evidence_refs": [],
    "alternatives": [],
    "risk_effect": "none",
    "invalidation": "never",
    "next_review_at": None,
    "model_version": "m",
    "prompt_version": "p",
    "supersedes_id": None,
    "intent": {"kind": "FX", "from": "CAD", "to": "USD", "source_amount": "100"},
}
DECIDE = {
    "account_id": "sbx_1",
    "review_id": "r-1",
    "key": "decide-0001",
    "versions": VERSIONS,
    "decision": DECISION,
}


def specs() -> dict:
    registry = ToolRegistry()
    sandbox.register(registry)
    research.register(registry)
    return {s.name: s for s in registry._specs}


SPECS = specs()
AIM = {n: s for n, s in SPECS.items() if n.startswith("aim_")}


@pytest.fixture
def apex(monkeypatch):
    """Apex and Horizon behind httpx: ``answers[path]`` is (status, body)."""
    state = {"calls": [], "workspaces": [MAIN, BUSINESS], "answers": {}}
    settings = _settings(horizon_research_base_url="http://horizon.local")

    def send(method, url, *, params=None, json=None, headers=None, timeout=None):
        path = url.split(".local", 1)[1]
        if path == "/api/workspaces":
            return httpx.Response(200, json=state["workspaces"])
        token = headers["Authorization"].removeprefix("Bearer ")
        claims = jwt.decode(token, options={"verify_signature": False})
        state["calls"].append(
            SimpleNamespace(method=method, url=url, params=params, json=json, claims=claims)
        )
        status, body = state["answers"].get(path, (200, {"schema_version": "1.0", "data": {}}))
        if isinstance(body, str):
            return httpx.Response(status, text=body)
        return httpx.Response(status, json=body)

    for module in (sandbox, research):
        monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(httpx, "request", send)
    apex_client.clear_workspace_cache()
    yield state
    apex_client.clear_workspace_cache()


def run(name: str, args: dict):
    return SPECS[name].handler(SPECS[name].input_model(**args), _ctx(), None)


# --- the contract ---------------------------------------------------------------


def shape(schema: dict) -> object:
    """Names, required names, allowed values and bounds; not wording or how null is written."""
    options = schema.get("anyOf") or schema.get("oneOf")
    if options:
        flat = [shape(o) for o in options if o != {"type": "null"}]
        flat = [x for o in flat for x in (o if isinstance(o, list) else [o])]
        return flat[0] if len(flat) == 1 else flat
    kind = schema.get("type")
    kind = next(t for t in kind if t != "null") if isinstance(kind, list) else kind
    if kind == "object":
        return {
            "required": sorted(schema.get("required", [])),
            "closed": schema.get("additionalProperties") is False,
            "properties": {n: shape(p) for n, p in schema["properties"].items()},
        }
    if kind == "array":
        return [["array", schema.get("maxItems"), shape(schema["items"])]]
    values = [schema["const"]] if "const" in schema else schema.get("enum")
    values = sorted(v for v in values if v is not None) if values else None
    bounds = [schema.get(k) for k in ("minLength", "maxLength", "minimum", "maximum")]
    return [kind, values, *bounds]


def drop_path_ids(value: dict) -> dict:
    """The gateway is stricter on the two ids it puts in a path."""
    for name in ("account_id", "review_id"):
        value["properties"].pop(name, None)
    return value


@pytest.mark.parametrize("name", sorted(CONTRACT))
def test_the_input_is_the_one_apex_published(name):
    ours = published_schema(AIM[name])
    ours["properties"].pop("confirmation_token", None)
    assert set(ours["properties"]) == set(CONTRACT[name]["properties"])
    assert drop_path_ids(shape(ours)) == drop_path_ids(shape(CONTRACT[name]))


def test_the_twelve_tools_and_their_risk():
    assert set(AIM) == set(CONTRACT) and len(AIM) == 12
    writes = {n for n, s in AIM.items() if s.risk is RiskLevel.MUTATING}
    assert writes == {"aim_decide", "aim_preview", "aim_submit", "aim_finish", "aim_report"}
    assert {AIM[n].default_tier for n in writes} == {RiskTier.LOW}


# --- calls ----------------------------------------------------------------------


def test_a_decision_reaches_apex_as_given_with_only_the_trade_scope(apex):
    run("aim_decide", DECIDE)
    (call,) = apex["calls"]
    assert (call.method, call.url) == (
        "POST",
        "http://apex.local/api/aim/accounts/sbx_1/decisions",
    )
    sent = {k: v for k, v in DECISION.items() if k != "supersedes_id"}
    assert call.json == {
        "review_id": "r-1",
        "key": "decide-0001",
        "versions": VERSIONS,
        "decision": sent,
    }
    assert call.claims["scope"] == "apex:sandbox.trade"
    assert call.claims["act"]["client_id"] == "client-1"
    assert call.claims["aud"] == "apex-mcp-api" and "wid" not in call.claims


def test_a_read_uses_the_read_scope_and_the_query(apex):
    args = {"account_id": "sbx_1", "review_id": "r-1", "since": None, "instrument_id": "XIC.TO"}
    run("aim_journal", args)
    run("aim_reviews", {"account_id": "sbx_1", "local_date": "2027-01-04", "slot": "AM"})
    journal, reviews = apex["calls"]
    assert journal.url.endswith("/api/aim/accounts/sbx_1/reviews/r-1/journal")
    assert journal.params == {"instrument_id": "XIC.TO"}
    assert reviews.params == {"local_date": "2027-01-04", "slot": "AM"}
    assert {c.claims["scope"] for c in apex["calls"]} == {"apex:sandbox.read"}


@pytest.mark.parametrize("bad", ["../expenses", "a/b", "a?b", "..", "", "a%2fb", "a\n"])
def test_an_id_cannot_change_the_path(bad):
    with pytest.raises(ValidationError):
        sandbox.ReviewInput(account_id=bad, review_id="r-1")
    with pytest.raises(ValidationError):
        research.QueryInput(review_id=bad, dataset_id="daily_bars")


def test_a_refusal_is_returned_whole_and_other_failures_are_errors(apex):
    refusal = {
        "schema_version": "1.0",
        "error": {"code": "VERSION_CONFLICT", "retryable": True, "details": {}},
    }
    path = "/api/aim/accounts/sbx_1/status"
    apex["answers"][path] = (409, refusal)
    answer = run("aim_status", {"account_id": "sbx_1", "key": "decide-0001"})
    assert answer == refusal
    assert SPECS["aim_status"].result_error(answer) == "VERSION_CONFLICT"
    assert SPECS["aim_status"].result_error({"data": {"error": 1}}) is None

    for status, body, code in (
        (403, {"message": "no scope"}, "forbidden"),
        (502, "<html>", "provider_error"),
        (200, "<html>", "provider_error"),
    ):
        apex["answers"][path] = (status, body)
        with pytest.raises(ToolError) as failed:
            run("aim_status", {"account_id": "sbx_1"})
        assert failed.value.error_code == code


def test_the_audit_gets_the_refusal_code_and_no_reasoning(apex, monkeypatch):
    records = []
    user = SimpleNamespace(
        source="oauth",
        oauth_client_id="client-1",
        chat_id=None,
        message_id=None,
        automation_id=None,
        external_user_id="u",
        clerk_subject="user_1",
    )

    @contextmanager
    def scope():
        yield None

    monkeypatch.setattr(pipeline, "require_current_user", lambda: user)
    monkeypatch.setattr(pipeline, "session_scope", scope)
    monkeypatch.setattr(pipeline, "get_or_create_user", lambda *_: SimpleNamespace(id=1))
    monkeypatch.setattr(pipeline, "record_audit", records.append)
    monkeypatch.setattr("gateway.access.policy.enforce", lambda *_: None)
    monkeypatch.setattr(
        "gateway.access.policy.effective_tier", lambda _s, _u, spec: spec.default_tier
    )
    refusal = {"schema_version": "1.0", "error": {"code": "FORBIDDEN", "retryable": False}}
    apex["answers"]["/api/aim/accounts/sbx_1/decisions"] = (403, refusal)
    spec = SPECS["aim_decide"]
    assert pipeline._run_pipeline(spec, _settings(), DECIDE, None) == refusal
    apex["answers"].clear()
    pipeline._run_pipeline(spec, _settings(), DECIDE, None)
    assert [(r.result_status, r.error_code) for r in records] == [
        ("error", "FORBIDDEN"),
        ("ok", None),
    ]
    assert records[0].input_summary == (
        "account_id='sbx_1', key='decide-0001', review_id='r-1'"
    )


def test_the_audit_never_holds_text_amounts_or_research_filters():
    everything = {
        **DECIDE,
        "intent": DECISION["intent"],
        "narrative": "secret",
        "filters": {"instrument_id": ["secret"]},
        "query": "secret",
    }
    for name in SPECS:
        written = summarize_input(name, everything)
        assert "secret" not in written and "100" not in written, name


# --- who sees them --------------------------------------------------------------


def tools(slug: str | None) -> set[str]:
    allow = product_tool_filter(slug) if slug else aggregate_tool_filter
    return set(build_mcp(_settings(), allow).gateway_exposed)


def test_only_their_own_endpoints_serve_them():
    assert tools("apex-sandbox") == {*AIM, "system_get_current_time"}
    assert tools("horizon-research") == {
        "horizon_catalog",
        "horizon_query",
        "system_get_current_time",
    }
    others = [None, *(c.slug for c in CONNECTORS if not c.own_mount_only)]
    for slug in others:
        assert not tools(slug) & set(SPECS), slug


def test_every_other_endpoint_and_page_keeps_its_tools():
    everything = {s.name for s in build_mcp(_settings()).gateway_specs}
    assert tools(None) == everything - set(SPECS)
    catalog = [{"slug": c.slug, "tools": []} for c in CONNECTORS if not c.hidden]
    on_all = {c["slug"] for c in catalog_for_resource(catalog, None)}
    assert on_all == {c["slug"] for c in catalog} - {"apex-sandbox", "horizon-research"}
    assert [c["slug"] for c in catalog_for_resource(catalog, "apex-sandbox")] == ["apex-sandbox"]


def test_only_a_user_with_a_sandbox_workspace_is_permitted(apex):
    upstream = by_slug("apex-sandbox").upstream
    assert upstream.permits(_settings(), "user_1", "client-1", SPECS["aim_accounts"])
    apex_client.clear_workspace_cache()
    apex["workspaces"] = [BUSINESS]
    assert not upstream.permits(_settings(), "user_1", "client-1", SPECS["aim_accounts"])


def test_every_tool_has_a_plain_line_on_the_permissions_page():
    assert all(labels.summary(name) for name in SPECS)


def test_an_aim_token_says_nothing_a_caller_chose():
    token, _ = downstream.mint_apex_token(
        _settings(),
        subject="user_1",
        client_id="c",
        workspace_id=None,
        scopes=["s"],
        audience="other",
        extra={"sub": "someone", "aud": "apex-mcp-api", "cutoff": "x"},
    )
    claims = jwt.decode(token, options={"verify_signature": False})
    assert (claims["sub"], claims["aud"], claims["cutoff"]) == ("user_1", "other", "x")
