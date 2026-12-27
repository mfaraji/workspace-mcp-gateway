"""Browser routes for choosing which Google Drive folders an account shares.

Used only by the ``/connections`` page (browser session; writes need the CSRF token),
never by a model-visible tool. ``GET .../drive-sharing`` returns the current choice,
``PUT`` saves it (switching to the whole Drive needs ``confirm: true``), and
``GET .../drive-folders`` browses folders so the user can pick them.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from gateway.access.routes import request_user
from gateway.config import get_settings
from gateway.db.engine import session_scope
from gateway.identity.models import AuthenticatedUser, IdentityError
from gateway.identity.resolver import get_or_create_user
from gateway.logging import get_logger
from gateway.providers.google.drive import sharing as drive_sharing
from gateway.providers.google.drive.common import (
    FOLDER_MIME_TYPE,
    DriveProviderError,
    build_scoped_drive_service,
    escape_drive_query,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/oauth/google", tags=["oauth"])

MAX_LISTED_FOLDERS = 200
_NO_STORE = {"Cache-Control": "no-store"}
# Browse-only starting points (not choosable themselves: they mean "everything").
MY_DRIVE = "my-drive"
SHARED_WITH_ME = "shared-with-me"


def _error(code: str, status: int, detail: str | None = None) -> JSONResponse:
    body = {"error": code}
    if detail:
        body["detail"] = detail
    return JSONResponse(body, status_code=status, headers=_NO_STORE)


def _drive_connection(session, user_id, connection_id: uuid.UUID):
    from gateway.db.models import ProviderConnection

    conn = session.get(ProviderConnection, connection_id)
    if (
        conn is None
        or conn.user_id != user_id
        or conn.status != "active"
        or conn.provider != "google"
        or conn.product != "drive"
    ):
        return None
    return conn


def _with_connection(request: Request, connection_id: str, work):
    """Resolve the signed-in owner's active Drive connection and run ``work``."""
    try:
        auth = request_user(request)
    except IdentityError as exc:
        return _error("unauthorized", 401, str(exc))
    try:
        conn_id = uuid.UUID(connection_id)
    except ValueError as exc:
        raise HTTPException(404, "Connection not found") from exc
    with session_scope() as session:
        user = get_or_create_user(
            session, AuthenticatedUser(external_user_id=auth.external_user_id)
        )
        conn = _drive_connection(session, user.id, conn_id)
        if conn is None:
            raise HTTPException(404, "Connection not found")
        try:
            service = build_scoped_drive_service(session, conn, get_settings())
            return work(session, conn, service)
        except DriveProviderError as exc:
            return _error(exc.code, exc.status_code if exc.status_code < 500 else 502)
        except Exception:
            logger.warning("Drive folder sharing request failed", exc_info=True)
            return _error("drive_unavailable", 502)


def _folder(service, folder_id: str) -> drive_sharing.SharedFolder | None:
    """Look up one folder (or shared drive root) the account can open, else ``None``."""
    try:
        item = (
            service.files()
            .get(
                fileId=folder_id,
                fields="id,name,mimeType,driveId,trashed",
                supportsAllDrives=True,
            )
            .execute()
        )
    except Exception:
        return None
    if item.get("mimeType") != FOLDER_MIME_TYPE or item.get("trashed"):
        return None
    fid = str(item.get("id") or folder_id)
    drive_id = item.get("driveId")
    name = item.get("name") or fid
    if drive_id and drive_id == fid:  # a shared drive root: files.get names it "Drive"
        try:
            name = service.drives().get(driveId=fid, fields="name").execute().get("name") or name
        except Exception:
            pass
    return drive_sharing.SharedFolder(id=fid, name=str(name), drive_id=drive_id or None)


def _response(conn) -> JSONResponse:
    current = drive_sharing.get_sharing(conn.connection_metadata)
    return JSONResponse(
        {
            "sharing": current.as_dict(),
            "email": conn.provider_email,
            "max_folders": drive_sharing.MAX_FOLDERS,
        },
        headers=_NO_STORE,
    )


@router.get("/connections/{connection_id}/drive-sharing")
async def drive_sharing_get(request: Request, connection_id: str):
    """Current folder sharing choice for one Drive account."""
    return _with_connection(request, connection_id, lambda _s, conn, _svc: _response(conn))


@router.put("/connections/{connection_id}/drive-sharing")
async def drive_sharing_put(request: Request, connection_id: str):
    """Share chosen folders (with their subfolders) or, confirmed, the whole Drive."""
    try:
        body = await request.json()
    except ValueError:
        return _error("invalid_request", 400)
    update = body if isinstance(body, dict) else {}

    def work(_session, conn, service):
        mode = str(update.get("mode"))
        if mode == drive_sharing.MODE_ALL and update.get("confirm") is not True:
            return _error("confirmation_required", 400)
        folder_ids = update.get("folders")
        try:
            mode, ids = drive_sharing.normalize_ids(
                mode, folder_ids if isinstance(folder_ids, list) else []
            )
        except ValueError as exc:
            return _error("invalid_request", 400, str(exc))
        folders = []
        for fid in ids:
            folder = _folder(service, fid)
            if folder is None:
                return _error("unknown_folder", 400, f"not a folder in this Drive: {fid}")
            if folder.id not in {f.id for f in folders}:
                folders.append(folder)
        chosen = drive_sharing.Sharing(mode, tuple(folders))
        conn.connection_metadata = {
            **(conn.connection_metadata or {}),
            drive_sharing.SHARING_KEY: chosen.as_dict(),
        }
        return _response(conn)

    return _with_connection(request, connection_id, work)


@router.get("/connections/{connection_id}/drive-folders")
async def drive_folders(request: Request, connection_id: str, parent: str = "", q: str = ""):
    """Folders to pick from: the starting points, or the subfolders of ``parent``.

    With ``q``, folders whose name contains it instead: everywhere, or only in the starting
    point or shared drive given as ``parent``.
    """
    if len(parent) > 200 or len(q) > 100:
        return _error("invalid_request", 400)

    def work(_session, _conn, service):
        if q.strip():
            return _search_folders(service, parent, q.strip())
        if not parent:
            drives = (
                service.drives()
                .list(pageSize=100, fields="drives(id,name)")
                .execute()
                .get("drives", [])
            )
            entries = [
                {"id": MY_DRIVE, "name": "My Drive", "choosable": False},
                {"id": SHARED_WITH_ME, "name": "Shared with me", "choosable": False},
                *(
                    {"id": d["id"], "name": d.get("name") or d["id"], "choosable": True}
                    for d in drives
                    if d.get("id")
                ),
            ]
            return JSONResponse({"folders": entries, "truncated": False}, headers=_NO_STORE)
        if parent == MY_DRIVE:
            where = "'root' in parents"
        elif parent == SHARED_WITH_ME:
            where = "sharedWithMe = true"
        else:
            where = f"'{escape_drive_query(parent)}' in parents"
        response = (
            service.files()
            .list(
                q=f"mimeType = '{FOLDER_MIME_TYPE}' and trashed = false and {where}",
                pageSize=MAX_LISTED_FOLDERS,
                orderBy="name",
                fields="nextPageToken,files(id,name)",
                spaces="drive",
                corpora="allDrives",
                includeItemsFromAllDrives=True,
                supportsAllDrives=True,
            )
            .execute()
        )
        entries = [
            {"id": f["id"], "name": f.get("name") or f["id"], "choosable": True}
            for f in response.get("files", [])
            if f.get("id")
        ]
        return JSONResponse(
            {"folders": entries, "truncated": bool(response.get("nextPageToken"))},
            headers=_NO_STORE,
        )

    return _with_connection(request, connection_id, work)


def _search_folders(service, location: str, words: str) -> JSONResponse:
    """Name search. A location narrows it: My Drive means folders the user owns."""
    where = [
        f"mimeType = '{FOLDER_MIME_TYPE}'",
        "trashed = false",
        f"name contains '{escape_drive_query(words)}'",
    ]
    scope = {"corpora": "allDrives"}
    if location == MY_DRIVE:
        where.append("'me' in owners")
        scope = {"corpora": "user"}
    elif location == SHARED_WITH_ME:
        where.append("sharedWithMe = true")
        scope = {"corpora": "user"}
    elif location:
        scope = {"corpora": "drive", "driveId": location}
    response = (
        service.files()
        .list(
            q=" and ".join(where),
            pageSize=MAX_LISTED_FOLDERS,
            fields="nextPageToken,files(id,name)",
            spaces="drive",
            includeItemsFromAllDrives=True,
            supportsAllDrives=True,
            **scope,
        )
        .execute()
    )
    entries = [
        {"id": f["id"], "name": f.get("name") or f["id"], "choosable": True}
        for f in response.get("files", [])
        if f.get("id")
    ]
    return JSONResponse(
        {"folders": entries, "truncated": bool(response.get("nextPageToken"))},
        headers=_NO_STORE,
    )
