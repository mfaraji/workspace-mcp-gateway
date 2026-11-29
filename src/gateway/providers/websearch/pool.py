"""Token health, quota accounting and round-robin selection.

States: ``working``; ``rate_limited`` (skipped until a cooldown ends); ``out_of_quota``
(skipped until the 1st of next month, UTC); ``invalid`` (skipped until the token changes or
an admin resets it). A token is also skipped *before* it would exceed its monthly budget.
Every state change is logged by nickname only.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from gateway.providers.websearch.adapters.base import FailureKind, TokenFailure
from gateway.providers.websearch.store import (
    INVALID,
    OUT_OF_QUOTA,
    RATE_LIMITED,
    WORKING,
    StateStore,
    TokenState,
)
from gateway.providers.websearch.tokens import PoolToken

log = logging.getLogger("gateway.web_search")

_STATUS_OF = {
    FailureKind.RATE_LIMITED: RATE_LIMITED,
    FailureKind.OUT_OF_QUOTA: OUT_OF_QUOTA,
    FailureKind.INVALID: INVALID,
}
_MAX_COOLDOWN = 3600


def utcnow() -> datetime:
    return datetime.now(UTC)


def month_key(now: datetime) -> str:
    return f"{now:%Y-%m}"


def next_month_start(now: datetime) -> datetime:
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, tzinfo=UTC)


def describe(state: TokenState) -> str:
    if state.status == RATE_LIMITED and state.until:
        return f"rate-limited until {state.until:%H:%M}Z"
    if state.status == OUT_OF_QUOTA:
        budget = " (gateway monthly budget)" if state.reason == "gateway_quota" else ""
        return (
            f"out of quota until {state.until:%Y-%m-%d}{budget}" if state.until else "out of quota"
        )
    if state.status == INVALID:
        return "invalid token"
    return "unavailable"


@dataclass(frozen=True)
class Note:
    """Why a token was not tried (nickname + human text + failure kind)."""

    nickname: str
    text: str
    kind: FailureKind | None


@dataclass(frozen=True)
class Selection:
    ordered: list[PoolToken]
    notes: list[Note]


class TokenPool:
    def __init__(
        self,
        store: StateStore,
        cooldown_seconds: int = 60,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self.store = store
        self.cooldown = cooldown_seconds
        self.now = now
        self._counters: dict[tuple[str, bool], int] = {}
        self._lock = threading.Lock()

    # -- selection --------------------------------------------------------------------
    def select(self, provider: str, tokens: list[PoolToken], estimate: float) -> Selection:
        """Usable tokens in rotation order (regular group first; backup only if none)."""
        now = self.now()
        states = self.store.states(provider)
        usage = self.store.usage(provider, month_key(now))
        available: dict[bool, list[PoolToken]] = {False: [], True: []}
        notes: list[Note] = []

        for token in tokens:
            state = states.get(token.nickname)
            if state is not None and state.fingerprint != token.fingerprint:
                if state.status != WORKING:
                    self._log_change(token, state.status, WORKING, None, "token_changed")
                self.store.set_state(
                    provider, token.nickname, TokenState(WORKING, token.fingerprint)
                )
                state = None
            if state is not None and state.status != WORKING:
                if state.status == INVALID:
                    notes.append(Note(token.nickname, describe(state), FailureKind.INVALID))
                    continue
                if state.until is not None and state.until > now:
                    notes.append(Note(token.nickname, describe(state), _kind(state.status)))
                    continue
                self.store.set_state(
                    provider, token.nickname, TokenState(WORKING, token.fingerprint)
                )
                self._log_change(token, state.status, WORKING, None, "recovered")

            limit = token.monthly_limit
            if limit > 0:
                used = usage[token.nickname].used if token.nickname in usage else 0.0
                if used >= limit:
                    full = TokenState(
                        OUT_OF_QUOTA, token.fingerprint, next_month_start(now), "gateway_quota"
                    )
                    self.store.set_state(provider, token.nickname, full)
                    self._log_change(token, WORKING, OUT_OF_QUOTA, full.until, "gateway_quota")
                    notes.append(Note(token.nickname, describe(full), FailureKind.OUT_OF_QUOTA))
                    continue
                if used + estimate > limit:
                    notes.append(
                        Note(token.nickname, "monthly budget nearly used", FailureKind.OUT_OF_QUOTA)
                    )
                    continue
            available[token.backup].append(token)

        # Regular tokens first; backups are appended so they are reached only once every
        # regular token has failed (or none was usable) - including within this call.
        regular = self._rotate(provider, False, available[False], advance=True)
        backups = self._rotate(provider, True, available[True], advance=not regular)
        group = regular + backups
        return Selection(group, notes)

    def _rotate(
        self, provider: str, backup: bool, group: list[PoolToken], advance: bool
    ) -> list[PoolToken]:
        if not group:
            return []
        with self._lock:
            counter = self._counters.get((provider, backup), 0)
            if advance:
                self._counters[(provider, backup)] = counter + 1
        start = counter % len(group)
        return group[start:] + group[:start]

    # -- outcomes ---------------------------------------------------------------------
    def mark_failure(self, token: PoolToken, failure: TokenFailure) -> TokenState:
        now = self.now()
        until: datetime | None = None
        if failure.kind is FailureKind.RATE_LIMITED:
            seconds = failure.retry_after if failure.retry_after else self.cooldown
            until = now + timedelta(seconds=max(1, min(seconds, _MAX_COOLDOWN)))
        elif failure.kind is FailureKind.OUT_OF_QUOTA:
            until = next_month_start(now)
        state = TokenState(_STATUS_OF[failure.kind], token.fingerprint, until, failure.reason)
        self.store.set_state(token.provider, token.nickname, state)
        self._log_change(token, WORKING, state.status, until, failure.reason)
        return state

    def record_success(self, token: PoolToken, cost: float) -> None:
        self.store.add_usage(token.provider, token.nickname, month_key(self.now()), cost)

    def reset(self, token: PoolToken, reason: str = "admin_reset") -> None:
        old = self.store.states(token.provider).get(token.nickname)
        self.store.set_state(token.provider, token.nickname, TokenState(WORKING, token.fingerprint))
        if old is not None and old.status != WORKING:
            self._log_change(token, old.status, WORKING, None, reason)

    # -- logging ----------------------------------------------------------------------
    @staticmethod
    def _log_change(
        token: PoolToken, old: str, new: str, until: datetime | None, reason: str
    ) -> None:
        level = logging.ERROR if new == INVALID else logging.INFO
        if new in (RATE_LIMITED, OUT_OF_QUOTA):
            level = logging.WARNING
        log.log(
            level,
            "web_search.token_state provider=%s token=%s from=%s to=%s until=%s reason=%s",
            token.provider,
            token.nickname,
            old,
            new,
            until.isoformat() if until else "-",
            reason,
        )


def _kind(status: str) -> FailureKind | None:
    return {RATE_LIMITED: FailureKind.RATE_LIMITED, OUT_OF_QUOTA: FailureKind.OUT_OF_QUOTA}.get(
        status
    )
