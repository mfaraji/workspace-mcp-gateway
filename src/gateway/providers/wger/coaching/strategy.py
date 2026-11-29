"""``fitness_save_coaching_strategy``: versioned coaching strategy, independent of any routine.

Storage (Capella, see ``store.py``):

* ``coach_strategy`` is the head, one per user: the current version and its content.
* ``coach_strategy_v`` is one immutable document per version; inserting version N+1 is the commit
  point (an insert cannot overwrite, so two writers racing for N+1 cannot both win).
* The assessment is the only personal part and is stored Fernet-encrypted (``assessment_enc``).

A reader that finds version N+1 while the head still says N (a writer stopped between the two
writes) finishes the head update itself, so the head never lags for long.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.wger import common as c
from gateway.providers.wger.coaching import models as m
from gateway.providers.wger.coaching import store
from gateway.storage.capella import errors as storage
from gateway.storage.capella.models import utc_now_iso
from gateway.storage.capella.tool_errors import storage_errors

TOOL = "save_coaching_strategy"
_ROLL_FORWARD_LIMIT = 5


def head_id(ctx: CallContext) -> Any:
    return store.doc_id(ctx, "strategy")


def version_id(ctx: CallContext, version: int) -> Any:
    return store.doc_id(ctx, "strategy", version)


def _seal_content(content: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in content.items() if k != "assessment"}
    assessment = content.get("assessment")
    out["assessment_enc"] = None if assessment is None else store.seal(assessment)
    return out


def open_content(stored: dict[str, Any]) -> dict[str, Any]:
    """The plain content of a head or version document (assessment decrypted)."""
    content = dict(stored.get("content") or {})
    token = content.pop("assessment_enc", None)
    content["assessment"] = None if token is None else store.unseal(token)
    return m.normalize(content)


def _head_from_version(ctx: CallContext, vdoc: dict[str, Any]) -> dict[str, Any]:
    return store.new_doc(
        ctx,
        head_id(ctx),
        current_version=vdoc["version"],
        effective_from=vdoc["effective_from"],
        reason=vdoc["reason"],
        changed_sections=vdoc["changed_sections"],
        content=vdoc["content"],
        fingerprint=vdoc["request_fingerprint"],
    )


def load_version(ctx: CallContext, version: int) -> dict[str, Any] | None:
    try:
        doc, _cas = store.repo(store.STRATEGY_VERSION).get(ctx.user_id, version_id(ctx, version))
    except storage.DocumentNotFound:
        return None
    return doc


def load_head(ctx: CallContext) -> tuple[dict[str, Any] | None, int]:
    """The head document and its CAS, finishing a head update a crashed writer left behind."""
    repository = store.repo(store.STRATEGY)
    for _ in range(_ROLL_FORWARD_LIMIT):
        try:
            head, cas = repository.get(ctx.user_id, head_id(ctx))
        except storage.DocumentNotFound:
            first = load_version(ctx, 1)
            if first is None:
                return None, 0
            try:
                repository.insert(ctx.user_id, head_id(ctx), _head_from_version(ctx, first))
            except storage.DocumentAlreadyExists:
                pass
            continue
        newer = load_version(ctx, int(head["current_version"]) + 1)
        if newer is None:
            return head, cas
        updated = {**_head_from_version(ctx, newer), "created_at": head["created_at"]}
        try:
            repository.replace(ctx.user_id, head_id(ctx), updated, cas)
        except storage.VersionConflict:
            pass
    raise ToolError("version_conflict", "the strategy is changing; try again")


def strategy_at(ctx: CallContext, as_of: datetime) -> dict[str, Any] | None:
    """The version document in effect at ``as_of`` (``None`` if none had started yet)."""
    head, _cas = load_head(ctx)
    if head is None:
        return None
    version = int(head["current_version"])
    while version >= 1:
        doc = head if version == head["current_version"] else load_version(ctx, version)
        if doc is not None and store.parse_iso(doc["effective_from"]) <= as_of:
            return doc
        version -= 1
    return None


def resolve_timezone(
    ctx: CallContext, override: str | None = None, as_of: datetime | None = None
) -> tuple[ZoneInfo, Literal["input", "assessment", "default"]]:
    """The calendar the user lives by: the request, else the saved assessment, else UTC.

    Storage trouble never fails the caller: without a readable strategy the answer is UTC.
    """
    if override:
        return ZoneInfo(override), "input"
    try:
        doc = strategy_at(ctx, as_of or store.now())
        name = (
            ((open_content(doc) if doc else {}).get("assessment") or {}).get("lifestyle") or {}
        ).get("timezone")
        if name:
            return ZoneInfo(name), "assessment"
    except (storage.StorageError, ToolError, ZoneInfoNotFoundError, ValueError):
        pass
    return ZoneInfo("UTC"), "default"


def recent_versions(ctx: CallContext, limit: int) -> list[dict[str, Any]]:
    head, _cas = load_head(ctx)
    if head is None:
        return []
    out = []
    for version in range(
        int(head["current_version"]), max(0, int(head["current_version"]) - limit), -1
    ):
        doc = load_version(ctx, version)
        if doc is not None:
            out.append(doc)
    return out


def _merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _patch_from(args: m.SaveStrategyInput) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    for section in m.SECTIONS:
        if section not in args.model_fields_set:
            continue
        value = getattr(args, section)
        if value is None:
            continue
        if isinstance(value, list):
            patch[section] = [item.model_dump(mode="json") for item in value]
        elif hasattr(value, "model_dump"):
            # a null inside a section means "no value given", never "erase this field"
            patch[section] = value.model_dump(mode="json", exclude_unset=True, exclude_none=True)
        else:
            patch[section] = value
    return patch


def _new_content(base: dict[str, Any], args: m.SaveStrategyInput) -> dict[str, Any]:
    merged = _merge(base, _patch_from(args))
    empty = m.StrategyContent().model_dump(mode="json")
    for section in args.clear_sections:
        merged[section] = empty[section]
    try:
        return m.normalize(merged)
    except ValueError as exc:
        c.invalid(f"the strategy would be invalid after the update: {exc}")


def _result(
    ctx: CallContext, version: int, effective: str, previous: int | None, status: str, changed: list
) -> dict[str, Any]:
    return m.SaveStrategyResult(
        strategy_id=str(head_id(ctx)),
        version=version,
        effective_from=effective,
        previous_version=previous,
        status=status,  # type: ignore[arg-type]
        changed_sections=changed,
    ).model_dump(mode="json")


def _commit(args: m.SaveStrategyInput, ctx: CallContext, request_fp: str) -> dict[str, Any]:
    head, head_cas = load_head(ctx)
    current = int(head["current_version"]) if head else 0
    if args.expected_version < current:
        # A replay whose idempotency record was lost: the version it created is already stored.
        done = load_version(ctx, args.expected_version + 1)
        if done is not None and done.get("request_fingerprint") == request_fp:
            return _result(
                ctx,
                done["version"],
                done["effective_from"],
                done.get("previous_version"),
                "already_applied",
                done["changed_sections"],
            )
    if args.expected_version != current:
        raise ToolError(
            "version_conflict",
            f"expected_version is {args.expected_version} but the strategy is at version "
            f"{current}: call fitness_get_coaching_context, then retry with expected_version="
            f"{current}",
        )
    base = open_content(head) if head else m.normalize({})
    content = _new_content(base, args)
    changed = [s for s in m.SECTIONS if content[s] != base[s]]
    if head is not None and not changed:
        return _result(ctx, current, head["effective_from"], current - 1 or None, "unchanged", [])
    if head is None and not changed:
        c.invalid("nothing to save: pass at least one section")

    version = current + 1
    effective = store.iso(args.effective_from or store.now())
    vdoc = store.new_doc(
        ctx,
        version_id(ctx, version),
        version=version,
        previous_version=current or None,
        effective_from=effective,
        reason=args.reason,
        changed_sections=changed,
        request_fingerprint=request_fp,
        content=_seal_content(content),
    )
    try:
        store.repo(store.STRATEGY_VERSION).insert(ctx.user_id, version_id(ctx, version), vdoc)
    except storage.DocumentAlreadyExists:
        existing = load_version(ctx, version)
        if existing is None or existing.get("request_fingerprint") != request_fp:
            raise storage.VersionConflict(
                "another change to the strategy was saved first: call "
                "fitness_get_coaching_context and retry"
            ) from None
        vdoc = existing  # our own earlier attempt stopped before updating the head
    repository = store.repo(store.STRATEGY)
    new_head = _head_from_version(ctx, vdoc)
    try:
        if head is None:
            repository.insert(ctx.user_id, head_id(ctx), new_head)
        else:
            repository.replace(
                ctx.user_id,
                head_id(ctx),
                {**new_head, "created_at": head["created_at"], "updated_at": utc_now_iso()},
                head_cas,
            )
    except (storage.VersionConflict, storage.DocumentAlreadyExists):
        # A reader may already have rolled the head forward to our version.
        latest, _cas = load_head(ctx)
        if latest is None or int(latest["current_version"]) < version:
            raise storage.VersionConflict(
                "the strategy changed while saving: call fitness_get_coaching_context and retry"
            ) from None
    return _result(
        ctx,
        version,
        vdoc["effective_from"],
        current or None,
        "created" if not head else "updated",
        changed,
    )


def save_coaching_strategy(args: m.SaveStrategyInput, ctx: CallContext, session: Session) -> Any:
    request_fp = store.fingerprint(args.model_dump(mode="json", exclude={"idempotency_key"}))
    with storage_errors(not_found="Strategy not found."):
        held = store.claim(ctx, TOOL, args.idempotency_key, request_fp)
        if held.result is not None:
            return {**held.result, "status": "already_applied"}
        try:
            result = _commit(args, ctx, request_fp)
            store.finish(ctx, held, result)
        except storage.AmbiguousWrite:
            store.abandon(ctx, held)
            raise
        except BaseException:
            store.release(ctx, held)
            raise
    return result


def _question(args: m.SaveStrategyInput) -> str:
    sections = [
        s for s in m.SECTIONS if s in args.model_fields_set and getattr(args, s) is not None
    ]
    cleared = f" and clear {', '.join(args.clear_sections)}" if args.clear_sections else ""
    return (
        f"Save a new coaching strategy version (updating {', '.join(sections) or 'nothing'}"
        f"{cleared}). Reason: {args.reason}"
    )


DESCRIPTION = (
    "Save the user's coaching strategy as a new immutable version, independent of any workout "
    "plan: assessment (demographics: age_years, sex, height_cm; experience; lifestyle; "
    "preferences; body_composition baseline with measured/estimated/user_reported provenance; "
    "limitations; no names, emails or birthdates), goals (metric, baseline, target, priority, "
    "target date), training, cardio, nutrition and recovery strategy, adjustment rules and a "
    "review frequency. Partial updates: sections you omit keep their stored value, fields inside "
    "an object section are merged, lists (goals, adjustment_rules, limitations, phases) are "
    "replaced whole, clear_sections removes a section. Requires expected_version (the version "
    "from fitness_get_coaching_context, 0 for the first save); a mismatch is version_conflict. "
    "Every request needs an idempotency_key: a retry returns the first result with status "
    "already_applied. Personal data is stored encrypted in the gateway, never in wger; wger "
    "records are referenced by id. Returns strategy_id, version, effective_from, "
    "previous_version, status (created, updated, unchanged, already_applied) and "
    "changed_sections. A saved version never changes an existing workout plan: the plan keeps "
    "the strategy_version it was linked to until a rebalance passes a newer strategy_version."
)


def register(registry) -> None:
    c.add_tool(
        registry,
        TOOL,
        DESCRIPTION,
        m.SaveStrategyInput,
        save_coaching_strategy,
        write=True,
        preview=_question,
    )
