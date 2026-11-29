"""Gateway administrators: Clerk subjects listed in ``GATEWAY_ADMIN_SUBJECTS``.

There is no role in the database. An admin may manage the shared web-search token pool on
/connections; nothing else changes for them.
"""

from __future__ import annotations

from gateway.config import Settings
from gateway.identity.models import AuthenticatedUser


def is_admin(auth: AuthenticatedUser, settings: Settings) -> bool:
    subjects = {s.strip() for s in settings.gateway_admin_subjects.split(",") if s.strip()}
    return bool(auth.clerk_subject) and auth.clerk_subject in subjects
