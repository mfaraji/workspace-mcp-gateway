"""Out-of-band receipt upload: ``apex_create_receipt_upload`` -> ``PUT /uploads/<id>`` ->
``apex_complete_receipt_upload``.

Agents cannot type a large file's base64 into a tool argument, but they can usually run
``curl``. The first tool returns a signed, single-use URL on the gateway's own origin; the
file is streamed to ``PUT /uploads/<id>`` (``gateway.api.uploads``), checked against the
declared size, MIME type and SHA-256, and held encrypted in Postgres (no extra storage
service). The second tool attaches it to the expense exactly like
``apex_upload_expense_receipt`` (Apex scans it and refuses duplicates). The URL's signature
is the only credential on the PUT, so it is never logged or audited.
"""

from __future__ import annotations

import base64
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from gateway.config import Settings, get_settings
from gateway.crypto.tokens import get_cipher
from gateway.db.models import ReceiptUpload
from gateway.providers.apex import expenses
from gateway.providers.apex.client import PROVIDER
from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.registry import ToolError
from gateway.storage.staged_files import MAX_FILE_BYTES

UPLOAD_TTL = timedelta(minutes=15)
_SALT = "apex-receipt-upload"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _now() -> datetime:
    return datetime.now(UTC)


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt=_SALT)


def sign(settings: Settings, row: ReceiptUpload) -> str:
    """Signature bound to the upload id, expense, workspace, size and hash."""
    return _serializer(settings).dumps(
        {
            "u": str(row.id),
            "e": row.expense_id,
            "w": row.workspace_id,
            "s": row.size,
            "h": row.sha256,
        }
    )


def verify(settings: Settings, upload_id: str, sig: str) -> dict[str, Any] | None:
    """The signed claims, or ``None`` when forged, expired or for another upload."""
    try:
        claims = _serializer(settings).loads(sig, max_age=int(UPLOAD_TTL.total_seconds()))
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(claims, dict) or claims.get("u") != upload_id:
        return None
    return claims


def purge_expired(session: Session) -> None:
    session.execute(delete(ReceiptUpload).where(ReceiptUpload.expires_at < _now()))


def _curl(url: str, mime: str, path_hint: str = "<file>") -> str:
    return f"curl -sS -X PUT -H 'Content-Type: {mime}' --data-binary @{path_hint} '{url}'"


class CreateReceiptUploadInput(BaseModel):
    workspace_id: str = Field(
        ...,
        min_length=1,
        description="Apex workspace of the expense (from apex_list_workspaces; receipt review).",
    )
    expense_id: str = Field(
        ..., min_length=1, max_length=128, description="From apex_create_expense."
    )
    fileName: str = Field(..., min_length=1, max_length=255, description="The receipt's file name.")
    contentMimeType: expenses.InlineMime = Field(
        ..., description="The file's MIME type; the PUT must send the same Content-Type."
    )
    size_bytes: int = Field(..., ge=1, le=MAX_FILE_BYTES, description="Exact size in bytes.")
    sha256: str = Field(
        ...,
        pattern=_SHA256.pattern,
        description="Lowercase hex SHA-256 of the file (e.g. `sha256sum file`).",
    )


class CompleteReceiptUploadInput(BaseModel):
    upload_id: str = Field(
        ..., min_length=1, max_length=64, description="upload_id from the create tool."
    )


def create_upload(args: CreateReceiptUploadInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    # Checks the workspace is the caller's and supports receipt review.
    expenses._workspace_credentials(settings, ctx, args.workspace_id)
    purge_expired(session)
    row = ReceiptUpload(
        id=uuid.uuid4(),
        user_id=ctx.user_id,
        workspace_id=args.workspace_id,
        expense_id=args.expense_id,
        filename=args.fileName,
        mime_type=args.contentMimeType,
        size=args.size_bytes,
        sha256=args.sha256,
        status="pending",
        expires_at=_now() + UPLOAD_TTL,
    )
    session.add(row)
    session.flush()
    url = f"{settings.base_url.rstrip('/')}/uploads/{row.id}?sig={sign(settings, row)}"
    return {
        "upload_id": str(row.id),
        "upload_url": url,
        "method": "PUT",
        "headers": {"Content-Type": args.contentMimeType},
        "expires_at": row.expires_at.isoformat(),
        "example": _curl(url, args.contentMimeType),
        "next": "PUT the file, then call apex_complete_receipt_upload with the upload_id.",
    }


def complete_upload(args: CompleteReceiptUploadInput, ctx: CallContext, session: Session) -> Any:
    settings = get_settings()
    try:
        upload_id = uuid.UUID(args.upload_id)
    except ValueError:
        raise ToolError("not_found", "upload not found or expired") from None
    row = session.scalars(
        select(ReceiptUpload).where(ReceiptUpload.id == upload_id).with_for_update()
    ).first()
    if (
        row is None
        or row.user_id != ctx.user_id
        or row.expires_at < _now()
        or row.expense_id == "tax-import"  # belongs to apex_tax_complete_import_upload
    ):
        raise ToolError("not_found", "upload not found or expired")
    if row.status != "uploaded" or row.content is None:
        raise ToolError(
            "invalid_input",
            "No file has been uploaded for this upload_id yet; PUT it to upload_url first.",
        )
    data = base64.b64decode(get_cipher().decrypt(row.content))
    creds = expenses._workspace_credentials(settings, ctx, row.workspace_id)
    result = expenses._upload_to_expense(
        settings, creds, row.expense_id, row.workspace_id, row.filename, row.mime_type, data
    )
    session.delete(row)
    session.flush()
    return result


def register(registry) -> None:
    registry.add(
        ToolSpec(
            name="apex_create_receipt_upload",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                "Step 1 of attaching a large receipt (PDF/image up to 10 MB; use it for files "
                "over ~100 KB) to an existing expense without sending base64. Give the "
                "expense_id (from apex_create_expense), file name, MIME type, exact size in "
                "bytes and sha256. Returns upload_url: PUT the raw file bytes to it from a "
                "shell within 15 minutes (single use; the Content-Type must match), e.g. "
                "`curl -sS -X PUT -H 'Content-Type: application/pdf' --data-binary "
                "@receipt.pdf '<upload_url>'`. Then call apex_complete_receipt_upload with "
                "the upload_id. A wrong size, type or hash is refused and the URL is spent."
            ),
            input_model=CreateReceiptUploadInput,
            handler=create_upload,
            required_capability="receiptReview",
            requires_confirmation=False,
        )
    )
    registry.add(
        ToolSpec(
            name="apex_complete_receipt_upload",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                "Step 2: after PUTting the file to the upload_url from "
                "apex_create_receipt_upload, attach it to the expense. Same result and rules "
                "as apex_upload_expense_receipt: Apex scans the receipt with AI to fill blank "
                "details, and a file or details that duplicate another expense are refused "
                "with error duplicate."
            ),
            input_model=CompleteReceiptUploadInput,
            handler=complete_upload,
            required_capability="receiptReview",
            requires_confirmation=False,
        )
    )
