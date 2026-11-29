"""``fitness_rebalance_workout_plan``: apply explicitly requested changes to future workouts.

The tool decides nothing: it applies the changes it is given, from the first unlogged iteration on
or after ``effective_from``, so earlier weeks' prescriptions and every logged set stay as they
were. Each applied change is a new immutable plan revision in Capella (reason, evidence, the
operations, a before/after diff and the resulting snapshot), so the history is auditable and an
earlier version can be restored with ``rollback_to_version`` (which is itself a new revision).

Safety: the change set is first run against an in-memory copy (nothing is written) to find what
would be rejected; only then do the wger writes start, each with an undo record that is persisted
to the plan head as it grows. A failure replays the journal backwards; if the process dies, the
next writer does it once the lease runs out. Structural edits keep stable slot-entry ids.
"""

from __future__ import annotations

import copy
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.wger import common as c
from gateway.providers.wger import metrics
from gateway.providers.wger.client import WgerClient
from gateway.providers.wger.coaching import plan_store, store, strategy
from gateway.providers.wger.coaching import snapshot as snap
from gateway.providers.wger.coaching.applier import Applier, missing_exercises, undo_all
from gateway.providers.wger.coaching.plan_models import (
    AppliedChange,
    RebalanceInput,
    RebalanceResult,
    RejectedChange,
)
from gateway.providers.wger.coaching.planner import (
    PlanContext,
    Planner,
    Rejected,
    validate_effective_from,
)
from gateway.storage.capella import errors as storage
from gateway.storage.capella.tool_errors import storage_errors

TOOL = "rebalance_workout_plan"
_APPLIED_FIELDS = AppliedChange.model_fields.keys()


def _logged_by_entry(w: WgerClient, routine_id: int) -> dict[int, set[int]]:
    rows = w.paginate("workoutlog", metrics.MAX_LOGS, routine=routine_id, ordering="date")
    out: dict[int, set[int]] = {}
    for row in rows:
        entry, iteration = row.get("slot_entry"), row.get("iteration")
        if row.get("routine") == routine_id and isinstance(entry, int) and iteration is not None:
            out.setdefault(entry, set()).add(int(iteration))
    return out


def _meta(head: dict[str, Any] | None) -> dict[str, Any]:
    return head["meta"] if head else {"start_weekday": None, "cycle_flags": None}


def _referenced_exercises(args: RebalanceInput) -> set[int]:
    return {
        ch.exercise_id
        for ch in args.changes
        if ch.operation in ("substitute_exercise", "add_exercise") and ch.exercise_id
    }


class _Plan:
    """The outcome of running the requested changes against an in-memory copy."""

    def __init__(self) -> None:
        self.accepted: list[tuple[int, Any]] = []
        self.applied: list[dict[str, Any]] = []
        self.rejected: list[RejectedChange] = []
        self.changed = False
        self.after: dict[str, Any] = {}
        self.warnings: list[str] = []


def _context(
    w: WgerClient,
    args: RebalanceInput,
    head: dict[str, Any] | None,
    state: dict[str, Any],
    effective: date,
) -> PlanContext:
    routine_id = args.routine_id
    return PlanContext(
        sequence=snap.fetch_sequence(w, routine_id),
        effective_from=effective,
        logged_by_entry=_logged_by_entry(w, routine_id),
        start_weekday=_meta(head).get("start_weekday"),
        missing_exercises=missing_exercises(w, _referenced_exercises(args)),
        profile_unit=lambda: c.profile_weight_unit(w),
    )


def _simulate(
    w: WgerClient,
    args: RebalanceInput,
    state: dict[str, Any],
    pctx: PlanContext,
    target: dict[str, Any] | None,
) -> _Plan:
    plan = _Plan()
    applier = Applier(w, copy.deepcopy(state), simulate=True)
    planner = Planner(applier, pctx)
    if target is not None:
        plan.applied = [{**item, "index": i} for i, item in enumerate(planner.restore(target))]
        plan.changed = applier.writes > 0
    else:
        for index, change in enumerate(args.changes):
            try:
                summary, changed = planner.apply(change)
            except Rejected as exc:
                plan.rejected.append(
                    RejectedChange(
                        index=index, operation=change.operation, code=exc.code, message=exc.message
                    )
                )
                continue
            plan.accepted.append((index, change))
            plan.applied.append({**summary, "index": index})
            plan.changed |= changed
    plan.after = applier.state
    plan.warnings = pctx.warnings
    return plan


def _applied(items: list[dict[str, Any]]) -> list[AppliedChange]:
    return [AppliedChange(**{k: v for k, v in i.items() if k in _APPLIED_FIELDS}) for i in items]


def _result(
    args: RebalanceInput,
    effective: date,
    previous: int,
    new: int,
    status: str,
    plan: _Plan,
    before: dict[str, Any],
    extra_warnings: list[str],
) -> RebalanceResult:
    diff = snap.diff_snapshots(before, plan.after) if plan.after else []
    warnings = list(dict.fromkeys([*extra_warnings, *plan.warnings]))
    return RebalanceResult(
        routine_id=args.routine_id,
        previous_version=previous,
        new_version=new,
        effective_from=effective.isoformat(),
        applied_changes=_applied(plan.applied) if status != "rejected" else [],
        rejected_changes=plan.rejected,
        before_after_diff=diff if status != "rejected" else [],
        validation_warnings=warnings,
        status=status,  # type: ignore[arg-type]
    )


def _rollback_target(ctx: CallContext, args: RebalanceInput, current: int) -> dict[str, Any] | None:
    if args.rollback_to_version is None:
        return None
    if args.rollback_to_version >= current:
        raise ToolError(
            "invalid_input",
            f"rollback_to_version must be an earlier version than the current one ({current})",
        )
    revision = plan_store.load_revision(ctx, args.routine_id, args.rollback_to_version)
    if revision is None:
        raise ToolError("not_found", f"plan version {args.rollback_to_version} was not found")
    return revision["snapshot_after"]


def _check_strategy(ctx: CallContext, args: RebalanceInput) -> None:
    if (
        args.strategy_version is not None
        and strategy.load_version(ctx, args.strategy_version) is None
    ):
        c.invalid(
            f"strategy version {args.strategy_version} was not found: save it with "
            "fitness_save_coaching_strategy first"
        )


def _preview(
    w: WgerClient, ctx: CallContext, args: RebalanceInput, effective: date, fingerprint: str
) -> RebalanceResult:
    head, _cas = plan_store.load_plan(ctx, args.routine_id)
    current = int(head["version"]) if head else 0
    if args.expected_plan_version != current:
        raise ToolError(
            "version_conflict",
            f"expected_plan_version is {args.expected_plan_version} but the plan is at version "
            f"{current}: call fitness_get_coaching_context and retry",
        )
    _check_strategy(ctx, args)
    state = snap.fetch_structure(w, args.routine_id)
    target = _rollback_target(ctx, args, current)
    pctx = _context(w, args, head, state, effective)
    plan = _simulate(w, args, state, pctx, target)
    notes = _drift_warning(head, state)
    status = "preview"
    return _result(args, effective, current, current, status, plan, state, notes)


def _drift_warning(head: dict[str, Any] | None, live: dict[str, Any]) -> list[str]:
    if head is None:
        return []
    drift = snap.diff_snapshots(head["snapshot"], live)
    if not drift:
        return []
    return [
        f"the routine was edited outside the coaching tools since version {head['version']} "
        f"({len(drift)} difference(s)); the current wger state was used as the starting point"
    ]


def _replay(
    ctx: CallContext, args: RebalanceInput, head: dict[str, Any] | None, fingerprint: str
) -> dict[str, Any] | None:
    """The stored result of this very request, if its revision was already committed."""
    current = int(head["version"]) if head else 0
    if args.expected_plan_version >= current:
        return None
    revision = plan_store.load_revision(ctx, args.routine_id, args.expected_plan_version + 1)
    if revision is not None and revision.get("request_fingerprint") == fingerprint:
        return revision["result"]
    return None


def rebalance_workout_plan(args: RebalanceInput, ctx: CallContext, session: Session) -> Any:
    w = c.api(ctx, session)
    effective = args.effective_from or date.today()
    validate_effective_from(effective)
    request = args.model_dump(mode="json", exclude={"idempotency_key", "dry_run"})
    fingerprint = store.fingerprint(request)
    # Not yours (or not there) is "not_found" before anything else is considered.
    live = snap.fetch_structure(w, args.routine_id)

    if args.adopt_existing:
        with storage_errors(not_found="Plan not found."):
            if args.dry_run:
                return _adopt_preview(w, ctx, args, live, effective).model_dump(mode="json")
            return _adopt(w, ctx, args, live, effective, fingerprint)

    if args.dry_run:
        with storage_errors(not_found="Plan not found."):
            return _preview(w, ctx, args, effective, fingerprint).model_dump(mode="json")

    with storage_errors(not_found="Plan not found."):
        held = store.claim(ctx, TOOL, args.idempotency_key, fingerprint)
        if held.result is not None:
            return {**held.result, "status": "already_applied"}
        head, _cas = plan_store.load_plan(ctx, args.routine_id)
        stored = _replay(ctx, args, head, fingerprint)
        if stored is not None:
            _finish_quietly(ctx, held, stored)
            return {**stored, "status": "already_applied"}

        handle: plan_store.PlanHandle | None = None
        applier: Applier | None = None
        committed = False
        try:
            _check_strategy(ctx, args)
            handle = plan_store.acquire(
                ctx,
                w,
                args.routine_id,
                expected_version=args.expected_plan_version,
                live=lambda: (
                    snap.fetch_structure(w, args.routine_id),
                    _meta(None),
                ),
                request_fingerprint=fingerprint,
            )
            head = handle.head
            current = int(head["version"])
            state = snap.fetch_structure(w, args.routine_id)
            target = _rollback_target(ctx, args, current)
            notes = [*handle.warnings, *_drift_warning(head, state)]
            pctx = _context(w, args, head, state, effective)
            plan = _simulate(w, args, state, pctx, target)

            blocked = bool(plan.rejected) and not args.allow_partial
            if blocked or (not plan.accepted and target is None):
                plan_store.release(ctx, handle)
                store.release(ctx, held)
                return _result(
                    args, effective, current, current, "rejected", plan, state, notes
                ).model_dump(mode="json")
            if not plan.changed:
                result = _result(args, effective, current, current, "unchanged", plan, state, notes)
                payload = result.model_dump(mode="json")
                plan_store.release(ctx, handle)
                _finish_quietly(ctx, held, payload)
                return payload

            live_pctx = _context(w, args, head, state, effective)
            applier = Applier(
                w,
                copy.deepcopy(state),
                journal=lambda undo: plan_store.journal(ctx, handle, undo),
            )
            planner = Planner(applier, live_pctx)
            live_applied: list[dict[str, Any]] = []
            if target is not None:
                live_applied = [
                    {**item, "index": i} for i, item in enumerate(planner.restore(target))
                ]
            else:
                for index, change in plan.accepted:
                    try:
                        summary, _changed = planner.apply(change)
                        live_applied.append({**summary, "index": index})
                    except Rejected as exc:  # the simulation accepted it: wger state moved
                        raise ToolError(
                            "version_conflict",
                            f"change {index} could no longer be applied ({exc.message}): the "
                            "routine changed while rebalancing; nothing was kept, retry",
                        ) from None
            plan.after = applier.state
            plan.applied = live_applied  # the real ids of anything created, not the simulation's
            plan.warnings = live_pctx.warnings

            version = current + 1
            result = _result(args, effective, current, version, "applied", plan, state, notes)
            payload = result.model_dump(mode="json")
            revision = plan_store.revision_doc(
                ctx,
                args.routine_id,
                version,
                operation="rollback" if target is not None else "rebalance",
                fingerprint=fingerprint,
                snapshot_after=applier.state,
                meta=_meta(head),
                effective_from=effective.isoformat(),
                reason=args.reason,
                evidence=[e.model_dump(mode="json") for e in args.evidence],
                strategy_id=(
                    str(strategy.head_id(ctx)) if args.strategy_version else head.get("strategy_id")
                ),
                strategy_version=args.strategy_version or head.get("strategy_version"),
                applied_changes=payload["applied_changes"],
                rejected_changes=payload["rejected_changes"],
                diff=payload["before_after_diff"],
                rollback_of=args.rollback_to_version,
                result=payload,
                warnings=payload["validation_warnings"],
                # the routine as it was before the coaching tools first changed it
                baseline_snapshot=state if current == 0 else None,
            )
            plan_store.commit(ctx, handle, revision)
            committed = True
            _finish_quietly(ctx, held, payload)
            return payload
        except storage.AmbiguousWrite:
            store.abandon(ctx, held)
            raise
        except BaseException as exc:
            if committed:
                raise
            _unwind(ctx, w, held, handle, applier, exc)
            raise


# --- adopting an existing routine ----------------------------------------------------------------


def _snapshot_counts(state: dict[str, Any]) -> dict[str, int]:
    days = state["days"]
    return {
        "days": len(days),
        "slots": sum(len(d["slots"]) for d in days),
        "entries": sum(len(s["entries"]) for d in days for s in d["slots"]),
        "configs": sum(
            len(rows) for _d, _s, e in snap.all_entries(state) for rows in e["configs"].values()
        ),
    }


def _adoption_meta(state: dict[str, Any]) -> dict[str, Any]:
    """Weekday labels only when the routine is a plain 7-day cycle starting on its start date."""
    routine, days = state["routine"], state["days"]
    start = routine.get("start")
    weekly = len(days) == 7 and not routine.get("fit_in_week") and bool(start)
    return {
        "start_weekday": date.fromisoformat(start).isoweekday() if weekly else None,
        "cycle_flags": [not d["is_rest"] for d in days] or None,
        "adopted": True,
    }


def _adoption_warnings(state: dict[str, Any], effective: date) -> list[str]:
    warnings = []
    counts = _snapshot_counts(state)
    if not counts["entries"]:
        warnings.append("the routine has no exercises yet: there is nothing to record")
    end = state["routine"].get("end")
    if end and date.fromisoformat(end) < effective:
        warnings.append(f"the routine ended on {end}")
    return warnings


def _adoption_result(
    args: RebalanceInput, state: dict[str, Any], effective: date, status: str, warnings: list[str]
) -> RebalanceResult:
    counts = _snapshot_counts(state)
    return RebalanceResult(
        routine_id=args.routine_id,
        previous_version=0,
        new_version=1 if status != "preview" else 0,
        effective_from=effective.isoformat(),
        applied_changes=[
            AppliedChange(
                index=0,
                operation="adopt_existing",
                note=(
                    f"recorded {counts['entries']} exercise(s) in {counts['days']} day(s) as "
                    "plan version 1; nothing in wger was changed"
                ),
            )
        ],
        rejected_changes=[],
        before_after_diff=[],
        validation_warnings=warnings,
        status=status,  # type: ignore[arg-type]
        adopted={"routine_name": state["routine"].get("name"), **counts},
    )


def _already_tracked(version: int) -> ToolError:
    return ToolError(
        "invalid_input",
        f"this routine is already tracked (plan version {version}); adopt_existing only applies "
        "to a routine the coaching tools have not touched",
    )


def _adopt_preview(
    w: WgerClient, ctx: CallContext, args: RebalanceInput, state: dict[str, Any], effective: date
) -> RebalanceResult:
    head, _cas = plan_store.load_plan(ctx, args.routine_id)
    current = int(head["version"]) if head else 0
    if args.expected_plan_version != current:
        raise ToolError(
            "version_conflict",
            f"expected_plan_version is {args.expected_plan_version} but the plan is at version "
            f"{current}: call fitness_get_coaching_context and retry",
        )
    if current > 0:
        raise _already_tracked(current)
    _check_strategy(ctx, args)
    return _adoption_result(args, state, effective, "preview", _adoption_warnings(state, effective))


def _adopt(
    w: WgerClient,
    ctx: CallContext,
    args: RebalanceInput,
    state: dict[str, Any],
    effective: date,
    fingerprint: str,
) -> dict[str, Any]:
    """Record the routine as plan version 1. No wger write happens, so there is nothing to undo."""
    held = store.claim(ctx, TOOL, args.idempotency_key, fingerprint)
    if held.result is not None:
        return {**held.result, "status": "already_applied"}
    head, _cas = plan_store.load_plan(ctx, args.routine_id)
    stored = _replay(ctx, args, head, fingerprint)
    if stored is not None:
        _finish_quietly(ctx, held, stored)
        return {**stored, "status": "already_applied"}
    handle: plan_store.PlanHandle | None = None
    committed = False
    try:
        _check_strategy(ctx, args)
        handle = plan_store.acquire(
            ctx,
            w,
            args.routine_id,
            expected_version=args.expected_plan_version,
            live=lambda: (state, _adoption_meta(state)),
            request_fingerprint=fingerprint,
        )
        if int(handle.head["version"]) > 0:
            raise _already_tracked(int(handle.head["version"]))
        warnings = [*handle.warnings, *_adoption_warnings(state, effective)]
        result = _adoption_result(args, state, effective, "adopted", warnings)
        payload = result.model_dump(mode="json")
        revision = plan_store.revision_doc(
            ctx,
            args.routine_id,
            1,
            operation="adopt",
            fingerprint=fingerprint,
            snapshot_after=state,
            meta=_adoption_meta(state),
            effective_from=effective.isoformat(),
            reason=args.reason,
            evidence=[e.model_dump(mode="json") for e in args.evidence],
            strategy_id=str(strategy.head_id(ctx)) if args.strategy_version else None,
            strategy_version=args.strategy_version,
            applied_changes=payload["applied_changes"],
            rejected_changes=[],
            diff=[],
            rollback_of=None,
            result=payload,
            warnings=warnings,
            baseline_snapshot=state,
        )
        plan_store.commit(ctx, handle, revision)
        committed = True
        _finish_quietly(ctx, held, payload)
        return payload
    except storage.AmbiguousWrite:
        store.abandon(ctx, held)
        raise
    except BaseException:
        if not committed:
            if handle is not None:
                plan_store.release(ctx, handle)
            store.release(ctx, held)
        raise


def _finish_quietly(ctx: CallContext, held: store.Claim, payload: dict[str, Any]) -> None:
    try:
        store.finish(ctx, held, payload)
    except (storage.StorageError, ToolError):
        pass  # a retry recognises the committed revision by its fingerprint


def _unwind(
    ctx: CallContext,
    w: WgerClient,
    held: store.Claim,
    handle: plan_store.PlanHandle | None,
    applier: Applier | None,
    exc: BaseException,
) -> None:
    """Undo this attempt's wger writes; free the lease and key when that worked."""
    failures = undo_all(w, applier.undo) if applier is not None and applier.undo else []
    if handle is not None and failures:
        try:
            plan_store.journal(ctx, handle, [r for r, _e in reversed(failures)])
        except (storage.StorageError, ToolError):
            pass
        store.abandon(ctx, held)
        if isinstance(exc, ToolError):
            raise ToolError(
                exc.error_code,
                f"{exc} Some wger changes could not be undone ({failures[0][1]}); the next "
                "request for this plan will finish undoing them.",
            ) from exc
        return
    if handle is not None:
        plan_store.release(ctx, handle)
    store.release(ctx, held)
    if isinstance(exc, ToolError) and applier is not None and applier.undo:
        raise ToolError(exc.error_code, f"{exc} The wger changes made so far were undone.") from exc


def _question(args: RebalanceInput) -> str:
    start = args.effective_from or date.today()
    if args.adopt_existing:
        what = "start tracking this routine as plan version 1 without changing it"
    elif args.rollback_to_version is not None:
        what = f"restore the future workouts of plan version {args.rollback_to_version}"
    else:
        operations = sorted({ch.operation for ch in args.changes})
        what = f"apply {len(args.changes)} change(s) ({', '.join(operations)}) to future workouts"
    return f"On wger routine {args.routine_id}, {what} from {start}. Reason: {args.reason}"


DESCRIPTION = (
    "Apply explicitly requested changes to the FUTURE of a workout routine; it makes no coaching "
    "decisions. Changes take effect from the first scheduled, still-unlogged workout on or after "
    "effective_from (default today), so earlier weeks' prescriptions and all logged sets are "
    "untouched. Operations: update_prescription (sets, min/max reps, weight, RiR, rest), "
    "update_progression (replaces the later steps), substitute_exercise, add_exercise, "
    "remove_exercise, reorder_exercise, update_schedule (day name/notes/rest, weekday swap, "
    "routine end). Slot entry ids stay stable. Requires expected_plan_version (from "
    "fitness_get_coaching_context; 0 if the coaching tools have not touched this routine) and "
    "an idempotency_key. Stores the reason and evidence with every new plan version. dry_run="
    "true returns the before/after diff without writing; rollback_to_version restores an "
    "earlier version's future prescriptions as a NEW version. If any change is rejected nothing "
    "is applied unless allow_partial=true. wger has no transactions: a failure undoes the "
    "writes made so far. adopt_existing=true (with expected_plan_version=0, no changes) brings "
    "an existing wger routine under version control without changing anything: its current "
    "prescriptions become plan version 1, optionally linked to strategy_version. Returns "
    "previous_version, new_version, applied_changes, rejected_changes, before_after_diff, "
    "validation_warnings, adopted (for an adoption) and status."
)


def register(registry) -> None:
    c.add_tool(
        registry,
        TOOL,
        DESCRIPTION,
        RebalanceInput,
        rebalance_workout_plan,
        write=True,
        preview=_question,
    )
