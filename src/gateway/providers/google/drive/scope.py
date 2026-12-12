"""Enforce a Drive account's folder sharing (see :mod:`.sharing`) on every tool call.

Drive has no "descendant of" query, so two strategies are used:

* single files are checked by walking their ``parents`` up to a shared folder;
* listings (search, recent files) expand the shared folders into their folder tree
  (breadth first, capped, cached briefly per connection) and query
  ``'<id>' in parents`` in chunks, with the gateway's own page token over the chunks.

Anything outside the shared folders is reported exactly like a missing file
(``not_found``), so the assistant cannot tell an unshared file from one that does not exist.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field

from gateway.providers.google.drive.sharing import Sharing, get_sharing

FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"
MAX_DEPTH = 32  # parent hops before giving up (Drive nesting is rarely deeper)
MAX_TREE_FOLDERS = 500  # folders expanded for listings; beyond that results are incomplete
PARENTS_PER_QUERY = 40  # keeps each Drive query well under its length limit
TREE_TTL_SECONDS = 60.0
TOKEN_PREFIX = "s1."

_tree_cache: dict[tuple, tuple[float, tuple[str, ...], bool]] = {}
_tree_lock = threading.Lock()


def clear_cache() -> None:
    with _tree_lock:
        _tree_cache.clear()


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def parents_clause(ids: Iterable[str]) -> str:
    return "(" + " or ".join(f"'{_escape(i)}' in parents" for i in ids) + ")"


@dataclass
class DriveScope:
    """What the assistant may see in one Drive account, for the duration of one call."""

    sharing: Sharing
    cache_key: object = None
    _memo: dict[str, bool] = field(default_factory=dict)

    @property
    def limited(self) -> bool:
        return self.sharing.limited

    @property
    def roots(self) -> frozenset[str]:
        return self.sharing.folder_ids

    @property
    def drive_ids(self) -> frozenset[str]:
        """Shared drives that hold (or are) a shared folder."""
        return frozenset(f.drive_id for f in self.sharing.folders if f.drive_id)

    def is_root(self, file_id: str | None) -> bool:
        return self.limited and bool(file_id) and file_id in self.roots

    # --- single files ------------------------------------------------------------------

    def allows(self, service, item: dict) -> bool:
        """Whether a file (shortcuts: their resolved target) is inside a shared folder."""
        if not self.limited:
            return True
        if item.get("brokenShortcut"):
            return False
        own = item.get("resolvedFileId") or item.get("id")
        if own in self.roots:
            return True
        return self._any_parent_allowed(service, item.get("parents") or [], 0)

    def allows_id(self, service, file_id: str) -> bool:
        """Like :meth:`allows` for a bare id (e.g. a destination folder)."""
        if not self.limited:
            return True
        if file_id in self.roots:
            return True
        parents = self._parents(service, file_id)
        return parents is not None and self._any_parent_allowed(service, parents, 0)

    def _parents(self, service, file_id: str) -> list[str] | None:
        try:
            got = (
                service.files()
                .get(fileId=file_id, fields="id,parents", supportsAllDrives=True)
                .execute()
            )
        except Exception:
            return None  # an unreadable ancestor ends the walk
        return list(got.get("parents") or [])

    def _any_parent_allowed(self, service, parents: list[str], depth: int) -> bool:
        if any(p in self.roots for p in parents):
            return True
        if depth >= MAX_DEPTH:
            return False
        for parent in parents:
            if parent in self._memo:
                if self._memo[parent]:
                    return True
                continue
            self._memo[parent] = False  # also breaks cycles
            grand = self._parents(service, parent)
            ok = grand is not None and self._any_parent_allowed(service, grand, depth + 1)
            self._memo[parent] = ok
            if ok:
                return True
        return False

    # --- listings ----------------------------------------------------------------------

    def folder_tree(self, service) -> tuple[tuple[str, ...], bool]:
        """The shared folders plus every folder below them: ``(ids, truncated)``."""
        key = (self.cache_key, tuple(sorted(self.roots)))
        now = time.monotonic()
        if self.cache_key is not None:
            with _tree_lock:
                hit = _tree_cache.get(key)
            if hit and hit[0] > now:
                return hit[1], hit[2]

        seen: dict[str, None] = dict.fromkeys(sorted(self.roots))
        frontier = list(seen)
        truncated = False
        while frontier and not truncated:
            found: list[str] = []
            for start in range(0, len(frontier), PARENTS_PER_QUERY):
                chunk = frontier[start : start + PARENTS_PER_QUERY]
                query = (
                    f"mimeType = '{FOLDER_MIME_TYPE}' and trashed = false and "
                    + parents_clause(chunk)
                )
                token = None
                while True:
                    params = {
                        "q": query,
                        "pageSize": 1000,
                        "fields": "nextPageToken,files(id)",
                        "spaces": "drive",
                        "corpora": "allDrives",
                        "includeItemsFromAllDrives": True,
                        "supportsAllDrives": True,
                    }
                    if token:
                        params["pageToken"] = token
                    response = service.files().list(**params).execute()
                    for item in response.get("files", []):
                        fid = item.get("id")
                        if fid and fid not in seen:
                            if len(seen) >= MAX_TREE_FOLDERS:
                                truncated = True
                                break
                            seen[fid] = None
                            found.append(fid)
                    token = response.get("nextPageToken")
                    if truncated or not token:
                        break
                if truncated:
                    break
            frontier = found

        ids = tuple(seen)
        if self.cache_key is not None:
            with _tree_lock:
                _tree_cache[key] = (now + TREE_TTL_SECONDS, ids, truncated)
        return ids, truncated


def scope_for(conn) -> DriveScope:
    """The scope of one resolved Drive connection."""
    return DriveScope(
        get_sharing(getattr(conn, "connection_metadata", None)),
        cache_key=getattr(conn, "id", None),
    )


UNLIMITED = DriveScope(Sharing("all"))


def encode_token(chunk: int, google_token: str | None) -> str:
    raw = json.dumps({"c": chunk, "t": google_token}, separators=(",", ":")).encode()
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_token(token: str | None) -> tuple[int, str | None]:
    """Decode a gateway page token; raises ``ValueError`` when it is not one."""
    if not token:
        return 0, None
    if not token.startswith(TOKEN_PREFIX):
        raise ValueError("invalid page_token")
    body = token[len(TOKEN_PREFIX) :]
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        chunk = int(data["c"])
        google = data.get("t")
    except Exception as exc:
        raise ValueError("invalid page_token") from exc
    if chunk < 0 or (google is not None and not isinstance(google, str)):
        raise ValueError("invalid page_token")
    return chunk, google
