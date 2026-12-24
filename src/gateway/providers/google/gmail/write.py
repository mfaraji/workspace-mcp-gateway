"""Gmail draft tools, and the one tool that sends mail.

Update, delete and send are limited to drafts recorded in ``gmail_agent_drafts`` (created
via this gateway). ``send_draft`` sends a version named by its fingerprint, so what goes out
is what somebody was shown; the gateway never calls ``messages.send``.
"""

from __future__ import annotations

import hmac
from dataclasses import replace
from typing import Any

from googleapiclient.errors import HttpError
from pydantic import Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from gateway.db.models import GmailAgentDraft
from gateway.providers.base import CallContext, RiskLevel, ToolSpec
from gateway.providers.google.common import GoogleAccountInput
from gateway.providers.google.connections import list_connections
from gateway.providers.google.gmail.common import (
    GMAIL_UI,
    MAX_BODY_CHARS,
    MAX_RECIPIENTS,
    PROVIDER,
    UI_NOTE,
    build_mime,
    fetch_draft,
    gmail_service_and_connection,
    parse_draft,
    parse_message,
    require_in_scope,
    resolve_scope,
    valid_address,
)
from gateway.providers.registry import ToolError

# Answers to a send that mean it did not happen. Any other failure leaves that open, 404 too: the
# draft was there a moment ago, so it may be gone because it was sent.
_REFUSED = (400, 401, 403, 429)


def _check_addresses(values: list[str]) -> list[str]:
    if len(values) > MAX_RECIPIENTS:
        raise ValueError(f"at most {MAX_RECIPIENTS} recipients per field")
    return [valid_address(v) for v in values]


class CreateDraftInput(GoogleAccountInput):
    to: list[str] = Field(default_factory=list, description="Recipients (optional for replies).")
    cc: list[str] = Field(default_factory=list)
    bcc: list[str] = Field(default_factory=list)
    subject: str = Field("", max_length=998)
    body_text: str | None = Field(None, max_length=MAX_BODY_CHARS)
    body_html: str | None = Field(None, max_length=MAX_BODY_CHARS, description="HTML body.")
    reply_to_message_id: str | None = Field(
        None, description="Labelled message id to reply to (threads the draft)."
    )

    _v = field_validator("to", "cc", "bcc")(lambda cls, v: _check_addresses(v))


class UpdateDraftInput(GoogleAccountInput):
    draft_id: str = Field(..., min_length=1, max_length=255)
    to: list[str] | None = None
    cc: list[str] | None = None
    bcc: list[str] | None = None
    subject: str | None = Field(None, max_length=998)
    body_text: str | None = Field(None, max_length=MAX_BODY_CHARS)
    body_html: str | None = Field(None, max_length=MAX_BODY_CHARS)

    @field_validator("to", "cc", "bcc")
    @classmethod
    def _addr(cls, v):
        return None if v is None else _check_addresses(v)


class DeleteDraftInput(GoogleAccountInput):
    draft_id: str = Field(..., min_length=1, max_length=255)


class SendDraftInput(GoogleAccountInput):
    draft_id: str = Field(..., min_length=1, max_length=255)
    fingerprint: str = Field(
        ...,
        pattern=r"^[0-9a-f]{64}$",
        description="From get_draft, create_draft or update_draft: the version the user was shown.",
    )


def _owned_service(session: Session, ctx: CallContext, draft_id: str):
    """Return ``(draft row, Gmail service, account)`` for a draft recorded for this user.

    The draft's own account is used. If the caller named a different ``account`` the draft
    is treated as missing, exactly like an unknown id.
    """
    row = session.scalars(
        select(GmailAgentDraft).where(
            GmailAgentDraft.user_id == ctx.user_id, GmailAgentDraft.draft_id == draft_id
        )
    ).first()
    if row is None:
        raise ToolError("not_found", "draft not found")
    owner = next(
        (
            c
            for c in list_connections(session, ctx.user_id, PROVIDER, "gmail")
            if c.status == "active" and c.provider_account_id == row.google_account_id
        ),
        None,
    )
    if owner is None:
        raise ToolError(
            "account_not_connected", "the Gmail account holding this draft is not connected"
        )
    if ctx.account and ctx.account.strip().lower() != (owner.provider_email or "").lower():
        raise ToolError("not_found", "draft not found")
    service, _ = gmail_service_and_connection(
        session, replace(ctx, account=owner.provider_email or owner.provider_account_id)
    )
    return row, service, owner.provider_email


def _fingerprint(service, draft_id: str) -> str | None:
    """Of a draft just saved. It is saved whether or not it can be read back."""
    try:
        return parse_draft(fetch_draft(service, draft_id))["fingerprint"]
    except Exception:
        return None


def _hdr(parsed: dict, name: str) -> str | None:
    return parsed["headers"].get(name)


def _split(value: str | None) -> list[str]:
    if not value:
        return []
    out = []
    for part in value.split(","):
        part = part.strip()
        if "<" in part and part.endswith(">"):
            part = part[part.rindex("<") + 1 : -1]
        if part:
            out.append(part)
    return out


def create_draft(args: CreateDraftInput, ctx: CallContext, session: Session) -> dict[str, Any]:
    if not (args.body_text or args.body_html):
        raise ToolError("invalid_input", "provide body_text and/or body_html")
    service, conn = gmail_service_and_connection(session, ctx)
    to, subject = list(args.to), args.subject
    thread_id = in_reply_to = references = None
    if args.reply_to_message_id:
        scope = resolve_scope(service, conn)
        original = (
            service.users()
            .messages()
            .get(userId="me", id=args.reply_to_message_id, format="full")
            .execute()
        )
        require_in_scope(original, scope)
        parsed = parse_message(original)
        thread_id = original.get("threadId")
        in_reply_to = _hdr(parsed, "Message-ID")
        references = _hdr(parsed, "References")
        if not to:
            to = _split(_hdr(parsed, "From"))
        if not subject:
            orig = _hdr(parsed, "Subject") or ""
            subject = orig if orig.lower().startswith("re:") else f"Re: {orig}"
    raw = build_mime(
        to=to,
        cc=args.cc,
        bcc=args.bcc,
        subject=subject,
        body_text=args.body_text,
        body_html=args.body_html,
        in_reply_to=in_reply_to,
        references=references,
    )
    message: dict[str, Any] = {"raw": raw}
    if thread_id:
        message["threadId"] = thread_id
    draft = service.users().drafts().create(userId="me", body={"message": message}).execute()
    msg = draft.get("message", {})
    session.add(
        GmailAgentDraft(
            user_id=ctx.user_id,
            google_account_id=conn.provider_account_id,
            draft_id=draft["id"],
            thread_id=msg.get("threadId") or thread_id,
        )
    )
    return {
        "status": "draft_created",
        "draft_id": draft["id"],
        "message_id": msg.get("id"),
        "thread_id": msg.get("threadId") or thread_id,
        "fingerprint": _fingerprint(service, draft["id"]),
    }


def update_draft(args: UpdateDraftInput, ctx: CallContext, session: Session) -> dict[str, Any]:
    row, service, _ = _owned_service(session, ctx, args.draft_id)
    cur_msg = fetch_draft(service, row.draft_id)
    parsed = parse_draft(cur_msg)
    body_text = args.body_text if args.body_text is not None else parsed["body_text"]
    body_html = args.body_html if args.body_html is not None else parsed["body_html"]
    if args.body_html is not None and args.body_text is None:
        body_text = None  # regenerate the plain-text fallback from the new HTML
    if not (body_text or body_html):
        raise ToolError("invalid_input", "draft needs body_text and/or body_html")
    raw = build_mime(
        to=args.to if args.to is not None else _split(_hdr(parsed, "To")),
        cc=args.cc if args.cc is not None else _split(_hdr(parsed, "Cc")),
        bcc=args.bcc if args.bcc is not None else _split(_hdr(parsed, "Bcc")),
        subject=args.subject if args.subject is not None else _hdr(parsed, "Subject") or "",
        body_text=body_text,
        body_html=body_html,
        in_reply_to=_in_reply_to(cur_msg),
        references=_hdr(parsed, "References"),
    )
    message: dict[str, Any] = {"raw": raw}
    if cur_msg.get("threadId"):
        message["threadId"] = cur_msg["threadId"]
    updated = (
        service.users()
        .drafts()
        .update(userId="me", id=row.draft_id, body={"id": row.draft_id, "message": message})
        .execute()
    )
    draft_id = updated.get("id", row.draft_id)
    return {
        "status": "draft_updated",
        "draft_id": draft_id,
        "fingerprint": _fingerprint(service, draft_id),
    }


def _in_reply_to(msg: dict) -> str | None:
    for h in (msg.get("payload") or {}).get("headers", []):
        if str(h.get("name", "")).lower() == "in-reply-to":
            return h.get("value")
    return None


def delete_draft(args: DeleteDraftInput, ctx: CallContext, session: Session) -> dict[str, Any]:
    row, service, _ = _owned_service(session, ctx, args.draft_id)
    service.users().drafts().delete(userId="me", id=row.draft_id).execute()
    session.delete(row)
    return {"status": "draft_deleted", "draft_id": args.draft_id}


_GONE = "This draft is no longer in Gmail: it was sent or deleted there."


def send_draft(args: SendDraftInput, ctx: CallContext, session: Session) -> dict[str, Any]:
    """Send one draft made here, if it is still the version with this fingerprint.

    ``status``: ``sent``; ``changed`` or ``not_sent`` (nothing was sent); ``gone`` (sent or
    deleted before); ``unknown`` (no clear answer: it may have been sent). It is tried once.
    Sending by the draft's id also means that a request repeated on the wire finds no draft
    the second time.
    """
    row, service, _ = _owned_service(session, ctx, args.draft_id)
    draft_id = row.draft_id
    try:
        now = parse_draft(fetch_draft(service, draft_id))
    except HttpError as exc:
        if exc.status_code == 404:
            return {"status": "gone", "message": _GONE}
        raise
    if not hmac.compare_digest(now["fingerprint"], args.fingerprint):
        return {
            "status": "changed",
            "message": "Nothing was sent: the draft is not the version that was shown. "
            "Read it again and show it before sending.",
        }
    # Nothing may fail in the database once the mail is out and turn "sent" into an error.
    session.commit()
    try:
        sent = service.users().drafts().send(userId="me", body={"id": draft_id}).execute()
    except Exception as exc:
        if isinstance(exc, HttpError) and exc.status_code in _REFUSED:
            return {"status": "not_sent", "message": "Gmail refused it; nothing was sent."}
        return {
            "status": "unknown",
            "message": "No clear answer from Gmail: it may have been sent. Do not try again; "
            "the user should look in their Sent mail.",
        }
    return {"status": "sent", "message_id": sent.get("id"), "thread_id": sent.get("threadId")}


def _send_preview(args: SendDraftInput) -> str:
    return (
        f"Send the Gmail draft {args.draft_id} now. It goes to its recipients and cannot be "
        "taken back. Show the user its recipients, subject and whole text first."
    )


def register(registry) -> None:
    """Register the Gmail draft tools (no confirmation round-trip) and sending (MEDIUM: asks)."""
    registry.add(
        ToolSpec(
            name="google_gmail_create_draft",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Create a Gmail DRAFT (this does not send it). Supports HTML via body_html (a "
                "plain-text fallback is generated if body_text is omitted). Set "
                "reply_to_message_id (must be a labelled message) to draft a threaded reply. "
                + UI_NOTE
            ),
            input_model=CreateDraftInput,
            handler=create_draft,
            ui_resource=GMAIL_UI,
            ui_app_callable=True,
        )
    )
    registry.add(
        ToolSpec(
            name="google_gmail_update_draft",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description=(
                "Update a draft created through this gateway. This does not send it. " + UI_NOTE
            ),
            input_model=UpdateDraftInput,
            handler=update_draft,
            ui_resource=GMAIL_UI,
            ui_app_callable=True,
        )
    )
    registry.add(
        ToolSpec(
            name="google_gmail_delete_draft",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            requires_confirmation=False,
            description="Delete a draft created through this gateway.",
            input_model=DeleteDraftInput,
            handler=delete_draft,
            ui_app_callable=True,
        )
    )
    registry.add(
        ToolSpec(
            name="google_gmail_send_draft",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            preview_builder=_send_preview,
            description=(
                "Send a draft created through this gateway, only when the user asked to send it "
                "and was shown its recipients, subject and whole text. `fingerprint` is the "
                "version they were shown; if the draft changed since, nothing is sent. status "
                "'unknown' means it may have been sent: never call again, ask the user to look in "
                "their Sent mail."
            ),
            input_model=SendDraftInput,
            handler=send_draft,
        )
    )
