"""The public endpoint Telegram delivers a connected bot's channel posts to."""

from __future__ import annotations

import hmac
import json
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from gateway.config import get_settings
from gateway.db.engine import session_scope
from gateway.providers.telegram.inbound import receive_update, webhook_secret

router = APIRouter()
_MAX_BYTES = 256 * 1024


@router.post("/webhooks/telegram/{connection_id}", include_in_schema=False)
async def telegram_webhook(connection_id: uuid.UUID, request: Request):
    expected = webhook_secret(get_settings(), connection_id)
    given = request.headers.get("x-telegram-bot-api-secret-token", "")
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return Response(status_code=403)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BYTES:
            return Response(status_code=413)
    try:
        update = json.loads(bytes(body))
    except ValueError:
        return Response(status_code=400)
    if not isinstance(update, dict):
        return Response(status_code=400)

    def store() -> None:
        with session_scope() as session:
            receive_update(session, connection_id, update)

    try:
        await run_in_threadpool(store)
    except SQLAlchemyError:
        return Response(status_code=503)  # Telegram delivers it again
    return Response(status_code=200)
