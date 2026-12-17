"""``PUT /uploads/<id>?sig=...``: the same-origin, single-use receipt upload endpoint.

The signed URL from ``apex_create_receipt_upload`` is the only credential. The body is
streamed (never buffered past the declared size), checked against the declared MIME type,
size and SHA-256, and stored encrypted for ``apex_complete_receipt_upload``. A wrong size
or hash spends the upload. Nothing here logs the URL, signature or file content.
"""

from __future__ import annotations

import base64
import hashlib
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select

from gateway.config import get_settings
from gateway.crypto.tokens import get_cipher
from gateway.db.engine import session_scope
from gateway.db.models import ReceiptUpload
from gateway.providers.apex.receipt_uploads import _now, verify

router = APIRouter()


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": code, "message": message}, status_code=status)


@router.put("/uploads/{upload_id}")
async def put_upload(upload_id: str, request: Request, sig: str = "") -> JSONResponse:
    claims = verify(get_settings(), upload_id, sig)
    if claims is None:
        return _err(403, "invalid_signature", "The upload URL is invalid or expired.")
    uid = uuid.UUID(upload_id)

    with session_scope() as session:
        row = session.scalars(
            select(ReceiptUpload).where(ReceiptUpload.id == uid).with_for_update()
        ).first()
        if row is None or row.expires_at < _now():
            return _err(404, "not_found", "Upload not found or expired.")
        if (row.expense_id, row.workspace_id, row.size, row.sha256) != (
            claims["e"],
            claims["w"],
            claims["s"],
            claims["h"],
        ):
            return _err(403, "invalid_signature", "The upload URL is invalid or expired.")
        if row.status != "pending":
            return _err(409, "already_used", "This upload URL was already used.")
        mime = row.mime_type
        size = row.size
        sha = row.sha256
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != mime:
            return _err(415, "wrong_content_type", f"Content-Type must be {mime}.")
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) != size:
            return _err(400, "size_mismatch", f"Body must be exactly {size} bytes.")
        row.status = "receiving"  # claimed: a second PUT is refused from here on

    digest = hashlib.sha256()
    chunks: list[bytes] = []
    received = 0
    problem: tuple[int, str, str] | None = None
    async for chunk in request.stream():
        received += len(chunk)
        if received > size:
            problem = (413, "size_mismatch", f"Body must be exactly {size} bytes.")
            break
        digest.update(chunk)
        chunks.append(chunk)
    if problem is None and received != size:
        problem = (400, "size_mismatch", f"Body must be exactly {size} bytes.")
    if problem is None and digest.hexdigest() != sha:
        problem = (400, "hash_mismatch", "The file's SHA-256 does not match the declared one.")

    with session_scope() as session:
        if problem is not None:
            session.execute(delete(ReceiptUpload).where(ReceiptUpload.id == uid))
            return _err(*problem)
        row = session.get(ReceiptUpload, uid)
        if row is None:
            return _err(404, "not_found", "Upload not found or expired.")
        row.content = get_cipher().encrypt(base64.b64encode(b"".join(chunks)).decode())
        row.status = "uploaded"
    return JSONResponse({"ok": True, "upload_id": upload_id, "size": size, "sha256": sha})
