"""Small wger write primitives, each with an undo record.

wger has no transactions across resources, so every write the coaching tools make goes through
an :class:`Applier`. It keeps the working snapshot in step with what it writes and appends one
JSON-serialisable undo record per write (``created``, ``patched`` or ``deleted``). Replaying the
journal backwards (:func:`undo_all`) puts the routine back as it was, whether the failure
happened a moment ago or in a process that died (the journal is persisted as it grows).

With ``simulate=True`` nothing is written: the same code runs against the in-memory snapshot, so
a dry run and the real run see identical results.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

from gateway.providers.registry import ToolError
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.coaching import snapshot as snap

Journal = Callable[[list[dict[str, Any]]], None]
_FOREIGN_KEYS = ("slot", "slot_entry", "day", "routine")
_ENTRY_BODY_KEYS = ("type", "comment", "order", "repetition_unit", "weight_unit")


def missing_exercises(w: WgerClient, ids: set[int]) -> set[int]:
    """The ids that are not in wger's exercise catalog (checked in chunks of 100)."""
    found: set[int] = set()
    wanted = sorted(ids)
    for start in range(0, len(wanted), 100):
        chunk = wanted[start : start + 100]
        rows = w.paginate("exerciseinfo", len(chunk), id__in=chunk)
        found.update(r["id"] for r in rows if isinstance(r.get("id"), int))
    return ids - found


def _config_body(entry_id: int, row: dict[str, Any], key: str) -> dict[str, Any]:
    return {
        "slot_entry": entry_id,
        "iteration": row["iteration"],
        "value": snap.wire_value(key, row["value"]),
        "operation": row["operation"],
        "step": row["step"],
        "repeat": row["repeat"],
    }


class Applier:
    def __init__(
        self,
        w: WgerClient,
        state: dict[str, Any],
        *,
        simulate: bool = False,
        journal: Journal | None = None,
    ) -> None:
        self.w = w
        self.state = state
        self.simulate = simulate
        self.journal = journal
        self.undo: list[dict[str, Any]] = []
        self.writes = 0
        self._synthetic = 0

    # -- plumbing ---------------------------------------------------------------------------

    def _record(self, record: dict[str, Any]) -> None:
        self.undo.append(record)
        self.writes += 1
        if self.journal is not None and not self.simulate:
            self.journal(self.undo)

    def _post(self, path: str, body: dict[str, Any]) -> int:
        if self.simulate:
            self._synthetic -= 1
            return self._synthetic
        created = self.w.post(path, body)
        ident = created["id"] if isinstance(created, dict) else None
        if not isinstance(ident, int):
            raise ToolError("provider_error", f"wger did not return an id when creating {path}")
        return ident

    def _patch(self, path: str, ident: int, fields: dict[str, Any]) -> None:
        if not self.simulate:
            self.w.patch(f"{path}/{ident}", fields)

    def _delete(self, path: str, ident: int) -> None:
        if not self.simulate:
            self.w.delete(f"{path}/{ident}")

    # -- configs -----------------------------------------------------------------------------

    def set_config(
        self,
        entry: dict[str, Any],
        key: str,
        iteration: int,
        value: float,
        *,
        operation: str = "r",
        step: str = "na",
        repeat: bool = True,
    ) -> bool:
        """Set one prescription value at an iteration (create or update). ``False`` if no-op."""
        path = snap.endpoint(key)
        rows = entry["configs"][key]
        existing = next((r for r in rows if r["iteration"] == iteration), None)
        if iteration == 1:
            operation, step = "r", "na"
        if operation == "r":
            step = "na"
        wanted = {"value": value, "operation": operation, "step": step, "repeat": repeat}
        if existing is not None:
            if all(existing[k] == v for k, v in wanted.items()):
                return False
            old = {
                "value": snap.wire_value(key, existing["value"]),
                "operation": existing["operation"],
                "step": existing["step"],
                "repeat": existing["repeat"],
            }
            fields = {**wanted, "value": snap.wire_value(key, value)}
            self._patch(path, existing["id"], fields)
            self._record({"kind": "patched", "path": path, "id": existing["id"], "old": old})
            existing.update(wanted)
            return True
        body = {
            "slot_entry": entry["id"],
            "iteration": iteration,
            **{**wanted, "value": snap.wire_value(key, value)},
        }
        ident = self._post(path, body)
        self._record({"kind": "created", "path": path, "id": ident})
        rows.append({"id": ident, "iteration": iteration, **wanted})
        rows.sort(key=lambda r: r["iteration"])
        return True

    def delete_config(self, entry: dict[str, Any], key: str, row: dict[str, Any]) -> None:
        path = snap.endpoint(key)
        recreate = {"path": path, "body": _config_body(entry["id"], row, key)}
        self._delete(path, row["id"])
        self._record({"kind": "deleted", "path": path, "id": row["id"], "recreate": recreate})
        entry["configs"][key] = [r for r in entry["configs"][key] if r["id"] != row["id"]]

    # -- plain field patches ------------------------------------------------------------------

    def _patch_fields(
        self, path: str, target: dict[str, Any], fields: dict[str, Any], state_keys: dict[str, str]
    ) -> bool:
        """PATCH the fields that differ; ``state_keys`` maps a wger field to the snapshot key."""
        changed = {f: v for f, v in fields.items() if target.get(state_keys.get(f, f)) != v}
        if not changed:
            return False
        old = {f: target.get(state_keys.get(f, f)) for f in changed}
        self._patch(path, target["id"], changed)
        self._record({"kind": "patched", "path": path, "id": target["id"], "old": old})
        for f, v in changed.items():
            target[state_keys.get(f, f)] = v
        return True

    def patch_entry(self, entry: dict[str, Any], **fields: Any) -> bool:
        return self._patch_fields("slot-entry", entry, fields, {"exercise": "exercise_id"})

    def patch_slot(self, slot: dict[str, Any], **fields: Any) -> bool:
        return self._patch_fields("slot", slot, fields, {})

    def patch_day(self, day: dict[str, Any], **fields: Any) -> bool:
        return self._patch_fields("day", day, fields, {})

    def patch_routine(self, **fields: Any) -> bool:
        routine = self.state["routine"]
        return self._patch_fields("routine", routine, fields, {})

    # -- structure ----------------------------------------------------------------------------

    def add_slot(self, day: dict[str, Any], order: int, comment: str = "") -> dict[str, Any]:
        body = {"day": day["id"], "order": order, **({"comment": comment} if comment else {})}
        ident = self._post("slot", body)
        self._record({"kind": "created", "path": "slot", "id": ident})
        slot = {"id": ident, "order": order, "comment": comment, "entries": []}
        day["slots"].append(slot)
        day["slots"].sort(key=lambda s: (s["order"], s["id"]))
        return slot

    def add_entry(
        self,
        slot: dict[str, Any],
        exercise_id: int,
        *,
        order: int,
        entry_type: str = "normal",
        repetition_unit: int | None = None,
        weight_unit: int | None = None,
        comment: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "slot": slot["id"],
            "exercise": exercise_id,
            "type": entry_type,
            "order": order,
        }
        if repetition_unit is not None:
            body["repetition_unit"] = repetition_unit
        if weight_unit is not None:
            body["weight_unit"] = weight_unit
        if comment:
            body["comment"] = comment
        ident = self._post("slot-entry", body)
        self._record({"kind": "created", "path": "slot-entry", "id": ident})
        entry = {
            "id": ident,
            "order": order,
            "exercise_id": exercise_id,
            "type": entry_type,
            "repetition_unit": repetition_unit,
            "weight_unit": weight_unit,
            "comment": comment,
            "configs": {key: [] for key in snap.CONFIG_KEYS},
        }
        slot["entries"].append(entry)
        slot["entries"].sort(key=lambda e: (e["order"], e["id"]))
        return entry

    def delete_entry(self, slot: dict[str, Any], entry: dict[str, Any]) -> None:
        children = [
            {"path": snap.endpoint(key), "body": _config_body(entry["id"], row, key)}
            for key, rows in entry["configs"].items()
            for row in rows
        ]
        body = {"slot": slot["id"], "exercise": entry["exercise_id"]}
        body.update({k: entry[k] for k in _ENTRY_BODY_KEYS if entry.get(k) not in (None, "")})
        recreate = {"path": "slot-entry", "body": body, "children": children}
        self._delete("slot-entry", entry["id"])
        self._record(
            {"kind": "deleted", "path": "slot-entry", "id": entry["id"], "recreate": recreate}
        )
        slot["entries"] = [e for e in slot["entries"] if e["id"] != entry["id"]]

    def delete_slot(self, day: dict[str, Any], slot: dict[str, Any]) -> None:
        body = {"day": day["id"], "order": slot["order"]}
        if slot["comment"]:
            body["comment"] = slot["comment"]
        recreate = {"path": "slot", "body": body}
        self._delete("slot", slot["id"])
        self._record({"kind": "deleted", "path": "slot", "id": slot["id"], "recreate": recreate})
        day["slots"] = [s for s in day["slots"] if s["id"] != slot["id"]]

    def snapshot(self) -> dict[str, Any]:
        return copy.deepcopy(self.state)


def undo_all(w: WgerClient, undo: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    """Reverse a journal, newest first.

    Returns the ``(record, error)`` pairs that could not be undone (empty = clean), so the caller
    can keep just those: replaying a record that already succeeded would repeat it.
    """
    failures: list[tuple[dict[str, Any], str]] = []
    idmap: dict[int, int] = {}

    def mapped(body: dict[str, Any]) -> dict[str, Any]:
        return {k: idmap.get(v, v) if k in _FOREIGN_KEYS else v for k, v in body.items()}

    for record in reversed(undo):
        path, ident = record["path"], idmap.get(record["id"], record["id"])
        try:
            if record["kind"] == "created":
                try:
                    w.delete(f"{path}/{ident}")
                except ToolError as exc:
                    if exc.error_code != "not_found":  # already gone (e.g. its parent was undone)
                        raise
            elif record["kind"] == "patched":
                w.patch(f"{path}/{ident}", record["old"])
            elif record["kind"] == "deleted":
                recreate = record["recreate"]
                created = w.post(recreate["path"], mapped(recreate["body"]))
                idmap[record["id"]] = created["id"]
                for child in recreate.get("children", []):
                    w.post(child["path"], mapped({**child["body"], "slot_entry": created["id"]}))
        except ToolError as exc:
            failures.append((record, f"{record['kind']} {path}/{ident}: {exc}"))
    return failures
