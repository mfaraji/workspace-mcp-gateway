"""Shared discovery and execution authorization policy."""

from __future__ import annotations

import logging
from uuid import UUID

from itsdangerous import URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from gateway.config import Settings
from gateway.connectors.base import AccessMode
from gateway.connectors.registry import CONNECTORS, by_spec
from gateway.db.models import ClientGrant, UserToolSetting
from gateway.identity.models import AuthenticatedUser
from gateway.oauth.clerk import issuer_url
from gateway.providers.base import RiskTier, ToolSpec

log = logging.getLogger("gateway.access")

# Grants are read from the database on every discovery and every call: there is no permission
# cache, so a saved, revoked or migrated grant takes effect on the next request.
POLICY_SOURCE = "client_grants"
CACHE_STATUS = "none (read-through)"


def setup_url(settings: Settings, auth: AuthenticatedUser) -> str:
    """Bind the setup link to its OAuth user, client and connector resource."""
    payload = {
        "sub": auth.clerk_subject,
        "client": auth.oauth_client_id,
        "resource": auth.oauth_resource or f"{settings.base_url.rstrip('/')}/mcp",
    }
    ticket = URLSafeTimedSerializer(settings.session_secret, salt="client-setup").dumps(payload)
    return f"{settings.base_url.rstrip('/')}/access?ticket={ticket}"


def grant_for(
    session: Session, user_id: UUID, settings: Settings, client_id: str | None
) -> ClientGrant | None:
    return session.scalar(
        select(ClientGrant).where(
            ClientGrant.user_id == user_id,
            ClientGrant.issuer == issuer_url(settings),
            ClientGrant.client_id == client_id,
        )
    )


def grant_summary(grant: ClientGrant | None, auth: AuthenticatedUser) -> dict[str, object]:
    """Non-sensitive facts about a client's grant, for diagnostics.

    ``policy_version`` is the grant's last-change time: it moves whenever the grant is saved,
    revoked or migrated. ``unrecognized`` counts granted names that belong to no connector
    (for example a retired tool prefix), the signature of a grant that no longer matches the
    registry.
    """
    names = list(grant.tools or []) if grant is not None else []
    prefixes = tuple(c.tool_prefix for c in CONNECTORS if not c.hidden)
    updated = getattr(grant, "updated_at", None)
    return {
        "client_id": auth.oauth_client_id,
        "source": POLICY_SOURCE,
        "cache": CACHE_STATUS,
        "grant_present": grant is not None,
        "grant_revoked": bool(grant.revoked) if grant is not None else None,
        "granted": len(names),
        "unrecognized": sum(
            1 for n in names if n != "system_get_current_time" and not n.startswith(prefixes)
        ),
        "policy_version": updated.isoformat() if updated is not None else None,
    }


def grant_access(
    session: Session, user_id: UUID, settings: Settings, auth: AuthenticatedUser
) -> tuple[set[str], dict[str, object]]:
    """The tools this client may use plus the diagnostics of the grant they came from."""
    if auth.source != "oauth" or not auth.oauth_client_id:
        return set(), {**grant_summary(None, auth), "reason": "not_oauth_or_no_client_id"}
    grant = grant_for(session, user_id, settings, auth.oauth_client_id)
    summary = grant_summary(grant, auth)
    if grant is None:
        return set(), {**summary, "reason": "no_grant_for_client"}
    if grant.revoked:
        return set(), {**summary, "reason": "grant_revoked"}
    return set(grant.tools), {**summary, "reason": "ok"}


def allowed_tools(
    session: Session, user_id: UUID, settings: Settings, auth: AuthenticatedUser
) -> set[str]:
    return grant_access(session, user_id, settings, auth)[0]


def log_discovery(
    summary: dict[str, object],
    *,
    resource: str | None,
    registered: int,
    authorized: int,
    final: int,
    elapsed_ms: int,
):
    """One structured line per ``tools/list``: how many tools the mount has and how many survive.

    Never contains tokens, claims other than the public client id, or any user data.
    """
    level = logging.INFO if final > 1 else logging.WARNING
    log.log(
        level,
        "authz.discovery resource=%s client_id=%s source=%s policy_version=%s cache=%s "
        "grant_present=%s "
        "grant_revoked=%s reason=%s registered=%d authorized=%d filtered=%d granted_total=%s "
        "unrecognized=%s returned=%d elapsed_ms=%d",
        resource,
        summary["client_id"],
        summary["source"],
        summary["policy_version"],
        summary["cache"],
        summary["grant_present"],
        summary["grant_revoked"],
        summary["reason"],
        registered,
        authorized,
        registered - final,
        summary["granted"],
        summary["unrecognized"],
        final,
        elapsed_ms,
    )


def tier_overrides(session: Session, user_id: UUID) -> dict[str, RiskTier]:
    """The user's stored low/medium overrides, keyed by tool name (all OAuth clients)."""
    rows = session.execute(
        select(UserToolSetting.tool_name, UserToolSetting.tier).where(
            UserToolSetting.user_id == user_id
        )
    )
    out: dict[str, RiskTier] = {}
    for name, tier in rows:
        try:
            out[name] = RiskTier(tier)
        except ValueError:  # unknown stored value: ignore, fall back to the default
            continue
    return out


def effective_tier(session: Session, user_id: UUID, spec: ToolSpec) -> RiskTier | None:
    """The tier gating ``spec`` for this user: their override, else the tool default.

    Read tools have no tier (``None``).
    """
    default = spec.default_tier
    if default is None:
        return None
    row = session.scalar(
        select(UserToolSetting.tier).where(
            UserToolSetting.user_id == user_id, UserToolSetting.tool_name == spec.name
        )
    )
    try:
        return RiskTier(row) if row else default
    except ValueError:
        return default


def is_shared(spec: ToolSpec) -> bool:
    """Never infer shared access from missing upstream credentials."""
    connector = by_spec(spec)
    return connector is not None and connector.access_mode is AccessMode.AUTHENTICATED_SHARED


def tool_allowed(spec: ToolSpec, auth: AuthenticatedUser, granted: set[str]) -> bool:
    """Common decision after OAuth middleware validates token scope and audience."""
    if spec.name == "system_get_current_time":
        return True
    if auth.source == "api_key":
        # The web-search static key: only the web connector's (shared, READ-only) tools.
        connector = by_spec(spec)
        return connector is not None and connector.slug == "web" and is_shared(spec)
    if auth.source != "oauth" or not auth.oauth_client_id:
        return False
    return is_shared(spec) or spec.name in granted


def upstream_permits(settings: Settings, auth: AuthenticatedUser, spec: ToolSpec) -> bool:
    """Whether the connector's upstream (e.g. Apex) permits this caller to use ``spec``.

    Connectors without a ``permits`` hook are unrestricted here; the client grant still
    applies. For Apex this is the user's workspaces + capabilities, so a granted tool
    that Apex would refuse is hidden from discovery and forbidden at call time.
    """
    connector = by_spec(spec)
    permits = getattr(getattr(connector, "upstream", None), "permits", None)
    if permits is None:
        return True
    return bool(permits(settings, auth.clerk_subject, auth.oauth_client_id, spec))


def subject_permits(settings: Settings, subject: str | None, spec: ToolSpec) -> bool:
    """Like :func:`upstream_permits` for browser flows that only know the Clerk subject."""
    connector = by_spec(spec)
    permits = getattr(getattr(connector, "upstream", None), "permits", None)
    if permits is None:
        return True
    return bool(permits(settings, subject, None, spec))


def permitted_catalog(
    settings: Settings,
    subject: str | None,
    catalog: list[dict],
    specs: dict[str, ToolSpec],
) -> list[dict]:
    """Drop tools the upstream (Apex) does not permit this Clerk subject to use."""
    return [
        {
            **c,
            "tools": [
                t
                for t in c["tools"]
                if t["name"] not in specs or subject_permits(settings, subject, specs[t["name"]])
            ],
        }
        for c in catalog
    ]


def personal_tool_names(catalog: list[dict]) -> set[str]:
    """Only personal tools can be selected or revoked through grant APIs."""
    return {
        t["name"]
        for c in catalog
        if c.get("access_mode", "personal") == AccessMode.PERSONAL
        for t in c["tools"]
    }


def enforce(
    session: Session, user_id: UUID, settings: Settings, auth: AuthenticatedUser, spec: ToolSpec
) -> None:
    from gateway.providers.registry import ToolError

    granted, summary = grant_access(session, user_id, settings, auth)
    if tool_allowed(spec, auth, granted):
        if not upstream_permits(settings, auth, spec):
            log.warning(
                "authz.denied client_id=%s tool=%s reason=upstream_refused",
                summary["client_id"],
                spec.name,
            )
            raise ToolError("forbidden", "Apex does not permit this tool for your account")
        return
    reason = summary["reason"] if summary["reason"] != "ok" else "tool_not_granted"
    log.warning(
        "authz.denied client_id=%s tool=%s reason=%s source=%s policy_version=%s cache=%s "
        "granted_total=%s unrecognized=%s",
        summary["client_id"],
        spec.name,
        reason,
        summary["source"],
        summary["policy_version"],
        summary["cache"],
        summary["granted"],
        summary["unrecognized"],
    )
    if auth.source != "oauth" or not auth.oauth_client_id:
        raise ToolError("permission_denied", "OAuth authentication is required")
    if not summary["grant_present"]:
        raise ToolError(
            "access_setup_required", f"Choose client permissions: {setup_url(settings, auth)}"
        )
    raise ToolError("permission_denied", "This client has no permission to call this tool")
