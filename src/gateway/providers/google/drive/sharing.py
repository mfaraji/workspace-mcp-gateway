"""Which Google Drive folders an account shares with the assistant.

Per connected Drive account the user chooses, on the browser ``/connections`` page only
(never through a model-visible tool), either the whole Drive or a list of folders. A
chosen folder shares everything inside it, subfolders included. The choice lives in the
connection's ``connection_metadata["drive_sharing"]``; when absent the account shares the
whole Drive, which is how Drive connections behaved before folder sharing existed.

Folders are stored by id (with the name and shared-drive id seen when they were chosen,
for display and for filtering shared drives), so renaming a folder in Drive does not
change what is shared.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SHARING_KEY = "drive_sharing"
MODE_ALL = "all"
MODE_FOLDERS = "folders"
MAX_FOLDERS = 25


@dataclass(frozen=True)
class SharedFolder:
    id: str
    name: str
    drive_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "drive_id": self.drive_id}


@dataclass(frozen=True)
class Sharing:
    mode: str
    folders: tuple[SharedFolder, ...] = ()  # meaningful only in folders mode

    @property
    def limited(self) -> bool:
        return self.mode == MODE_FOLDERS

    @property
    def folder_ids(self) -> frozenset[str]:
        return frozenset(f.id for f in self.folders)

    def as_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "folders": [f.as_dict() for f in self.folders]}


def get_sharing(metadata: dict | None) -> Sharing:
    """The account's sharing setting, defaulting to the whole Drive.

    A stored folders setting with no usable folder shares nothing (never everything).
    """
    raw = (metadata or {}).get(SHARING_KEY) or {}
    if raw.get("mode") != MODE_FOLDERS:
        return Sharing(MODE_ALL)
    folders = []
    for item in raw.get("folders") or []:
        if not isinstance(item, dict):
            continue
        fid = item.get("id")
        if isinstance(fid, str) and fid.strip():
            drive_id = item.get("drive_id")
            folders.append(
                SharedFolder(
                    id=fid.strip(),
                    name=str(item.get("name") or fid),
                    drive_id=drive_id if isinstance(drive_id, str) and drive_id else None,
                )
            )
    return Sharing(MODE_FOLDERS, tuple(folders))


def normalize_ids(mode: str, folder_ids: list[Any] | None) -> tuple[str, list[str]]:
    """Validate a requested setting's shape. Raises ``ValueError`` on bad input.

    Returns ``(mode, ids)``; the ids still have to be checked against Drive.
    """
    if mode == MODE_ALL:
        return MODE_ALL, []
    if mode != MODE_FOLDERS:
        raise ValueError("mode must be 'folders' or 'all'")
    cleaned = list(
        dict.fromkeys(
            str(i).strip() for i in (folder_ids or []) if isinstance(i, str) and i.strip()
        )
    )
    if not cleaned:
        raise ValueError("choose at least one folder")
    if len(cleaned) > MAX_FOLDERS:
        raise ValueError(f"choose at most {MAX_FOLDERS} folders")
    if any(len(i) > 200 for i in cleaned):
        raise ValueError("invalid folder id")
    return MODE_FOLDERS, cleaned
