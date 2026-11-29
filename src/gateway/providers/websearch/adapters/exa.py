"""Exa: POST /search (type auto | deep) with highlights as snippets."""

from __future__ import annotations

from gateway.providers.websearch.adapters.base import (
    Adapter,
    FailureKind,
    TokenFailure,
    clean,
)
from gateway.providers.websearch.models import SearchHit

BASE = "https://api.exa.ai"


class ExaAdapter(Adapter):
    name = "exa"
    display = "Exa"
    unit = "USD"

    def _headers(self, secret: str) -> dict[str, str]:
        return {"x-api-key": secret}

    def classify(self, response):
        if response.status_code == 402:  # credits used up / budget exceeded
            return TokenFailure(FailureKind.OUT_OF_QUOTA, "http_402")
        return super().classify(response)

    def estimate(self, op: str, depth: str, n: int) -> float:
        base = 0.012 if depth == "deep" else 0.007
        return base + 0.001 * n  # highlights are billed per page

    def search(self, secret, query, n, depth):
        body = {
            "query": query,
            "numResults": n,
            "type": "deep" if depth == "deep" else "auto",
            "contents": {"highlights": True},
        }
        data = self.json(
            self.request("POST", f"{BASE}/search", headers=self._headers(secret), json=body)
        )
        hits = []
        for r in data.get("results") or []:
            if not isinstance(r, dict) or not r.get("url"):
                continue
            highlights = r.get("highlights")
            snippet = " … ".join(highlights) if isinstance(highlights, list) else r.get("text")
            hits.append(
                SearchHit(
                    title=clean(r.get("title") or r["url"], 300),
                    url=r["url"],
                    snippet=clean(snippet),
                    published_date=r.get("publishedDate") or None,
                )
            )
        cost = (data.get("costDollars") or {}).get("total")
        return hits, float(cost) if isinstance(cost, (int, float)) else self.estimate(
            "search", depth, n
        )
