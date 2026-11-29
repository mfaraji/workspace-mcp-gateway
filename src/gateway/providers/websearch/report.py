"""Once-a-day usage log, one line per token (nicknames only)."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import anyio

from gateway.config import Settings
from gateway.providers.websearch.pool import month_key, utcnow
from gateway.providers.websearch.router import get_router
from gateway.providers.websearch.store import StateStore
from gateway.providers.websearch.tokens import PROVIDERS, PoolToken, load_tokens

log = logging.getLogger("gateway.web_search")


def log_daily_usage(
    store: StateStore, tokens: list[PoolToken], now: datetime | None = None
) -> bool:
    """Log each token's monthly usage once per UTC day. Returns whether it logged."""
    now = now or utcnow()
    if not tokens or not store.claim_report_day(f"{now:%Y-%m-%d}"):
        return False
    month = month_key(now)
    for provider in PROVIDERS:
        states = store.states(provider)
        usage = store.usage(provider, month)
        for token in (t for t in tokens if t.provider == provider):
            state = states.get(token.nickname)
            used = usage.get(token.nickname)
            log.info(
                "web_search.usage day=%s provider=%s token=%s group=%s month=%s used=%s "
                "limit=%s requests=%s status=%s",
                f"{now:%Y-%m-%d}",
                provider,
                token.nickname,
                "backup" if token.backup else "regular",
                month,
                f"{used.used:g}" if used else "0",
                f"{token.monthly_limit:g}" if token.monthly_limit else "none",
                used.requests if used else 0,
                state.status if state else "working",
            )
    return True


def _report_once(settings: Settings) -> None:
    router = get_router()
    log_daily_usage(router.pool.store, load_tokens(settings))


async def report_loop(settings: Settings, interval_seconds: float = 3600) -> None:
    """Check hourly; the day marker in the database keeps it to one report per day."""
    while True:
        try:
            await anyio.to_thread.run_sync(_report_once, settings)
        except Exception:  # noqa: BLE001 - reporting must never take the app down
            log.exception("web_search.usage report failed")
        await asyncio.sleep(interval_seconds)
