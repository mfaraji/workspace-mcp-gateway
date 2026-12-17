"""Provider ordering, token failover and provider failover for search and fetch."""

from __future__ import annotations

import logging
from collections.abc import Callable
from functools import lru_cache

from gateway.config import Settings, get_settings
from gateway.providers.registry import ToolError
from gateway.providers.websearch.adapters import build_adapters
from gateway.providers.websearch.adapters.base import (
    Adapter,
    FailureKind,
    ProviderFailure,
    TokenFailure,
)
from gateway.providers.websearch.cache import ResultCache, search_key
from gateway.providers.websearch.pool import TokenPool, describe
from gateway.providers.websearch.store import PostgresStateStore, StateStore
from gateway.providers.websearch.tokens import PoolToken, load_tokens

log = logging.getLogger("gateway.web_search")

BASIC_ORDER = ("tavily", "firecrawl", "exa", "linkup")
DEEP_ORDER = ("exa", "linkup", "tavily")
FETCH_ORDER = ("firecrawl", "tavily")


class WebSearchRouter:
    def __init__(
        self,
        adapters: dict[str, Adapter],
        pool: TokenPool,
        cache: ResultCache,
        token_source: Callable[[], list[PoolToken]],
    ) -> None:
        self.adapters = adapters
        self.pool = pool
        self.cache = cache
        self.token_source = token_source

    # -- public -----------------------------------------------------------------------
    def search(self, query: str, max_results: int, depth: str, images: bool = False) -> dict:
        key = search_key(query, max_results, depth, images)
        hit = self.cache.get(key)
        if hit is not None:
            return {**hit, "cached": True}
        order = DEEP_ORDER if depth == "deep" else BASIC_ORDER
        if images:
            # Providers that return pictures go first; the rest still answer the text search.
            order = tuple(sorted(order, key=lambda name: not self.adapters[name].supports_images))
            provider, (hits, pictures) = self._run(
                "search",
                depth,
                max_results,
                order,
                lambda adapter, token: adapter.search_with_images(
                    token.secret, query, max_results, depth
                ),
            )
        else:
            provider, hits = self._run(
                "search",
                depth,
                max_results,
                order,
                lambda adapter, token: adapter.search(token.secret, query, max_results, depth),
            )
        result = {
            "query": query,
            "depth": depth,
            "provider": provider,
            "cached": False,
            "results": [h.as_dict() for h in hits[:max_results]],
        }
        if images:
            result["images"] = [p.as_dict() for p in pictures]
        self.cache.put(key, result)
        return result

    def fetch(self, url: str, max_chars: int) -> dict:
        provider, page = self._run(
            "fetch",
            "basic",
            1,
            FETCH_ORDER,
            lambda adapter, token: adapter.fetch(token.secret, url),
        )
        markdown = page.markdown
        truncated = len(markdown) > max_chars
        return {
            "url": page.url,
            "title": page.title,
            "markdown": markdown[:max_chars],
            "truncated": truncated,
            "provider": provider,
        }

    # -- failover ---------------------------------------------------------------------
    def _run(self, op, depth, n, order, call):
        all_tokens = self.token_source()
        by_provider: dict[str, list[PoolToken]] = {}
        for token in all_tokens:
            by_provider.setdefault(token.provider, []).append(token)

        report: list[str] = []
        kinds: list[str] = []  # "rate_limited" or "other" per recorded failure
        for position, provider in enumerate(order):
            adapter = self.adapters[provider]
            tokens = by_provider.get(provider, [])
            if not tokens:
                report.append(f"{adapter.display} (not configured)")
                continue
            selection = self.pool.select(provider, tokens, adapter.estimate(op, depth, n))
            parts = [f"{note.nickname}: {note.text}" for note in selection.notes]
            kinds += [
                "rate_limited" if note.kind is FailureKind.RATE_LIMITED else "other"
                for note in selection.notes
            ]
            next_provider = order[position + 1] if position + 1 < len(order) else "-"
            if not selection.ordered:
                report.append(f"{adapter.display} ({'; '.join(parts) or 'no usable token'})")
                self._log_failover(
                    "provider", op, depth, provider, "-", next_provider, "no_usable_token"
                )
                continue
            for index, token in enumerate(selection.ordered):
                try:
                    out, cost = call(adapter, token)
                except TokenFailure as failure:
                    state = self.pool.mark_failure(token, failure)
                    parts.append(f"{token.nickname}: {describe(state)}")
                    kinds.append(
                        "rate_limited" if failure.kind is FailureKind.RATE_LIMITED else "other"
                    )
                    following = (
                        selection.ordered[index + 1].nickname
                        if index + 1 < len(selection.ordered)
                        else "-"
                    )
                    self._log_failover(
                        "token", op, depth, provider, token.nickname, following, failure.kind.value
                    )
                    continue
                except ProviderFailure as failure:
                    parts.append(f"{token.nickname}: {failure.reason}")
                    kinds.append("other")
                    self._log_failover(
                        "provider",
                        op,
                        depth,
                        provider,
                        token.nickname,
                        next_provider,
                        "provider_error",
                    )
                    break
                self.pool.record_success(token, cost)
                return provider, out
            else:
                self._log_failover(
                    "provider", op, depth, provider, "-", next_provider, "all_tokens_failed"
                )
            report.append(f"{adapter.display} ({'; '.join(parts)})")

        code = (
            "rate_limited"
            if kinds and all(k == "rate_limited" for k in kinds)
            else "provider_error"
        )
        if all(line.endswith("(not configured)") for line in report):
            raise ToolError(
                "not_configured", "Web search is not configured: no API tokens are set."
            )
        what = "Web search" if op == "search" else "Page fetch"
        raise ToolError(code, f"{what} failed. Tried: {', '.join(report)}.")

    @staticmethod
    def _log_failover(kind, op, depth, provider, source, target, reason) -> None:
        log.warning(
            "web_search.failover kind=%s op=%s depth=%s provider=%s from=%s to=%s reason=%s",
            kind, op, depth, provider, source, target, reason,
        )  # fmt: skip


def build_router(settings: Settings, store: StateStore | None = None) -> WebSearchRouter:
    pool = TokenPool(store or PostgresStateStore(), settings.web_search_rate_limit_cooldown_seconds)
    return WebSearchRouter(
        build_adapters(settings.web_search_timeout_seconds),
        pool,
        ResultCache(settings.web_search_cache_ttl_seconds),
        lambda: load_tokens(settings),
    )


@lru_cache
def get_router() -> WebSearchRouter:
    return build_router(get_settings())
