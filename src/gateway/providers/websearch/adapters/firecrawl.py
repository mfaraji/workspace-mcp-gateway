"""Firecrawl v2: POST /search (basic only here), POST /scrape (markdown)."""

from __future__ import annotations

import math

from gateway.providers.websearch.adapters.base import (
    Adapter,
    FailureKind,
    ProviderFailure,
    TokenFailure,
    clean,
    title_from_markdown,
)
from gateway.providers.websearch.models import PageResult, SearchHit

BASE = "https://api.firecrawl.dev/v2"


class FirecrawlAdapter(Adapter):
    name = "firecrawl"
    display = "Firecrawl"
    supports_fetch = True
    unit = "credits"

    def _headers(self, secret: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {secret}"}

    def classify(self, response):
        if response.status_code == 402:  # Payment Required: insufficient credits
            return TokenFailure(FailureKind.OUT_OF_QUOTA, "http_402")
        if response.status_code in (408, 422):
            return ProviderFailure(f"http {response.status_code}")
        return super().classify(response)

    def estimate(self, op: str, depth: str, n: int) -> float:
        return 1 if op == "fetch" else 2 * math.ceil(max(n, 1) / 10)

    def search(self, secret, query, n, depth):
        body = {"query": query, "limit": n}
        data = self.json(
            self.request("POST", f"{BASE}/search", headers=self._headers(secret), json=body)
        )
        found = data.get("data") or {}
        rows = found.get("web") if isinstance(found, dict) else found
        hits = [
            SearchHit(
                title=clean(r.get("title") or r.get("url"), 300),
                url=r["url"],
                snippet=clean(r.get("description")),
                published_date=None,  # web results carry no absolute date
            )
            for r in rows or []
            if isinstance(r, dict) and r.get("url")
        ]
        cost = data.get("creditsUsed")
        return hits, float(cost) if isinstance(cost, (int, float)) else self.estimate(
            "search", depth, n
        )

    def fetch(self, secret, url):
        body = {"url": url, "formats": ["markdown"], "onlyMainContent": True}
        data = self.json(
            self.request("POST", f"{BASE}/scrape", headers=self._headers(secret), json=body)
        )
        page = data.get("data") or {}
        markdown = page.get("markdown") if isinstance(page, dict) else None
        if not markdown:
            raise ProviderFailure("page could not be scraped")
        title = (page.get("metadata") or {}).get("title") or title_from_markdown(markdown)
        return PageResult(url, clean(title, 200) if title else None, markdown), self.estimate(
            "fetch", "basic", 1
        )

    def check(self, secret: str) -> None:
        self.request("GET", f"{BASE}/team/credit-usage", headers=self._headers(secret))
