"""Receiving channel posts, so that reading works.

The Bot API has no history: Telegram sends each new channel post to the bot's webhook, once.
The gateway registers its own webhook for a connected bot that has a channel, and never
replaces one that some other program set. Posts of the user's verified channels are stored
encrypted for ``RETENTION_DAYS``; everything else is dropped unread. Nothing here is logged.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from gateway.config import Settings
from gateway.crypto.tokens import get_cipher
from gateway.db.models import ProviderConnection, TelegramDestination, TelegramPost
from gateway.providers.registry import ToolError
from gateway.providers.telegram.client import PROVIDER, telegram_request

RETENTION_DAYS = 30
ALLOWED_UPDATES = ["channel_post", "edited_channel_post", "my_chat_member"]
_MEDIA = ("photo", "video", "document", "audio", "voice", "animation", "sticker", "poll")


def webhook_secret(settings: Settings, connection_id: uuid.UUID) -> str:
    """Telegram repeats this in a header; derived, so nothing more has to be stored."""
    return hmac.new(
        settings.session_secret.encode(),
        f"telegram-webhook:{connection_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


def webhook_url(settings: Settings, connection_id: uuid.UUID) -> str:
    return f"{settings.base_url.rstrip('/')}/webhooks/telegram/{connection_id}"


def _is_ours(url: str, connection_id: uuid.UUID) -> bool:
    """Whether a registered webhook is this connection's, also under an earlier ``BASE_URL``."""
    return urlsplit(url).path.endswith(f"/webhooks/telegram/{connection_id}")


def _registration(settings: Settings, connection_id: uuid.UUID) -> str:
    """Fingerprint of what was registered. Telegram never shows the secret, so a changed
    ``SESSION_SECRET`` can only be noticed by remembering this."""
    parts = [webhook_url(settings, connection_id), webhook_secret(settings, connection_id)]
    return hashlib.sha256("\0".join(parts + ALLOWED_UPDATES).encode()).hexdigest()[:32]


def _current_webhook(settings: Settings, token: str) -> str:
    info = telegram_request(settings, token, "getWebhookInfo")
    return (info or {}).get("result", {}).get("url") or ""


def _token(conn: ProviderConnection) -> str:
    return get_cipher().decrypt(conn.token.encrypted_access_token)


def ensure_webhook(settings: Settings, conn: ProviderConnection) -> str:
    """Point the bot's updates here and remember the outcome.

    ``on``: posts arrive. ``in_use``: another program receives this bot's updates, so it is
    left alone. ``unavailable``: this gateway has no https address or Telegram did not answer.
    """
    url = webhook_url(settings, conn.id)
    known = conn.connection_metadata or {}
    registration = _registration(settings, conn.id)
    registered = known.get("webhook") == registration
    state = "unavailable"
    if url.startswith("https://"):
        try:
            token = _token(conn)
            current = _current_webhook(settings, token)
            if current and not _is_ours(current, conn.id):
                state = "in_use"
            else:
                if current != url or not registered:
                    telegram_request(
                        settings,
                        token,
                        "setWebhook",
                        json={
                            "url": url,
                            "secret_token": webhook_secret(settings, conn.id),
                            "allowed_updates": ALLOWED_UPDATES,
                        },
                    )
                state = "on"
        except ToolError as exc:
            # A passing failure to check says nothing about a webhook that was working.
            passing = exc.error_code in ("provider_timeout", "provider_error", "rate_limited")
            if passing and registered and known.get("reading") == "on":
                state = "on"
    conn.connection_metadata = {
        **known,
        "reading": state,
        "webhook": registration if state == "on" else None,
    }
    return state


def remove_webhook(settings: Settings, conn: ProviderConnection) -> None:
    """Best effort, before a bot is disconnected or replaced. Only ever removes our own."""
    if conn.token is None:
        return
    try:
        token = _token(conn)
        if _is_ours(_current_webhook(settings, token), conn.id):
            telegram_request(settings, token, "deleteWebhook")
    except ToolError:
        pass


def purge_old_posts(session: Session) -> None:
    cutoff = datetime.now(UTC) - timedelta(days=RETENTION_DAYS)
    session.execute(delete(TelegramPost).where(TelegramPost.posted_at < cutoff))


def post_text(message: dict) -> str:
    """The words of a post. Media is named, never downloaded."""
    text = message.get("text") or message.get("caption") or ""
    kind = next((k for k in _MEDIA if k in message), None)
    if kind:
        text = f"[{kind}] {text}".strip()
    return text[:4096]


def receive_update(session: Session, connection_id: uuid.UUID, update: dict) -> None:
    conn = session.get(ProviderConnection, connection_id)
    if conn is None or conn.provider != PROVIDER or conn.status != "active":
        return
    member = update.get("my_chat_member")
    message = update.get("channel_post") or update.get("edited_channel_post")
    chat = (member or message or {}).get("chat") or {}
    if "id" not in chat:
        return
    destination = session.scalar(
        select(TelegramDestination).where(
            TelegramDestination.connection_id == conn.id,
            TelegramDestination.chat_id == str(chat["id"]),
        )
    )
    if destination is None:
        return
    if member:
        status = (member.get("new_chat_member") or {}).get("status")
        if status not in ("administrator", "creator"):
            destination.enabled = False
        return
    if not destination.enabled or not isinstance(message.get("message_id"), int):
        return
    purge_old_posts(session)
    text = post_text(message)
    if not text:
        return  # a service message: pinned, title changed, and so on
    post = session.scalar(
        select(TelegramPost).where(
            TelegramPost.destination_id == destination.id,
            TelegramPost.message_id == message["message_id"],
        )
    )
    if post is None:
        post = TelegramPost(
            destination_id=destination.id,
            message_id=message["message_id"],
            posted_at=datetime.fromtimestamp(message.get("date", 0), UTC),
        )
        session.add(post)
    if message.get("edit_date"):
        post.edited_at = datetime.fromtimestamp(message["edit_date"], UTC)
    post.encrypted_text = get_cipher().encrypt(text)
