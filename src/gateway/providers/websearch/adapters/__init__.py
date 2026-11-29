"""One adapter per upstream search provider."""

from __future__ import annotations

from gateway.providers.websearch.adapters.base import Adapter
from gateway.providers.websearch.adapters.exa import ExaAdapter
from gateway.providers.websearch.adapters.firecrawl import FirecrawlAdapter
from gateway.providers.websearch.adapters.linkup import LinkupAdapter
from gateway.providers.websearch.adapters.tavily import TavilyAdapter


def build_adapters(timeout: float) -> dict[str, Adapter]:
    """Adapters keyed by provider id."""
    return {
        a.name: a
        for a in (
            TavilyAdapter(timeout),
            FirecrawlAdapter(timeout),
            ExaAdapter(timeout),
            LinkupAdapter(timeout),
        )
    }
