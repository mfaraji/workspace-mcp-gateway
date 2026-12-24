"""Every event of the coming days, cancelled ones included, for a client that compares two looks.

A full picture each time rather than a sync token: a window that slides over repeating events is
simpler to compare than to follow, and after an outage there is nothing to catch up on.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import Field
from sqlalchemy.orm import Session

from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.google.calendar.common import PROVIDER, calendar_service
from gateway.providers.google.common import GoogleAccountInput

PAGE = 250
MAX_EVENTS = 1000


class ListWindowInput(GoogleAccountInput):
    calendar_id: str = Field("primary", max_length=1024, description="Calendar id, or 'primary'.")
    days: int = Field(14, ge=1, le=60, description="How many days from now.")


def _now() -> datetime:
    return datetime.now(UTC)


def _rfc3339(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _moment(value: dict | None) -> str | None:
    return (value or {}).get("dateTime") or (value or {}).get("date")


def describe(ev: dict) -> dict[str, Any]:
    """An event's facts. A cancelled occurrence may have nothing but its id and original start."""
    me: dict = next((a for a in ev.get("attendees") or [] if a.get("self")), {})
    return {
        "id": ev.get("id"),
        "ical_uid": ev.get("iCalUID"),
        "series_id": ev.get("recurringEventId"),
        "original_start": _moment(ev.get("originalStartTime")),
        "status": ev.get("status"),
        "title": ev.get("summary"),
        "start": _moment(ev.get("start")),
        "end": _moment(ev.get("end")),
        "all_day": "date" in (ev.get("start") or {}),
        "location": ev.get("location"),
        "mine": bool((ev.get("organizer") or {}).get("self")),
        "my_answer": me.get("responseStatus"),
        "type": ev.get("eventType"),
        "updated": ev.get("updated"),
        "link": ev.get("htmlLink"),
    }


def list_window(args: ListWindowInput, ctx: CallContext, session: Session) -> dict[str, Any]:
    service = calendar_service(session, ctx)
    now = _now()
    params: dict[str, Any] = {
        "calendarId": args.calendar_id,
        "timeMin": _rfc3339(now),
        "timeMax": _rfc3339(now + timedelta(days=args.days)),
        "singleEvents": True,
        "showDeleted": True,
        "maxResults": PAGE,
    }
    events: list[dict] = []
    time_zone = None
    while True:
        resp = service.events().list(**params).execute()
        time_zone = time_zone or resp.get("timeZone")
        events.extend(describe(ev) for ev in resp.get("items") or [])
        token = resp.get("nextPageToken")
        if not token or len(events) >= MAX_EVENTS:
            break
        params["pageToken"] = token
    return {
        "time_zone": time_zone,
        "complete": not token and len(events) <= MAX_EVENTS,
        "events": events[:MAX_EVENTS],
    }


def register(registry) -> None:
    registry.add(
        ToolSpec(
            name="google_calendar_list_window",
            provider=PROVIDER,
            risk=RiskLevel.READ,
            read_only_hint=True,
            description=(
                "For watching a calendar: every event of the coming days with its series, status "
                "(cancelled ones too), last change and the user's answer. To answer a question "
                "about the user's schedule, use google_calendar_list_events instead."
            ),
            input_model=ListWindowInput,
            handler=list_window,
        )
    )
