"""``fitness_log_checkin``: daily recovery check-ins (sleep, stress, soreness, ...) in Capella.

wger has nowhere to keep these. One document per user and month holds a day-keyed map, so reading
a 180-day window is at most seven key reads. Logging a day again merges into that day's entry, so
a retry is naturally idempotent. Free-text notes are stored encrypted.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.wger import common as c
from gateway.providers.wger.coaching import models as m
from gateway.providers.wger.coaching import store, strategy
from gateway.storage.capella import errors as storage
from gateway.storage.capella.models import utc_now_iso
from gateway.storage.capella.tool_errors import storage_errors

TOOL = "log_checkin"
_ATTEMPTS = 4


def _month_id(ctx: CallContext, month: str) -> Any:
    return store.doc_id(ctx, "checkin", month)


def _months(first: date, last: date) -> list[str]:
    out: list[str] = []
    cursor = first.replace(day=1)
    while cursor <= last:
        out.append(cursor.strftime("%Y-%m"))
        cursor = (cursor + timedelta(days=32)).replace(day=1)
    return out


def load_checkins(ctx: CallContext, first: date, last: date) -> dict[str, dict[str, Any]]:
    """Entries by ``YYYY-MM-DD`` between the dates (inclusive); days never logged are absent."""
    repository = store.repo(store.CHECKIN)
    out: dict[str, dict[str, Any]] = {}
    for month in _months(first, last):
        try:
            doc, _cas = repository.get(ctx.user_id, _month_id(ctx, month))
        except storage.DocumentNotFound:
            continue
        for day, entry in (doc.get("entries") or {}).items():
            if first.isoformat() <= day <= last.isoformat():
                out[day] = entry
    return dict(sorted(out.items()))


def public(entry: dict[str, Any], *, with_notes: bool = False) -> dict[str, Any]:
    out = {k: v for k, v in entry.items() if k != "notes_enc"}
    out["has_notes"] = "notes_enc" in entry
    if with_notes and "notes_enc" in entry:
        out["notes"] = store.unseal(entry["notes_enc"])
    return out


def _updated_entry(old: dict[str, Any], args: m.LogCheckinInput) -> dict[str, Any]:
    entry = dict(old)
    for name in m.CHECKIN_FIELDS:
        value = getattr(args, name)
        if value is not None:
            entry[name] = value
    if args.notes is not None:
        entry["notes_enc"] = store.seal(args.notes)
    for name in args.clear_fields:
        entry.pop("notes_enc" if name == "notes" else name, None)
    return entry


def log_checkin(args: m.LogCheckinInput, ctx: CallContext, session: Session) -> Any:
    zone, _source = strategy.resolve_timezone(ctx, args.timezone)
    today = store.now().astimezone(zone).date()  # the user's calendar, not the server's
    day = args.day or today
    if day > today + timedelta(days=1):
        c.invalid("a check-in cannot be dated in the future")
    given = {n for n in m.CHECKIN_FIELDS if getattr(args, n) is not None}
    if not given and args.notes is None and not args.clear_fields:
        c.invalid("nothing to log: pass at least one value (sleep_hours, stress, soreness, ...)")
    month = day.strftime("%Y-%m")
    repository = store.repo(store.CHECKIN)
    key = day.isoformat()
    with storage_errors():
        for attempt in range(_ATTEMPTS):
            try:
                doc, cas = repository.get(ctx.user_id, _month_id(ctx, month))
            except storage.DocumentNotFound:
                doc, cas = None, 0
            old = ((doc or {}).get("entries") or {}).get(key, {})
            entry = _updated_entry(old, args)
            if doc is not None and entry == old:
                return {"date": key, "created": False, "updated": False, **public(entry)}
            stamp = utc_now_iso()
            entry["updated_at"] = stamp
            try:
                if doc is None:
                    fresh = store.new_doc(
                        ctx, _month_id(ctx, month), month=month, entries={key: entry}
                    )
                    repository.insert(ctx.user_id, _month_id(ctx, month), fresh)
                else:
                    entries = {**(doc.get("entries") or {}), key: entry}
                    repository.replace(
                        ctx.user_id,
                        _month_id(ctx, month),
                        {**doc, "entries": entries, "updated_at": stamp},
                        cas,
                    )
            except (storage.VersionConflict, storage.DocumentAlreadyExists):
                if attempt == _ATTEMPTS - 1:
                    raise
                continue
            return {"date": key, "created": not old, "updated": bool(old), **public(entry)}
    raise AssertionError("unreachable")  # pragma: no cover


DESCRIPTION = (
    "Log one day's recovery check-in: sleep_hours, sleep_quality, stress, soreness, energy "
    "(1-5 scales), resting_hr, hrv_ms, steps, sore_muscle_ids (wger muscle ids) and optional "
    "private notes. wger has no place for these, so they are kept in the gateway and read back "
    "by fitness_get_coaching_context. Logging the same date again merges into that day's entry "
    "(only the values you pass change; clear_fields removes values), so retries are safe. "
    "The date defaults to today in the user's timezone (timezone input, else the one in the "
    "strategy assessment, else UTC). Values you do not pass stay missing; they are never stored "
    "as zero."
)


def register(registry) -> None:
    c.add_tool(
        registry,
        TOOL,
        DESCRIPTION,
        m.LogCheckinInput,
        log_checkin,
        write=True,
        preview=lambda a: f"Log a recovery check-in for {a.day or 'today'}.",
    )
