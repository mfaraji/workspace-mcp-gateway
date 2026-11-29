"""Linkup: POST /v1/search (depth standard | deep, outputType searchResults)."""

from __future__ import annotations

import httpx

from gateway.providers.websearch.adapters.base import (
    Adapter,
    FailureKind,
    TokenFailure,
    clean,
)
from gateway.providers.websearch.models import SearchHit

BASE = "https://api.linkup.so/v1"


class LinkupAdapter(Adapter):
    name = "linkup"
    display = "Linkup"
    unit = "USD"

    def _headers(self, secret: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {secret}"}

    def estimate(self, op: str, depth: str, n: int) -> float:
        return 0.05 if depth == "deep" else 0.005

    def request(self, method, url, *, headers, json=None):
        try:
            return super().request(method, url, headers=headers, json=json)
        except TokenFailure as failure:
            # Linkup answers 429 both for "out of credit" and for "too many requests".
            if failure.reason == "http_429" and self._out_of_credit(headers):
                raise TokenFailure(FailureKind.OUT_OF_QUOTA, "http_429_credit") from None
            raise

    def _out_of_credit(self, headers: dict[str, str]) -> bool:
        """Ask the free balance endpoint; any doubt means 'just rate limited'."""
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                response = client.get(f"{BASE}/credits/balance", headers=headers)
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return False
        balance = data.get("balance") if isinstance(data, dict) else None
        return response.status_code == 200 and isinstance(balance, (int, float)) and balance <= 0

    def search(self, secret, query, n, depth):
        body = {
            "q": query,
            "depth": "deep" if depth == "deep" else "standard",
            "outputType": "searchResults",
            "maxResults": n,
        }
        data = self.json(
            self.request("POST", f"{BASE}/search", headers=self._headers(secret), json=body)
        )
        hits = [
            SearchHit(
                title=clean(r.get("name") or r.get("url"), 300),
                url=r["url"],
                snippet=clean(r.get("content")),
                published_date=r.get("publishedAt") or None,
            )
            for r in data.get("results") or []
            if isinstance(r, dict) and r.get("type", "text") == "text" and r.get("url")
        ]
        return hits, self.estimate("search", depth, n)

    def check(self, secret: str) -> None:
        self.request("GET", f"{BASE}/credits/balance", headers=self._headers(secret))
