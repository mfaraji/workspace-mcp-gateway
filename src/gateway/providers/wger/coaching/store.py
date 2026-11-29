"""Capella persistence for the coaching tools.

Every document is owner-scoped through :class:`OwnedDocumentRepository` (keys embed the owner,
reads verify it) and all of them live in one scope/collection, told apart by ``doc_type``. Ids are
deterministic ``uuid5`` values so a retry always addresses the same document; all access is by
key, so no index is needed.

Idempotency: every write tool claims ``(tool, idempotency_key)`` first. A finished claim returns
its stored result; the same key with a different request is refused; a claim whose lease ran out
is taken over so the tool can undo or finish what the crashed attempt left behind.
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from gateway.config import get_settings
from gateway.crypto.tokens import get_cipher
from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.storage.capella import errors as storage
from gateway.storage.capella.client import get_client
from gateway.storage.capella.models import utc_now_iso
from gateway.storage.capella.repository import OwnedDocumentRepository

# Fixed namespace for the ids below. Never change it: doing so would orphan stored documents
# and make retries create duplicates.
NAMESPACE = uuid.UUID("3f8c1d52-7a0e-5b94-a6c3-90d1e2f4b7a8")
SCHEMA_VERSION = 1

STRATEGY = "coach_strategy"
STRATEGY_VERSION = "coach_strategy_v"
PLAN = "coach_plan"
PLAN_REVISION = "coach_plan_rev"
CHECKIN = "coach_checkin"
IDEMPOTENCY = "coach_idem"

LEASE_SECONDS = 300
IDEMPOTENCY_RETENTION = timedelta(days=30)


def repo(doc_type: str) -> OwnedDocumentRepository:
    """Owner-scoped repository over ``<bucket>.<fitness scope>.<fitness collection>``."""
    settings = get_settings()
    return OwnedDocumentRepository(
        get_client(settings),
        scope=settings.capella_fitness_scope,
        collection=settings.capella_fitness_collection,
        doc_type=doc_type,
    )


def doc_id(ctx: CallContext, *parts: Any) -> uuid.UUID:
    """The deterministic id of a document: the same inputs always give the same id."""
    return uuid.uuid5(NAMESPACE, ":".join([str(ctx.user_id), *map(str, parts)]))


def new_doc(ctx: CallContext, ident: uuid.UUID, **fields: Any) -> dict[str, Any]:
    now = utc_now_iso()
    return {
        "id": str(ident),
        "owner_user_id": str(ctx.user_id),
        "schema_version": SCHEMA_VERSION,
        "created_at": now,
        "updated_at": now,
        **fields,
    }


def now() -> datetime:
    return datetime.now(UTC)


def iso(when: datetime) -> str:
    return when.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# -- encryption ---------------------------------------------------------------------------------


def seal(value: Any) -> str:
    """Encrypt a JSON value with the gateway's Fernet key (it also protects provider tokens)."""
    return get_cipher().encrypt(canonical(value)).decode()


def unseal(token: str) -> Any:
    return json.loads(get_cipher().decrypt(token.encode()))


# -- fingerprints -------------------------------------------------------------------------------


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def short_token(value: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode()).digest())[:10].decode()


# -- idempotency --------------------------------------------------------------------------------


@dataclass
class Claim:
    """A held idempotency key. ``result`` is set when the request already completed."""

    tool: str
    key: str
    fingerprint: str
    ident: uuid.UUID
    doc: dict[str, Any]
    cas: int
    result: dict[str, Any] | None = None
    # Resources a crashed earlier attempt recorded before it stopped (e.g. a routine id).
    leftovers: dict[str, Any] = field(default_factory=dict)

    @property
    def resumed(self) -> bool:
        return bool(self.leftovers)


def _lease_end() -> str:
    return iso(now() + timedelta(seconds=LEASE_SECONDS))


def claim(ctx: CallContext, tool: str, key: str, request_fingerprint: str) -> Claim:
    """Hold ``(tool, key)`` for this request, or return the finished result of an earlier one."""
    ident = doc_id(ctx, "idem", tool, key)
    repository = repo(IDEMPOTENCY)
    doc = new_doc(
        ctx,
        ident,
        tool=tool,
        state="pending",
        fingerprint=request_fingerprint,
        lease_expires_at=_lease_end(),
        resources={},
        result=None,
    )
    try:
        cas = repository.insert(ctx.user_id, ident, doc, expiry=IDEMPOTENCY_RETENTION)
        return Claim(tool, key, request_fingerprint, ident, doc, cas)
    except storage.DocumentAlreadyExists:
        pass
    existing, cas = repository.get(ctx.user_id, ident)
    if existing.get("fingerprint") != request_fingerprint:
        raise ToolError(
            "invalid_input",
            "this idempotency_key was already used for a different request; "
            "use a new key for a new request, or resend the original request to retry it",
        )
    if existing.get("state") == "done":
        return Claim(
            tool, key, request_fingerprint, ident, existing, cas, result=existing.get("result")
        )
    lease = existing.get("lease_expires_at")
    if existing.get("state") == "pending" and lease and parse_iso(lease) > now():
        raise ToolError(
            "in_progress",
            "a request with this idempotency_key is still running; retry in a few seconds",
        )
    # An earlier attempt stopped without finishing: take it over and hand back what it left.
    taken = {
        **existing,
        "state": "pending",
        "lease_expires_at": _lease_end(),
        "updated_at": utc_now_iso(),
    }
    try:
        cas = repository.replace(ctx.user_id, ident, taken, cas, expiry=IDEMPOTENCY_RETENTION)
    except storage.VersionConflict:
        raise ToolError(
            "in_progress", "another retry of this idempotency_key is running; try again shortly"
        ) from None
    leftovers = dict(existing.get("resources") or {})
    return Claim(tool, key, request_fingerprint, ident, taken, cas, leftovers=leftovers)


def _write_claim(ctx: CallContext, held: Claim, doc: dict[str, Any]) -> None:
    doc["updated_at"] = utc_now_iso()
    held.cas = repo(IDEMPOTENCY).replace(
        ctx.user_id, held.ident, doc, held.cas, expiry=IDEMPOTENCY_RETENTION
    )
    held.doc = doc


def record_resources(ctx: CallContext, held: Claim, **resources: Any) -> None:
    """Remember ids created so far (and extend the lease) so a crash can be cleaned up."""
    doc = {
        **held.doc,
        "resources": {**held.doc.get("resources", {}), **resources},
        "lease_expires_at": _lease_end(),
    }
    _write_claim(ctx, held, doc)


def finish(ctx: CallContext, held: Claim, result: dict[str, Any]) -> None:
    """Mark the request done and keep its result for replays."""
    _write_claim(ctx, held, {**held.doc, "state": "done", "result": result})


def release(ctx: CallContext, held: Claim) -> None:
    """Drop the claim after a clean failure so the same key can be retried."""
    try:
        repo(IDEMPOTENCY).remove(ctx.user_id, held.ident, held.cas)
    except (storage.StorageError, ToolError):
        pass


def abandon(ctx: CallContext, held: Claim) -> None:
    """Keep the claim with its resources but let the next retry take it over immediately."""
    doc = {**held.doc, "state": "failed", "lease_expires_at": iso(now() - timedelta(seconds=1))}
    try:
        _write_claim(ctx, held, doc)
    except (storage.StorageError, ToolError):
        pass
