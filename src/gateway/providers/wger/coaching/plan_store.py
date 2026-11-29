"""Plan heads, immutable revisions and the lease that guards a rebalance.

* ``coach_plan`` is the head for one wger routine: the current version, its normalised snapshot
  and, while a rebalance runs, a ``pending`` lease holding the undo journal.
* ``coach_plan_rev`` is one insert-only document per version. Inserting version N+1 is the commit
  point; a reader that finds it while the head still says N finishes the head update itself.
* A lease that ran out means the process died mid-rebalance: the next writer replays the stored
  undo journal against wger before doing anything else.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.coaching import store
from gateway.providers.wger.coaching.applier import undo_all
from gateway.storage.capella import errors as storage
from gateway.storage.capella.models import utc_now_iso

_ROLL_FORWARD_LIMIT = 5


def plan_id(ctx: CallContext, routine_id: int) -> Any:
    return store.doc_id(ctx, "plan", routine_id)


def revision_id(ctx: CallContext, routine_id: int, version: int) -> Any:
    return store.doc_id(ctx, "plan", routine_id, version)


@dataclass
class PlanHandle:
    routine_id: int
    head: dict[str, Any]
    cas: int
    warnings: list[str] = field(default_factory=list)


def load_revision(ctx: CallContext, routine_id: int, version: int) -> dict[str, Any] | None:
    try:
        doc, _cas = store.repo(store.PLAN_REVISION).get(
            ctx.user_id, revision_id(ctx, routine_id, version)
        )
    except storage.DocumentNotFound:
        return None
    return doc


def head_from_revision(ctx: CallContext, rev: dict[str, Any]) -> dict[str, Any]:
    return store.new_doc(
        ctx,
        plan_id(ctx, rev["routine_id"]),
        routine_id=rev["routine_id"],
        version=rev["version"],
        name=rev["snapshot_after"]["routine"]["name"],
        strategy_id=rev.get("strategy_id"),
        strategy_version=rev.get("strategy_version"),
        meta=rev["meta"],
        snapshot=rev["snapshot_after"],
        pending=None,
    )


def load_plan(ctx: CallContext, routine_id: int) -> tuple[dict[str, Any] | None, int]:
    """The head (``None`` if the coaching tools never touched this routine) and its CAS."""
    repository = store.repo(store.PLAN)
    for _ in range(_ROLL_FORWARD_LIMIT):
        try:
            head, cas = repository.get(ctx.user_id, plan_id(ctx, routine_id))
        except storage.DocumentNotFound:
            first = load_revision(ctx, routine_id, 1)
            if first is None:
                return None, 0
            try:
                repository.insert(
                    ctx.user_id, plan_id(ctx, routine_id), head_from_revision(ctx, first)
                )
            except storage.DocumentAlreadyExists:
                pass
            continue
        newer = load_revision(ctx, routine_id, int(head["version"]) + 1)
        if newer is None:
            return head, cas
        rolled = {**head_from_revision(ctx, newer), "created_at": head["created_at"]}
        try:
            repository.replace(ctx.user_id, plan_id(ctx, routine_id), rolled, cas)
        except storage.VersionConflict:
            pass
    raise ToolError("version_conflict", "the plan is changing; try again")


def tracked_routines(ctx: CallContext, routine_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Heads for those of ``routine_ids`` the coaching tools track (one key read each)."""
    out = {}
    for routine_id in routine_ids:
        head, _cas = load_plan(ctx, routine_id)
        if head is not None:
            out[routine_id] = head
    return out


def recent_revisions(ctx: CallContext, routine_id: int, limit: int) -> list[dict[str, Any]]:
    head, _cas = load_plan(ctx, routine_id)
    if head is None:
        return []
    top = int(head["version"])
    revisions = (load_revision(ctx, routine_id, v) for v in range(top, max(0, top - limit), -1))
    return [r for r in revisions if r is not None]


# --- lease ---------------------------------------------------------------------------------------


def _lease(fingerprint: str, version: int) -> dict[str, Any]:
    return {
        "version": version,
        "request_fingerprint": fingerprint,
        "lease_expires_at": store.iso(store.now() + timedelta(seconds=store.LEASE_SECONDS)),
        "undo": [],
    }


def acquire(
    ctx: CallContext,
    w: WgerClient,
    routine_id: int,
    *,
    expected_version: int,
    live: Callable[[], tuple[dict[str, Any], dict[str, Any]]],
    request_fingerprint: str,
) -> PlanHandle:
    """Take the plan lease for a rebalance (after undoing a dead writer's partial work).

    ``live()`` returns ``(snapshot, meta)`` of the routine as it is now; it is only called when
    the coaching tools have never touched the routine, to adopt it as version 0.
    """
    repository = store.repo(store.PLAN)
    head, cas = load_plan(ctx, routine_id)
    warnings: list[str] = []
    if head is not None and head.get("pending"):
        pending = head["pending"]
        if store.parse_iso(pending["lease_expires_at"]) > store.now():
            raise ToolError(
                "in_progress", "another change to this plan is running; retry in a few seconds"
            )
        failures = undo_all(w, pending.get("undo") or [])
        if failures:
            left = {**head, "pending": {**pending, "undo": [r for r, _e in reversed(failures)]}}
            repository.replace(ctx.user_id, plan_id(ctx, routine_id), left, cas)
            raise ToolError(
                "provider_error",
                "an earlier change to this plan stopped midway and could not be fully undone "
                f"({len(failures)} step(s) failed: {failures[0][1]}); fix it in wger, then retry",
            )
        warnings.append(
            "an earlier change to this plan stopped midway; its wger writes were undone first"
        )
        head = {**head, "pending": None}
        cas = repository.replace(ctx.user_id, plan_id(ctx, routine_id), head, cas)
    current = int(head["version"]) if head else 0
    if expected_version != current:
        raise ToolError(
            "version_conflict",
            f"expected_plan_version is {expected_version} but the plan is at version {current}: "
            "call fitness_get_coaching_context and retry with the current plan_version",
        )
    leased = _lease(request_fingerprint, current + 1)
    if head is None:
        live_snapshot, live_meta = live()
        head = store.new_doc(
            ctx,
            plan_id(ctx, routine_id),
            routine_id=routine_id,
            version=0,
            name=live_snapshot["routine"]["name"],
            strategy_id=None,
            strategy_version=None,
            meta=live_meta,
            snapshot=live_snapshot,
            pending=leased,
        )
        cas = repository.insert(ctx.user_id, plan_id(ctx, routine_id), head)
    else:
        head = {**head, "pending": leased, "updated_at": utc_now_iso()}
        cas = repository.replace(ctx.user_id, plan_id(ctx, routine_id), head, cas)
    return PlanHandle(routine_id, head, cas, warnings)


def journal(ctx: CallContext, handle: PlanHandle, undo: list[dict[str, Any]]) -> None:
    """Persist the undo journal (and extend the lease) before the next wger write."""
    pending = {
        **handle.head["pending"],
        "undo": list(undo),
        "lease_expires_at": store.iso(store.now() + timedelta(seconds=store.LEASE_SECONDS)),
    }
    head = {**handle.head, "pending": pending}
    handle.cas = store.repo(store.PLAN).replace(
        ctx.user_id, plan_id(ctx, handle.routine_id), head, handle.cas
    )
    handle.head = head


def release(ctx: CallContext, handle: PlanHandle) -> None:
    """Drop the lease after the wger writes were undone (best effort: a stale lease expires)."""
    head = {**handle.head, "pending": None, "updated_at": utc_now_iso()}
    try:
        handle.cas = store.repo(store.PLAN).replace(
            ctx.user_id, plan_id(ctx, handle.routine_id), head, handle.cas
        )
        handle.head = head
    except storage.StorageError:
        pass


def commit(ctx: CallContext, handle: PlanHandle, revision: dict[str, Any]) -> None:
    """Insert the immutable revision (the commit point), then move the head onto it."""
    store.repo(store.PLAN_REVISION).insert(
        ctx.user_id, revision_id(ctx, handle.routine_id, revision["version"]), revision
    )
    new_head = {**head_from_revision(ctx, revision), "created_at": handle.head["created_at"]}
    try:
        store.repo(store.PLAN).replace(
            ctx.user_id, plan_id(ctx, handle.routine_id), new_head, handle.cas
        )
    except (storage.VersionConflict, storage.DocumentNotFound):
        pass  # a reader rolls the head forward from the revision


def revision_doc(
    ctx: CallContext,
    routine_id: int,
    version: int,
    *,
    operation: str,
    fingerprint: str,
    snapshot_after: dict[str, Any],
    meta: dict[str, Any],
    **fields: Any,
) -> dict[str, Any]:
    return store.new_doc(
        ctx,
        revision_id(ctx, routine_id, version),
        routine_id=routine_id,
        version=version,
        previous_version=version - 1 or None,
        operation=operation,
        request_fingerprint=fingerprint,
        snapshot_after=snapshot_after,
        meta=meta,
        **fields,
    )
