"""Telegram mutating tools: send messages to channels."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from gateway.config import Settings, get_settings
from gateway.crypto.tokens import get_cipher
from gateway.db.models import TelegramDelivery, TelegramDestination, TelegramPost
from gateway.providers.base import CallContext, RiskLevel, RiskTier, ToolSpec
from gateway.providers.registry import ToolError
from gateway.providers.telegram.client import (
    PROVIDER,
    TELEGRAM_API_KEY,
    TelegramProviderError,
    telegram_request,
)
from gateway.providers.telegram.permissions import require
from gateway.providers.telegram.service import execution_key, release_key

# The same text to the same channel within this time is a repeat, not a new publication.
REPEAT_WINDOW = timedelta(minutes=10)

ParseMode = Literal["Markdown", "MarkdownV2", "HTML"]


class SendMessageInput(BaseModel):
    destination: str = Field(
        ...,
        min_length=2,
        max_length=64,
        description="Verified destination alias from telegram_list_destinations.",
    )
    text: str = Field(..., min_length=1, max_length=4096, description="Message text to send.")
    parse_mode: ParseMode | None = Field(
        None, description="Optional text formatting: Markdown, MarkdownV2, or HTML."
    )
    disable_notification: bool = Field(
        False, description="Send silently without notifying subscribers."
    )


def send_message(args: SendMessageInput, ctx: CallContext, session: Session) -> Any:
    destination, _ = require(session, ctx, args.destination, "send")
    settings = get_settings()
    # Before the delivery is recorded, so a missing token cannot leave it pending.
    bot_token = TELEGRAM_API_KEY.get_credentials(session, ctx, settings)

    delivery_key, content_hash = execution_key(ctx, destination.id, args.text)
    existing = session.scalar(
        select(TelegramDelivery).where(TelegramDelivery.execution_key == delivery_key)
    )
    if existing is not None and (
        existing.status == "failed" or existing.created_at < datetime.now(UTC) - REPEAT_WINDOW
    ):
        release_key(existing)
        session.flush()
    elif existing is not None:
        if existing.status == "sent":
            return {
                "status": "sent",
                "duplicate": True,
                "destination": destination.alias,
                "message_id": existing.telegram_message_id,
            }
        raise ToolError(
            "delivery_in_progress" if existing.status == "pending" else "delivery_unknown",
            "This Telegram publication was already attempted and will not be retried "
            f"automatically. Check the channel; the same text can be sent again "
            f"{REPEAT_WINDOW.seconds // 60} minutes after that attempt.",
        )

    delivery = TelegramDelivery(
        user_id=ctx.user_id,
        destination_id=destination.id,
        execution_key=delivery_key,
        content_hash=content_hash,
        status="pending",
    )
    session.add(delivery)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ToolError(
            "delivery_in_progress", "This Telegram publication is already running."
        ) from exc

    body: dict[str, Any] = {
        "chat_id": destination.chat_id,
        "text": args.text,
        "disable_notification": args.disable_notification,
    }
    if args.parse_mode is not None:
        body["parse_mode"] = args.parse_mode

    try:
        result = telegram_request(settings, bot_token, "sendMessage", json=body)
    except TelegramProviderError as exc:
        delivery.status = "indeterminate" if exc.delivery_unknown else "failed"
        delivery.error_code = exc.error_code
        session.commit()
        raise

    telegram_message = result.get("result", {}) if isinstance(result, dict) else {}
    delivery.status = "sent"
    delivery.telegram_message_id = str(telegram_message.get("message_id", "")) or None
    # Telegram does not report a bot's own posts back to it, so keep them for reading here.
    _store_own_post(session, destination, telegram_message.get("message_id"), args.text)
    session.commit()
    return {
        "status": "sent",
        "duplicate": False,
        "destination": destination.alias,
        "message_id": delivery.telegram_message_id,
        "sent_at": datetime.now(UTC).isoformat(),
    }


def _store_own_post(
    session: Session, destination: TelegramDestination, message_id: Any, text: str
) -> None:
    if not isinstance(message_id, int):
        return
    post = session.scalar(
        select(TelegramPost).where(
            TelegramPost.destination_id == destination.id,
            TelegramPost.message_id == message_id,
        )
    )
    if post is None:
        post = TelegramPost(
            destination_id=destination.id, message_id=message_id, posted_at=datetime.now(UTC)
        )
        session.add(post)
    post.encrypted_text = get_cipher().encrypt(text)


class EditMessageInput(BaseModel):
    destination: str = Field(..., min_length=2, max_length=64, description="Channel alias.")
    message_id: int = Field(..., ge=1, description="Id of a post sent through this gateway.")
    text: str = Field(..., min_length=1, max_length=4096, description="The new full text.")
    parse_mode: ParseMode | None = Field(
        None, description="Optional text formatting: Markdown, MarkdownV2, or HTML."
    )


class DeleteMessageInput(BaseModel):
    destination: str = Field(..., min_length=2, max_length=64, description="Channel alias.")
    message_id: int = Field(..., ge=1, description="Id of a post sent through this gateway.")


class ReactInput(BaseModel):
    destination: str = Field(..., min_length=2, max_length=64, description="Channel alias.")
    message_id: int = Field(..., ge=1, description="Id of the post to react to.")
    emoji: str | None = Field(
        None,
        max_length=8,
        description="One emoji Telegram allows as a reaction, such as a thumbs up. "
        "Omit to remove the bot's reaction.",
    )


def _call(session: Session, ctx: CallContext, method: str, body: dict[str, Any]) -> None:
    settings = get_settings()
    token = TELEGRAM_API_KEY.get_credentials(session, ctx, settings)
    telegram_request(settings, token, method, json=body)


def _require_own(
    session: Session, destination: TelegramDestination, message_id: int
) -> TelegramDelivery:
    sent = session.scalar(
        select(TelegramDelivery).where(
            TelegramDelivery.destination_id == destination.id,
            TelegramDelivery.telegram_message_id == str(message_id),
            TelegramDelivery.status == "sent",
        )
    )
    if sent is None:
        raise ToolError("forbidden", "Only posts sent through this gateway can be changed.")
    return sent


def edit_message(args: EditMessageInput, ctx: CallContext, session: Session) -> dict:
    destination, _ = require(session, ctx, args.destination, "edit")
    delivery = _require_own(session, destination, args.message_id)
    body: dict[str, Any] = {
        "chat_id": destination.chat_id,
        "message_id": args.message_id,
        "text": args.text,
    }
    if args.parse_mode is not None:
        body["parse_mode"] = args.parse_mode
    _call(session, ctx, "editMessageText", body)
    release_key(delivery)  # the channel no longer shows the text that was sent
    post = session.scalar(
        select(TelegramPost).where(
            TelegramPost.destination_id == destination.id,
            TelegramPost.message_id == args.message_id,
        )
    )
    if post is not None:
        post.encrypted_text = get_cipher().encrypt(args.text)
        post.edited_at = datetime.now(UTC)
    return {"status": "edited", "destination": destination.alias, "message_id": args.message_id}


def delete_message(args: DeleteMessageInput, ctx: CallContext, session: Session) -> dict:
    destination, _ = require(session, ctx, args.destination, "delete")
    delivery = _require_own(session, destination, args.message_id)
    _call(
        session,
        ctx,
        "deleteMessage",
        {"chat_id": destination.chat_id, "message_id": args.message_id},
    )
    release_key(delivery)
    session.execute(
        delete(TelegramPost).where(
            TelegramPost.destination_id == destination.id,
            TelegramPost.message_id == args.message_id,
        )
    )
    return {"status": "deleted", "destination": destination.alias, "message_id": args.message_id}


def react(args: ReactInput, ctx: CallContext, session: Session) -> dict:
    destination, _ = require(session, ctx, args.destination, "react")
    reaction = [{"type": "emoji", "emoji": args.emoji}] if args.emoji else []
    _call(
        session,
        ctx,
        "setMessageReaction",
        {"chat_id": destination.chat_id, "message_id": args.message_id, "reaction": reaction},
    )
    return {
        "status": "reacted" if args.emoji else "reaction_removed",
        "destination": destination.alias,
        "message_id": args.message_id,
    }


def _tier_for(action: str):
    """The tier of a call is what the user chose for that channel and client."""

    def resolve(args: BaseModel, ctx: CallContext, session: Session) -> RiskTier:
        _, mode = require(session, ctx, args.destination, action)
        return RiskTier.MEDIUM if mode == "ask" else RiskTier.LOW

    return resolve


def _send_message_preview(args: SendMessageInput) -> str:
    # The whole text: the user must see everything they approve.
    return f'Send Telegram message to {args.destination}: "{args.text}"'


def _edit_preview(args: EditMessageInput) -> str:
    return f'Change post {args.message_id} in {args.destination} to: "{args.text}"'


def _delete_preview(args: DeleteMessageInput) -> str:
    return f"Delete post {args.message_id} from {args.destination}"


def _react_preview(args: ReactInput) -> str:
    what = f"React {args.emoji} to" if args.emoji else "Remove the reaction from"
    return f"{what} post {args.message_id} in {args.destination}"


def register(registry, settings: Settings) -> None:
    """Register the Telegram tools that change a channel."""
    registry.add(
        ToolSpec(
            name="telegram_send_message",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                "Post a text message to one verified Telegram channel alias using the current "
                "user's connected bot. Publishing is immediate. The same text to the same "
                f"channel within {REPEAT_WINDOW.seconds // 60} minutes is not posted "
                "twice. Returns the post's message_id."
            ),
            input_model=SendMessageInput,
            handler=send_message,
            preview_builder=_send_message_preview,
            requires_confirmation=False,
            tier_resolver=_tier_for("send"),
            # The composer widget asks "Send to <destination>?" itself before this call.
            ui_app_callable=True,
        )
    )
    registry.add(
        ToolSpec(
            name="telegram_edit_message",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description="Replace the text of a channel post that was sent through this gateway.",
            input_model=EditMessageInput,
            handler=edit_message,
            preview_builder=_edit_preview,
            tier_resolver=_tier_for("edit"),
        )
    )
    registry.add(
        ToolSpec(
            name="telegram_delete_message",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description=(
                "Delete a channel post that was sent through this gateway. It cannot be restored."
            ),
            input_model=DeleteMessageInput,
            handler=delete_message,
            preview_builder=_delete_preview,
            tier_resolver=_tier_for("delete"),
        )
    )
    registry.add(
        ToolSpec(
            name="telegram_react",
            provider=PROVIDER,
            risk=RiskLevel.MUTATING,
            description="Set or remove the bot's emoji reaction on a channel post.",
            input_model=ReactInput,
            handler=react,
            preview_builder=_react_preview,
            tier_resolver=_tier_for("react"),
        )
    )
