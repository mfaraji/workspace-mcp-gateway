"""Adapter contract and failure classification shared by every provider."""

from __future__ import annotations

import enum
import re
from typing import Any

import httpx

from gateway.providers.websearch.models import PageResult, SearchHit, SearchImage

SNIPPET_CHARS = 600
MAX_IMAGES = 6


class FailureKind(enum.Enum):
    RATE_LIMITED = "rate_limited"
    OUT_OF_QUOTA = "out_of_quota"
    INVALID = "invalid"


class TokenFailure(Exception):
    """This token cannot serve the call right now; another token may."""

    def __init__(self, kind: FailureKind, reason: str, retry_after: int | None = None) -> None:
        super().__init__(reason)
        self.kind = kind
        self.reason = reason
        self.retry_after = retry_after


class ProviderFailure(Exception):
    """The provider failed in a way another token will not fix (5xx, timeout, bad request)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def clean(text: Any, limit: int = SNIPPET_CHARS) -> str:
    """Collapse whitespace and cut to ``limit`` characters."""
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def https_images(items: Any) -> list[SearchImage]:
    """Keep distinct https picture urls (strings or {url, description}), at most MAX_IMAGES."""
    out: list[SearchImage] = []
    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        url = item if isinstance(item, str) else item.get("url") if isinstance(item, dict) else None
        if not isinstance(url, str) or not url.startswith("https://") or url in seen:
            continue
        seen.add(url)
        description = item.get("description") if isinstance(item, dict) else ""
        out.append(SearchImage(url, clean(description, 300)))
        if len(out) == MAX_IMAGES:
            break
    return out


def title_from_markdown(markdown: str) -> str | None:
    match = re.search(r"^#\s+(.+)$", markdown, re.MULTILINE)
    return clean(match.group(1), 200) if match else None


class Adapter:
    """Base class: HTTP plumbing plus the default status-code classification."""

    name = ""
    display = ""
    supports_fetch = False
    supports_images = False
    # Tokens of this provider need a gateway-side unit label in the admin UI.
    unit = "credits"

    def __init__(self, timeout: float, transport: httpx.BaseTransport | None = None) -> None:
        self.timeout = timeout
        self.transport = transport

    # -- contract ---------------------------------------------------------------------
    def search(self, secret: str, query: str, n: int, depth: str) -> tuple[list[SearchHit], float]:
        raise NotImplementedError

    def search_with_images(
        self, secret: str, query: str, n: int, depth: str
    ) -> tuple[tuple[list[SearchHit], list[SearchImage]], float]:
        """Search and also return related pictures; providers without images return none."""
        hits, cost = self.search(secret, query, n, depth)
        return (hits, []), cost

    def fetch(self, secret: str, url: str) -> tuple[PageResult, float]:
        raise ProviderFailure("fetch is not supported")

    def estimate(self, op: str, depth: str, n: int) -> float:
        """Expected cost of one call, used to skip a token before it would exceed its budget."""
        raise NotImplementedError

    def check(self, secret: str) -> None:
        """Validate a token against a free account endpoint, if the provider has one.

        Raises ``TokenFailure(INVALID)`` for a rejected token; any other outcome means the
        token could not be verified and is accepted.
        """

    # -- plumbing ---------------------------------------------------------------------
    def classify(self, response: httpx.Response) -> TokenFailure | ProviderFailure | None:
        status = response.status_code
        if status < 400:
            return None
        if status in (401, 403):
            return TokenFailure(FailureKind.INVALID, f"http_{status}")
        if status == 429:
            return TokenFailure(
                FailureKind.RATE_LIMITED, "http_429", retry_after=_retry_after(response)
            )
        return ProviderFailure(f"http {status}")

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json: dict | None = None,
    ) -> httpx.Response:
        try:
            with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
                response = client.request(method, url, headers=headers, json=json)
        except httpx.TimeoutException:
            raise ProviderFailure("timeout") from None
        except httpx.HTTPError:
            raise ProviderFailure("network error") from None
        failure = self.classify(response)
        if failure is not None:
            raise failure
        return response

    def json(self, response: httpx.Response) -> dict:
        try:
            data = response.json()
        except ValueError:
            raise ProviderFailure("unreadable response") from None
        if not isinstance(data, dict):
            raise ProviderFailure("unexpected response")
        return data


def _retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("retry-after", "").strip()
    return int(value) if value.isdigit() else None
