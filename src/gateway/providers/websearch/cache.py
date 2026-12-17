"""In-memory TTL + LRU cache for search results.

Memory only on purpose: queries are free text and must never be persisted. The gateway runs
as one process, so a process-local cache is the cache.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any


def search_key(query: str, max_results: int, depth: str, images: bool = False) -> str:
    normalized = re.sub(r"\s+", " ", query).strip().casefold()
    kind = "search+images" if images else "search"
    return hashlib.sha256(f"{kind}|{normalized}|{max_results}|{depth}".encode()).hexdigest()


class ResultCache:
    def __init__(
        self,
        ttl_seconds: float,
        max_entries: int = 2000,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            if self._clock() - entry[0] >= self.ttl:
                del self._items[key]
                return None
            self._items.move_to_end(key)
            return entry[1]

    def put(self, key: str, value: Any) -> None:
        if self.ttl <= 0:
            return
        with self._lock:
            self._items[key] = (self._clock(), value)
            self._items.move_to_end(key)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
