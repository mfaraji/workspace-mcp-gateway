"""Recovery check-ins: creation, retrieval, dates and time zones, duplicates, missing vs zero."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

from gateway.providers.wger.coaching import store


def key() -> str:
    return str(uuid.uuid4())


def checkin(env, user="alice", **values):
    return env.call("log_checkin", user, **values)


def utc_today():
    return datetime.now(UTC).date()


def pin_time(env, monkeypatch, *, hour: int, offset_days: int = 0):
    """Make 'now' a fixed UTC time: ``hour`` o'clock, ``offset_days`` from today."""
    moment = datetime.combine(utc_today() + timedelta(days=offset_days), datetime.min.time(), UTC)
    moment = moment.replace(hour=hour)
    monkeypatch.setattr(store, "now", lambda: moment)
    return moment


def test_the_default_date_is_the_users_calendar_date_not_the_servers(env, monkeypatch):
    moment = pin_time(env, monkeypatch, hour=2)  # 02:00 UTC = the evening before in Los Angeles
    utc = checkin(env, sleep_hours=7)
    assert utc["date"] == moment.date().isoformat()
    la = checkin(env, timezone="America/Los_Angeles", sleep_hours=6)
    assert la["date"] == (moment.date() - timedelta(days=1)).isoformat()
    assert la["created"] is True  # a different calendar day, so a different entry


def test_the_saved_timezone_is_used_when_none_is_given(env, monkeypatch):
    env.call(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="tz",
        assessment={"lifestyle": {"timezone": "Pacific/Auckland"}},
    )
    moment = pin_time(env, monkeypatch, hour=1, offset_days=1)  # strategy is already in effect
    # 01:00 UTC is 14:00 the same day in Auckland (UTC+13 in summer) or 13:00 (UTC+12)
    assert checkin(env, sleep_hours=8)["date"] == moment.date().isoformat()
    late = pin_time(env, monkeypatch, hour=20, offset_days=1)  # already the next day there
    assert checkin(env, stress=2)["date"] == (late.date() + timedelta(days=1)).isoformat()
    # an explicit date is never shifted
    explicit = (utc_today() - timedelta(days=3)).isoformat()
    assert checkin(env, day=explicit, stress=1)["date"] == explicit


def test_a_date_later_than_tomorrow_on_the_users_calendar_is_refused(env, monkeypatch):
    pin_time(env, monkeypatch, hour=12)
    tomorrow = (utc_today() + timedelta(days=1)).isoformat()
    assert checkin(env, day=tomorrow, stress=2)["date"] == tomorrow  # a late-night entry
    later = (utc_today() + timedelta(days=2)).isoformat()
    assert env.error("log_checkin", "alice", day=later, stress=2).error_code == "invalid_input"
    err = env.error("log_checkin", "alice", timezone="Mars/Base", stress=2)
    assert err.error_code == "invalid_input"


def test_logging_a_day_twice_merges_and_an_exact_repeat_changes_nothing(env):
    first = checkin(env, sleep_hours=6, stress=4)
    assert (first["created"], first["updated"]) == (True, False)
    merged = checkin(env, soreness=3)
    assert (merged["created"], merged["updated"]) == (False, True)
    assert (merged["sleep_hours"], merged["stress"], merged["soreness"]) == (6, 4, 3)
    repeat = checkin(env, soreness=3)
    assert (repeat["created"], repeat["updated"]) == (False, False)
    stored = [v for k, v in env.docs().items() if "::coach_checkin::" in k]
    assert len(stored) == 1 and len(stored[0]["entries"]) == 1  # one month document, one day


def test_entries_are_stored_per_month_and_read_back_in_date_order(env):
    today = utc_today()
    older = today - timedelta(days=40)
    for day, hours in ((today, 7), (older, 5), (today - timedelta(days=1), 6)):
        checkin(env, day=day.isoformat(), sleep_hours=hours)
    months = {v["month"] for k, v in env.docs().items() if "::coach_checkin::" in k}
    assert len(months) >= 2
    ctx = env.call("get_coaching_context", "alice", lookback_days=60, include=["recovery"])
    dates = [e["date"] for e in ctx["recovery"]["recent_entries"]]
    assert dates == sorted(dates) and older.isoformat() in dates
    assert ctx["recovery"]["days_recorded"] == 3
    assert ctx["recovery"]["average"]["sleep_hours"] == 6.0


def test_the_context_only_counts_entries_inside_its_window(env):
    checkin(env, day=(utc_today() - timedelta(days=40)).isoformat(), sleep_hours=4)
    checkin(env, sleep_hours=8)
    ctx = env.call("get_coaching_context", "alice", lookback_days=28, include=["recovery"])
    assert ctx["recovery"]["days_recorded"] == 1
    assert ctx["recovery"]["average"]["sleep_hours"] == 8.0


def test_the_context_uses_the_requested_timezone_for_today(env, monkeypatch):
    pin_time(env, monkeypatch, hour=2)
    la_day = (utc_today() - timedelta(days=1)).isoformat()
    checkin(env, timezone="America/Los_Angeles", sleep_hours=5)  # logged for the LA date
    ctx = env.call(
        "get_coaching_context", "alice", timezone="America/Los_Angeles", include=["recovery"]
    )
    assert ctx["window"]["end"] == la_day
    assert [e["date"] for e in ctx["recovery"]["recent_entries"]] == [la_day]


def test_missing_values_are_null_and_a_recorded_zero_is_a_zero(env):
    checkin(env, steps=0, sleep_hours=0, stress=3)
    checkin(env, day=(utc_today() - timedelta(days=1)).isoformat(), stress=5)
    rec = env.call("get_coaching_context", "alice", include=["recovery"])["recovery"]
    assert rec["average"]["steps"] == 0.0 and rec["average"]["sleep_hours"] == 0.0
    assert rec["average"]["stress"] == 4.0
    assert rec["average"]["soreness"] is None and rec["average"]["energy"] is None
    assert rec["values_recorded"]["steps"] == 1 and rec["values_recorded"]["soreness"] == 0
    entry = rec["recent_entries"][0]  # the day with only stress: the rest is absent, not 0
    assert "steps" not in entry and "sleep_hours" not in entry


def test_clearing_a_value_removes_it_instead_of_zeroing_it(env):
    checkin(env, stress=4, soreness=2)
    cleared = checkin(env, clear_fields=["stress"])
    assert "stress" not in cleared and cleared["soreness"] == 2
    rec = env.call("get_coaching_context", "alice", include=["recovery"])["recovery"]
    assert rec["average"]["stress"] is None and rec["values_recorded"]["stress"] == 0


def test_notes_are_encrypted_at_rest_and_never_in_audit(env):
    checkin(env, stress=2, notes="private note about my knee")
    assert "private note" not in json.dumps(env.docs())
    assert env.audits[-1].input_summary == ""
    rec = env.call("get_coaching_context", "alice", include=["recovery"])["recovery"]
    assert rec["recent_entries"][-1]["notes"] == "private note about my knee"


def test_checkins_are_isolated_per_user(env):
    checkin(env, "alice", stress=5)
    checkin(env, "bob", stress=1)
    alice = env.call("get_coaching_context", "alice", include=["recovery"])["recovery"]
    bob = env.call("get_coaching_context", "bob", include=["recovery"])["recovery"]
    assert alice["average"]["stress"] == 5.0 and bob["average"]["stress"] == 1.0


def test_two_concurrent_logs_for_the_same_day_both_land(env, monkeypatch):
    """A writer that loses the compare-and-swap retries on the fresh document."""
    from gateway.providers.wger.coaching import store as coaching_store

    repo = coaching_store.repo(coaching_store.CHECKIN)
    checkin(env, sleep_hours=7)
    real_replace = type(repo).replace
    raced = {"done": False}

    def racing(self, user_id, ident, doc, cas, **kw):
        if not raced["done"]:
            raced["done"] = True
            checkin(env, steps=9000)  # another request wins first
        return real_replace(self, user_id, ident, doc, cas, **kw)

    monkeypatch.setattr(type(repo), "replace", racing)
    out = checkin(env, stress=2)
    assert raced["done"] and out["steps"] == 9000 and out["stress"] == 2 and out["sleep_hours"] == 7
