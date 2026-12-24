"""Every event of the coming days, cancelled ones included, and who may see these tools."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from gateway.audit.log import summarize_input
from gateway.mcp.server import build_mcp, product_tool_filter
from gateway.providers.base import CallContext, RiskLevel
from gateway.providers.google.calendar import window
from tests.test_clerk_oauth import _settings
from tests.test_client_access import auth, store  # noqa: F401

NEW = {"google_gmail_list_changes", "google_calendar_list_window"}


class _Events:
    def __init__(self, items, page):
        self.items, self.page, self.calls = items, page, []

    def events(self):
        return self

    def list(self, **kwargs):
        self.calls.append(kwargs)
        return self

    def execute(self):
        at = int(self.calls[-1].get("pageToken") or 0)
        out = {"timeZone": "America/Toronto", "items": self.items[at : at + self.page]}
        if at + self.page < len(self.items):
            out["nextPageToken"] = str(at + self.page)
        return out


@pytest.fixture
def ctx():
    return CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")


def look(monkeypatch, ctx, items, page=250, **args):
    service = _Events(items, page)
    monkeypatch.setattr(window, "calendar_service", lambda _s, _c: service)
    monkeypatch.setattr(window, "_now", lambda: datetime(2026, 12, 23, 12, tzinfo=UTC))
    return window.list_window(window.ListWindowInput(**args), ctx, None), service.calls


def event(id, **over):
    return {
        "id": id,
        "status": "confirmed",
        "iCalUID": f"{id}@google.com",
        "summary": "Technician",
        "start": {"dateTime": "2026-12-24T10:00:00-05:00"},
        "end": {"dateTime": "2026-12-24T12:00:00-05:00"},
        "updated": "2026-12-20T10:00:00.000Z",
        "htmlLink": "https://calendar.example/e",
        "eventType": "default",
        **over,
    }


def test_the_window_asks_for_cancelled_events_and_single_occurrences(monkeypatch, ctx):
    out, [call] = look(monkeypatch, ctx, [event("a", location="Home", organizer={"self": True})])
    assert call["showDeleted"] is True and call["singleEvents"] is True
    assert call["timeMin"] == "2026-12-23T12:00:00Z" and call["timeMax"] == "2027-01-06T12:00:00Z"
    assert out["time_zone"] == "America/Toronto" and out["complete"] is True
    assert out["events"] == [
        {
            "id": "a",
            "ical_uid": "a@google.com",
            "series_id": None,
            "original_start": None,
            "status": "confirmed",
            "title": "Technician",
            "start": "2026-12-24T10:00:00-05:00",
            "end": "2026-12-24T12:00:00-05:00",
            "all_day": False,
            "location": "Home",
            "mine": True,
            "my_answer": None,
            "type": "default",
            "updated": "2026-12-20T10:00:00.000Z",
            "link": "https://calendar.example/e",
        }
    ]


def test_a_cancelled_occurrence_of_a_series_is_listed_with_its_original_start(monkeypatch, ctx):
    bare = {
        "id": "s_1",
        "status": "cancelled",
        "recurringEventId": "s",
        "originalStartTime": {"dateTime": "2026-12-25T09:00:00-05:00"},
    }
    out, _ = look(monkeypatch, ctx, [bare])
    [got] = out["events"]
    assert got["status"] == "cancelled" and got["series_id"] == "s"
    assert got["original_start"] == "2026-12-25T09:00:00-05:00" and got["start"] is None


def test_all_day_events_and_my_answer(monkeypatch, ctx):
    out, _ = look(
        monkeypatch,
        ctx,
        [
            event(
                "d",
                start={"date": "2026-12-25"},
                end={"date": "2026-12-26"},
                organizer={"email": "sara@x.example"},
                attendees=[
                    {"email": "a@x.example", "responseStatus": "declined"},
                    {"email": "me@x.example", "self": True, "responseStatus": "accepted"},
                ],
            )
        ],
    )
    [got] = out["events"]
    assert got["all_day"] and got["start"] == "2026-12-25" and got["my_answer"] == "accepted"
    assert got["mine"] is False
    assert "x.example" not in str(got)  # nobody's address


def test_the_window_follows_every_page(monkeypatch, ctx):
    items = [event(str(i)) for i in range(1100)]
    out, calls = look(monkeypatch, ctx, items[:700])
    assert len(out["events"]) == 700 and out["complete"] and len(calls) == 3
    out, _ = look(monkeypatch, ctx, items)
    assert len(out["events"]) == 1000 and out["complete"] is False


def test_the_audit_record_holds_days_only():
    assert (
        summarize_input("google_calendar_list_window", {"days": 14, "account": None}) == "days=14"
    )


# Who sees them


async def test_every_read_tool_says_it_is_read_only_and_no_other_does():
    mcp = build_mcp(_settings())
    tools = {t.name: t for t in mcp._tool_manager.list_tools()}
    assert NEW <= set(tools)
    for spec in mcp.gateway_specs:
        hint = tools[spec.name].annotations
        assert bool(hint and hint.read_only_hint) is (spec.risk is RiskLevel.READ), spec.name


def _names(product=None, connector=None):
    settings = _settings()
    allow = product_tool_filter(product) if product else None
    return set(build_mcp(settings, allow, connector).gateway_exposed)


def test_the_google_named_mounts_are_unchanged():
    from gateway.connectors.registry import GOOGLE_CALENDAR_TOOLS, GOOGLE_GMAIL_TOOLS, by_slug

    assert _names("calendar", by_slug("calendar")) == {
        "system_get_current_time",
        *GOOGLE_CALENDAR_TOOLS,
    }
    assert _names("gmail", by_slug("gmail")) == {
        "system_get_current_time",
        "download_gmail_attachment",
        *GOOGLE_GMAIL_TOOLS,
    }
    assert NEW <= _names("google") and NEW <= _names()


def test_a_client_without_the_grant_neither_sees_nor_calls_them(store):  # noqa: F811
    from gateway.access import policy
    from gateway.db.models import ClientGrant
    from gateway.providers.registry import ToolError

    scope, alice, _ = store
    settings = _settings()
    specs = {s.name: s for s in build_mcp(settings).gateway_specs}
    with scope() as session:
        grant = ClientGrant(
            user_id=alice,
            issuer=settings.clerk_issuer,
            client_id="client-a",
            tools=["google_gmail_get_message", "google_calendar_list_events"],
        )
        session.add(grant)
    with scope() as session:
        granted = policy.allowed_tools(session, alice, settings, auth())
        for name in NEW:
            assert not policy.tool_allowed(specs[name], auth(), granted)
            with pytest.raises(ToolError) as e:
                policy.enforce(session, alice, settings, auth(), specs[name])
            assert e.value.error_code == "permission_denied"
