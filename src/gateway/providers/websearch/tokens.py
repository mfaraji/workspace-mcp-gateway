"""Pool tokens: parsed from the environment and loaded from the encrypted UI store."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlalchemy import select

from gateway.config import Settings
from gateway.crypto.tokens import get_cipher, hash_token
from gateway.db.engine import session_scope
from gateway.db.models import WebSearchToken

log = logging.getLogger("gateway.web_search")

PROVIDERS = ("tavily", "firecrawl", "exa", "linkup")
NICKNAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")


@dataclass(frozen=True)
class PoolToken:
    provider: str
    nickname: str
    secret: str = field(repr=False)
    backup: bool = False
    monthly_limit: float = 0  # 0 = no gateway-side cap
    source: str = "env"  # "env" | "ui"

    @property
    def fingerprint(self) -> str:
        return hash_token(self.secret)[:16]

    @property
    def key(self) -> tuple[str, str]:
        return (self.provider, self.nickname)


def provider_limit(settings: Settings, provider: str) -> float:
    return float(getattr(settings, f"web_search_{provider}_monthly_limit"))


def parse_env_tokens(
    raw: str, provider: str, backup: bool, var_name: str, limit: float
) -> list[PoolToken]:
    """Parse ``nickname=token,nickname=token``; bad entries are skipped and named by index."""
    tokens: list[PoolToken] = []
    seen: set[str] = set()
    for index, entry in enumerate(e.strip() for e in raw.split(",")):
        if not entry:
            continue
        nickname, sep, secret = entry.partition("=")
        nickname, secret = nickname.strip(), secret.strip()
        if not sep or not secret:
            log.warning(
                "web_search.config %s entry %d is not nickname=token; skipped", var_name, index
            )
        elif not NICKNAME_RE.match(nickname):
            log.warning(
                "web_search.config %s entry %d has an invalid nickname; skipped", var_name, index
            )
        elif nickname in seen:
            log.warning(
                "web_search.config %s entry %d repeats nickname %s; skipped",
                var_name,
                index,
                nickname,
            )
        else:
            seen.add(nickname)
            tokens.append(PoolToken(provider, nickname, secret, backup, limit, "env"))
    return tokens


def env_tokens(settings: Settings) -> list[PoolToken]:
    out: list[PoolToken] = []
    for provider in PROVIDERS:
        for backup in (False, True):
            attr = f"web_search_{provider}_{'backup_' if backup else ''}tokens"
            value = getattr(settings, attr)
            if value is None or not value.get_secret_value().strip():
                continue
            limit = (
                float(settings.web_search_backup_monthly_limit)
                if backup
                else provider_limit(settings, provider)
            )
            out.extend(
                parse_env_tokens(value.get_secret_value(), provider, backup, attr.upper(), limit)
            )
    return out


def ui_tokens(settings: Settings) -> list[PoolToken]:
    """Tokens an admin added on /connections (always regular priority)."""
    with session_scope() as session:
        rows = session.scalars(select(WebSearchToken).order_by(WebSearchToken.created_at)).all()
    cipher = get_cipher()
    out = []
    for row in rows:
        try:
            secret = cipher.decrypt(row.encrypted_token)
        except Exception:  # noqa: BLE001 - a bad ciphertext must not break search
            log.error(
                "web_search.config token=%s provider=%s cannot be decrypted",
                row.nickname,
                row.provider,
            )
            continue
        out.append(
            PoolToken(
                row.provider,
                row.nickname,
                secret,
                False,
                provider_limit(settings, row.provider),
                "ui",
            )
        )
    return out


def merge(env: list[PoolToken], ui: list[PoolToken]) -> list[PoolToken]:
    """Env tokens win; a repeated (provider, nickname) is dropped with a warning."""
    merged: dict[tuple[str, str], PoolToken] = {}
    for token in [*env, *ui]:
        if token.key in merged:
            log.warning(
                "web_search.config provider=%s token=%s defined twice; keeping the %s one",
                token.provider,
                token.nickname,
                merged[token.key].source,
            )
            continue
        merged[token.key] = token
    return list(merged.values())


def load_tokens(settings: Settings, include_ui: bool = True) -> list[PoolToken]:
    ui: list[PoolToken] = []
    if include_ui:
        try:
            ui = ui_tokens(settings)
        except Exception:  # noqa: BLE001 - search keeps working on env tokens if the DB is down
            log.exception("web_search.config could not load UI tokens")
    return merge(env_tokens(settings), ui)
