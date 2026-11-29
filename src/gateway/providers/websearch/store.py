"""Persistence for token health and monthly usage.

``PostgresStateStore`` opens its own short transaction per write, so state and usage are
committed even when the tool call that caused them fails. A database outage degrades to "no
memory" (calls still fail over within one request); it never fails a search.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from gateway.db.engine import session_scope
from gateway.db.models import (
    WebSearchReportDay,
    WebSearchTokenState,
    WebSearchUsage,
)

log = logging.getLogger("gateway.web_search")

WORKING = "working"
RATE_LIMITED = "rate_limited"
OUT_OF_QUOTA = "out_of_quota"
INVALID = "invalid"


@dataclass(frozen=True)
class TokenState:
    status: str
    fingerprint: str
    until: datetime | None = None
    reason: str = ""


@dataclass(frozen=True)
class Usage:
    used: float = 0.0
    requests: int = 0


class StateStore(Protocol):
    def states(self, provider: str) -> dict[str, TokenState]: ...
    def set_state(self, provider: str, nickname: str, state: TokenState) -> None: ...
    def usage(self, provider: str, month: str) -> dict[str, Usage]: ...
    def add_usage(self, provider: str, nickname: str, month: str, cost: float) -> None: ...
    def forget(self, provider: str, nickname: str) -> None: ...
    def claim_report_day(self, day: str) -> bool: ...


class MemoryStateStore:
    """Process-local store used by tests."""

    def __init__(self) -> None:
        self._states: dict[tuple[str, str], TokenState] = {}
        self._usage: dict[tuple[str, str, str], Usage] = {}
        self._days: set[str] = set()
        self._lock = threading.Lock()

    def states(self, provider):
        with self._lock:
            return {n: s for (p, n), s in self._states.items() if p == provider}

    def set_state(self, provider, nickname, state):
        with self._lock:
            self._states[(provider, nickname)] = state

    def usage(self, provider, month):
        with self._lock:
            return {n: u for (p, n, m), u in self._usage.items() if p == provider and m == month}

    def add_usage(self, provider, nickname, month, cost):
        with self._lock:
            old = self._usage.get((provider, nickname, month), Usage())
            self._usage[(provider, nickname, month)] = Usage(old.used + cost, old.requests + 1)

    def forget(self, provider, nickname):
        with self._lock:
            self._states.pop((provider, nickname), None)
            for key in [k for k in self._usage if k[:2] == (provider, nickname)]:
                del self._usage[key]

    def claim_report_day(self, day):
        with self._lock:
            if day in self._days:
                return False
            self._days.add(day)
            return True


class PostgresStateStore:
    def states(self, provider):
        try:
            with session_scope() as session:
                rows = session.scalars(
                    select(WebSearchTokenState).where(WebSearchTokenState.provider == provider)
                ).all()
                return {
                    r.nickname: TokenState(r.status, r.fingerprint, r.until, r.reason or "")
                    for r in rows
                }
        except SQLAlchemyError:
            log.warning("web_search.store could not read token state")
            return {}

    def set_state(self, provider, nickname, state):
        values = {
            "provider": provider,
            "nickname": nickname,
            "fingerprint": state.fingerprint,
            "status": state.status,
            "until": state.until,
            "reason": state.reason[:64],
        }
        stmt = insert(WebSearchTokenState).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["provider", "nickname"],
            set_={k: v for k, v in values.items() if k not in ("provider", "nickname")}
            | {"updated_at": datetime.now().astimezone()},
        )
        self._write(stmt)

    def usage(self, provider, month):
        try:
            with session_scope() as session:
                rows = session.scalars(
                    select(WebSearchUsage).where(
                        WebSearchUsage.provider == provider, WebSearchUsage.month == month
                    )
                ).all()
                return {r.nickname: Usage(float(r.used), r.requests) for r in rows}
        except SQLAlchemyError:
            log.warning("web_search.store could not read usage")
            return {}

    def add_usage(self, provider, nickname, month, cost):
        stmt = insert(WebSearchUsage).values(
            provider=provider, nickname=nickname, month=month, used=cost, requests=1
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["provider", "nickname", "month"],
            set_={
                "used": WebSearchUsage.used + cost,
                "requests": WebSearchUsage.requests + 1,
            },
        )
        self._write(stmt)

    def forget(self, provider, nickname):
        with session_scope() as session:
            session.execute(
                delete(WebSearchTokenState).where(
                    WebSearchTokenState.provider == provider,
                    WebSearchTokenState.nickname == nickname,
                )
            )
            session.execute(
                delete(WebSearchUsage).where(
                    WebSearchUsage.provider == provider, WebSearchUsage.nickname == nickname
                )
            )

    def claim_report_day(self, day):
        stmt = (
            insert(WebSearchReportDay)
            .values(day=day)
            .on_conflict_do_nothing()
            .returning(WebSearchReportDay.day)
        )
        try:
            with session_scope() as session:
                return session.execute(stmt).first() is not None
        except SQLAlchemyError:
            log.warning("web_search.store could not claim the report day")
            return False

    def _write(self, stmt) -> None:
        try:
            with session_scope() as session:
                session.execute(stmt)
        except SQLAlchemyError:
            log.warning("web_search.store write failed")
