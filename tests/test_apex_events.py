"""``apex_list_events``: overdue invoices and overspent envelopes, over all workspaces."""

from __future__ import annotations

import uuid

import pytest

from gateway.providers.apex import client as apex_client
from gateway.providers.apex import events
from gateway.providers.apex.auth import NoInput
from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError

HOME = {"id": "w-home", "name": "Home", "kind": "PERSONAL", "capabilities": ["budgets"]}
WORK = {"id": "w-work", "name": "Work", "kind": "BUSINESS", "capabilities": ["invoicing"]}
INVOICES = {
    "asOf": "2026-03-11",
    "truncated": False,
    "invoices": [
        {
            "invoiceId": "i1",
            "number": "INV-1",
            "client": {"id": "c1", "name": "Acme Ltd"},
            "dueDate": "2026-03-01",
            "amountDue": 1000,
            "currency": "CAD",
        }
    ],
}


def _line(id, name, status, remaining):
    return {"budgetLineId": id, "name": name, "status": status, "remaining": remaining}


BUDGET = {
    "month": "2026-03",
    "currency": "CAD",
    "lines": [
        _line("b1", "Groceries", "OVER_BUDGET", -42.5),
        _line("b2", "Eating out", "NEAR_LIMIT", 3),
        _line(None, "No line", "OVER_BUDGET", -1),
    ],
}


@pytest.fixture
def apex(monkeypatch):
    state = {
        "workspaces": [HOME, WORK],
        "/api/invoices/overdue": INVOICES,
        "/api/budgets/summary": BUDGET,
    }

    def call(settings, creds, method, path, **_):
        assert method == "GET"
        answer = state[path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(events, "get_settings", lambda: None)
    monkeypatch.setattr(events, "user_workspaces", lambda *a: state["workspaces"])
    monkeypatch.setattr(
        events, "apex_credentials", lambda *a, **k: apex_client.ApexCredentials("t", {})
    )
    monkeypatch.setattr(events, "apex_call", call)
    return state


def _list():
    ctx = CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")
    return events.list_events(NoInput(), ctx, None)


def test_it_lists_what_is_overdue_and_over_budget(apex):
    answer = _list()
    assert answer["complete"] is True
    budget, invoice = answer["events"]
    assert (budget["id"], budget["kind"], budget["title"]) == (
        "budget:b1:2026-03",
        "over_budget",
        "Groceries",
    )
    assert budget["reason"]["en"] == "42.50 CAD over this month's budget"
    assert (invoice["id"], invoice["title"], invoice["due"]) == (
        "invoice:i1",
        "Acme Ltd, INV-1",
        "2026-03-01",
    )
    assert "۱٬۰۰۰٫۰۰" in invoice["reason"]["fa"]


def test_a_workspace_that_cannot_be_read_makes_it_incomplete(apex):
    apex["/api/budgets/summary"] = ToolError("upstream_unavailable", "down")
    answer = _list()
    assert answer["complete"] is False
    assert [event["id"] for event in answer["events"]] == ["invoice:i1"]


def test_nothing_readable_is_an_error_and_not_an_empty_list(apex):
    apex["/api/budgets/summary"] = apex["/api/invoices/overdue"] = ToolError("x", "down")
    with pytest.raises(ToolError):
        _list()
    apex["workspaces"] = None
    with pytest.raises(ToolError):
        _list()
