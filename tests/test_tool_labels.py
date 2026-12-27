"""The permission screens show a plain line for every tool a user can switch on."""

from __future__ import annotations

from gateway.access import labels
from gateway.app import create_app


def test_every_personal_tool_has_a_plain_summary():
    catalog = create_app().state.access_catalog
    missing = [
        t["name"]
        for c in catalog
        # Shared services have no switches.
        if c["access_mode"] == "personal"
        for t in c["tools"]
        if not t["summary"]
    ]
    assert missing == []


def test_tools_are_grouped_by_what_they_do():
    assert labels.bucket("google_gmail_trash_message", "mutating") == "delete"
    assert labels.bucket("google_gmail_untrash_message", "mutating") == "change"
    assert labels.bucket("apex_budgets_remove_envelope", "mutating") == "delete"
    assert labels.bucket("recipes_list", "read") == "read"
    assert labels.title("apex_wealth_get_positions") == "Get positions"
    assert labels.title("apex_transactions_search") == "Transactions search"
