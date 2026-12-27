"""Who is signed in, for the page header. Best effort: a missing name never blocks a page."""

from __future__ import annotations

from urllib.parse import quote

import httpx

from gateway.config import Settings

_emails: dict[str, str] = {}


def account_email(settings: Settings, subject: str | None) -> str | None:
    """The signed-in user's primary email address, from Clerk."""
    if not subject or not settings.clerk_backend_api_key:
        return None
    if subject in _emails:
        return _emails[subject]
    try:
        response = httpx.get(
            f"https://api.clerk.com/v1/users/{quote(subject, safe='')}",
            headers={
                "Authorization": "Bearer " + settings.clerk_backend_api_key.get_secret_value()
            },
            timeout=4,
        )
        response.raise_for_status()
        user = response.json()
        addresses = {a["id"]: a["email_address"] for a in user.get("email_addresses", [])}
        email = addresses.get(user.get("primary_email_address_id"))
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if isinstance(email, str) and email:
        _emails[subject] = email
        return email
    return None
