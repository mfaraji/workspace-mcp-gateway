"""Tavily: POST /search (basic | advanced), POST /extract (markdown)."""

from __future__ import annotations

from gateway.providers.websearch.adapters.base import (
    Adapter,
    FailureKind,
    ProviderFailure,
    TokenFailure,
    clean,
    https_images,
    title_from_markdown,
)
from gateway.providers.websearch.models import PageResult, SearchHit

BASE = "https://api.tavily.com"


class TavilyAdapter(Adapter):
    name = "tavily"
    display = "Tavily"
    supports_fetch = True
    supports_images = True
    unit = "credits"

    def _headers(self, secret: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {secret}"}

    def classify(self, response):
        # 432: key/plan usage limit exceeded; 433: pay-as-you-go limit exceeded.
        if response.status_code in (432, 433):
            return TokenFailure(FailureKind.OUT_OF_QUOTA, f"http_{response.status_code}")
        return super().classify(response)

    def estimate(self, op: str, depth: str, n: int) -> float:
        if op == "fetch":
            return 1
        return 2 if depth == "deep" else 1

    def search(self, secret, query, n, depth):
        hits, _images, cost = self._search(secret, query, n, depth, images=False)
        return hits, cost

    def search_with_images(self, secret, query, n, depth):
        hits, images, cost = self._search(secret, query, n, depth, images=True)
        return (hits, images), cost

    def _search(self, secret, query, n, depth, images):
        body = {
            "query": query,
            "max_results": n,
            "search_depth": "advanced" if depth == "deep" else "basic",
            "include_published_date": True,
            "include_usage": True,
        }
        if images:
            body["include_images"] = True
            body["include_image_descriptions"] = True
        data = self.json(
            self.request("POST", f"{BASE}/search", headers=self._headers(secret), json=body)
        )
        hits = [
            SearchHit(
                title=clean(r.get("title") or r.get("url"), 300),
                url=r["url"],
                snippet=clean(r.get("content")),
                published_date=r.get("published_date") or None,
            )
            for r in data.get("results") or []
            if isinstance(r, dict) and r.get("url")
        ]
        cost = (data.get("usage") or {}).get("credits")
        credits = (
            float(cost) if isinstance(cost, (int, float)) else self.estimate("search", depth, n)
        )
        return hits, https_images(data.get("images")), credits

    def fetch(self, secret, url):
        body = {"urls": [url], "format": "markdown"}
        data = self.json(
            self.request("POST", f"{BASE}/extract", headers=self._headers(secret), json=body)
        )
        results = data.get("results") or []
        if not results or not results[0].get("raw_content"):
            # HTTP 200 with the page in failed_results: another token will not help.
            raise ProviderFailure("page could not be extracted")
        markdown = str(results[0]["raw_content"])
        return PageResult(url, title_from_markdown(markdown), markdown), self.estimate(
            "fetch", "basic", 1
        )

    def check(self, secret: str) -> None:
        self.request("GET", f"{BASE}/usage", headers=self._headers(secret))
