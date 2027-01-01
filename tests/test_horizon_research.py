"""Research tools: each review's own cutoff, signed by the gateway and never seen (contract X12)."""

from __future__ import annotations

import pytest

from gateway.providers.apex import research
from gateway.providers.registry import ToolError, published_schema
from tests.test_apex_sandbox import SPECS, apex, run  # noqa: F401
from tests.test_apex_sandbox import _settings as settings

CUTOFFS = {"r-1": "2027-01-04T15:00:00.000Z", "r-2": "2027-01-04T20:00:00.000Z"}


def review_path(review: str) -> str:
    return f"/api/aim/accounts/reviews/{review}/research-context"


@pytest.fixture
def reviews(apex):  # noqa: F811
    for review, cutoff in CUTOFFS.items():
        data = {"review_id": review, "cutoff_at": cutoff}
        apex["answers"][review_path(review)] = (200, {"schema_version": "1.0", "data": data})
    return apex


def test_x12_two_reviews_each_use_their_own_cutoff(reviews):
    for review in ("r-1", "r-2", "r-1"):
        run("horizon_query", {"review_id": review, "dataset_id": "daily_bars"})
    asked = [c for c in reviews["calls"] if "horizon.local" in c.url]
    assert [(c.claims["review_id"], c.claims["cutoff"]) for c in asked] == [
        (r, CUTOFFS[r]) for r in ("r-1", "r-2", "r-1")
    ]
    for c in asked:
        assert (c.claims["aud"], c.claims["scope"]) == (
            "horizon-research-api",
            "horizon:research.read",
        )
        assert c.json == {"dataset_id": "daily_bars"}
    to_apex = [c for c in reviews["calls"] if "apex.local" in c.url]
    assert {(c.claims["aud"], c.claims["scope"]) for c in to_apex} == {
        ("apex-mcp-api", "apex:sandbox.read")
    }
    assert all("cutoff" not in c.claims for c in to_apex)


def test_a_review_apex_refuses_never_reaches_horizon(reviews):
    refusal = {"schema_version": "1.0", "error": {"code": "FORBIDDEN", "retryable": False}}
    reviews["answers"][review_path("r-9")] = (403, refusal)
    assert run("horizon_query", {"review_id": "r-9", "dataset_id": "daily_bars"}) == refusal
    assert not [c for c in reviews["calls"] if "horizon.local" in c.url]


def test_the_cutoff_is_not_an_input(reviews):
    schema = published_schema(SPECS["horizon_query"])
    assert set(schema["properties"]) == {
        "review_id", "dataset_id", "fields", "filters", "start", "end", "as_of", "cursor",
    }  # fmt: skip
    assert set(schema["required"]) == {"review_id", "dataset_id"}
    with pytest.raises(ValueError):
        research.QueryInput(review_id="r-1", dataset_id="d", cutoff="2030-01-01")


def test_the_catalog_needs_no_review_and_carries_no_cutoff(reviews):
    run("horizon_catalog", {"query": "dividends"})
    (call,) = reviews["calls"]
    assert call.url == "http://horizon.local/v1/catalog" and call.params == {"query": "dividends"}
    assert "cutoff" not in call.claims


def test_without_a_research_service_the_tool_says_so(reviews, monkeypatch):
    monkeypatch.setattr(research, "get_settings", lambda: settings())
    with pytest.raises(ToolError, match="not available"):
        run("horizon_catalog", {})
