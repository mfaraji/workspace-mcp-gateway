"""Tests never touch the live gateway: not its database, not its document store, not its ``.env``.

The repository's ``.env`` belongs to the running gateway, and an earlier test run wrote ``itest-`` users into the
live database through it. So the settings of a test run come from here only. Tests that need Postgres get it from
``TEST_DATABASE_URL``, which must name a database with "test" in its name; without it they are skipped.
"""

from __future__ import annotations

from collections.abc import MutableMapping

from sqlalchemy.engine import make_url

UNREACHABLE = "postgresql+psycopg://nobody@127.0.0.1:1/unreachable_test?connect_timeout=1"
_PREFIXES = ("CAPELLA_", "WEB_SEARCH_", "CLERK_", "GOOGLE_", "GATEWAY_", "APEX_", "WGER_")
_NEEDED = {
    "GOOGLE_CLIENT_ID": "test-client",
    "GOOGLE_CLIENT_SECRET": "test-secret",
    "TRUSTED_OPEN_WEBUI_ORIGIN": "https://chat.example.test",
    "SESSION_SECRET": "test-session-secret",
    "CLERK_ISSUER": "https://issuer.example.test",
}


def throwaway_url(environ: MutableMapping[str, str]) -> str:
    """The database of this test run. Refuses one that is not named as a test database."""
    url = environ.get("TEST_DATABASE_URL")
    if not url:
        return UNREACHABLE
    name = make_url(url).database or ""
    if "test" not in name.lower():
        # The name only: a URL carries a password.
        raise RuntimeError(
            f"refusing to run tests on database {name!r}: its name must contain 'test'"
        )
    return url


def isolate(environ: MutableMapping[str, str]) -> None:
    """Replace whatever this process would configure the gateway with. Call before any gateway import."""
    from cryptography.fernet import Fernet

    url = throwaway_url(environ)
    for key in [k for k in environ if k.upper().startswith(_PREFIXES)]:
        del environ[key]
    environ.update(_NEEDED, DATABASE_URL=url, TOKEN_ENCRYPTION_KEY=Fernet.generate_key().decode())

    from gateway.config import Settings, get_settings

    Settings.model_config["env_file"] = None
    get_settings.cache_clear()
