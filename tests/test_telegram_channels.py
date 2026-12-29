"""Per-client Telegram channel permissions, received posts and the webhook.

Every database test runs inside one transaction that is rolled back; commits made by the code
under test only release savepoints.
"""

from __future__ import annotations

import importlib.util
import json
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from gateway.api import telegram_webhook
from gateway.config import get_settings
from gateway.connectors.apikey import store_api_key
from gateway.db.engine import check_database, get_engine
from gateway.db.models import (
    ClientGrant,
    TelegramChannelPermission,
    TelegramDestination,
    TelegramPost,
)
from gateway.identity.models import AuthenticatedUser
from gateway.identity.resolver import get_or_create_user
from gateway.oauth.clerk import issuer_url
from gateway.providers.base import CallContext, RiskTier
from gateway.providers.registry import ToolError
from gateway.providers.telegram import inbound, permissions, read, write

database = pytest.mark.skipif(
    not check_database(), reason="database not reachable; run migrations first"
)


@contextmanager
def rolled_back():
    connection = get_engine().connect()
    transaction = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        yield session
    finally:
        session.close()
        transaction.rollback()
        connection.close()


def _seed(session, *tools):
    """One user with a bot, one channel, and one approved client."""
    user = get_or_create_user(session, AuthenticatedUser(f"itest-tg-{uuid.uuid4().hex}"))
    conn = store_api_key(session, user.id, "telegram", "123:TOKEN")
    conn.connection_metadata = {"bot_id": "123", "reading": "on"}
    channel = TelegramDestination(
        connection_id=conn.id,
        alias="news",
        chat_id="-1001",
        title="News",
        verified_at=datetime.now(UTC),
    )
    grant = ClientGrant(
        user_id=user.id, issuer=issuer_url(get_settings()), client_id="client-a", tools=list(tools)
    )
    session.add_all([channel, grant])
    session.flush()
    ctx = CallContext(
        user_id=user.id,
        external_user_id=user.external_user_id,
        request_id=uuid.uuid4().hex,
        oauth_client_id="client-a",
    )
    return SimpleNamespace(user=user, conn=conn, channel=channel, grant=grant, ctx=ctx)


def _allow(session, seed, **modes):
    permissions.save(
        session,
        get_settings(),
        seed.user.id,
        seed.grant,
        {"news": permissions.ChannelPermission(**modes)},
    )


def _post(message_id, body="hello", **extra):
    return {
        "channel_post": {
            "chat": {"id": -1001},
            "message_id": message_id,
            "date": int(datetime.now(UTC).timestamp()),
            "text": body,
            **extra,
        }
    }


@database
def test_a_client_may_only_read_until_the_user_allows_more():
    with rolled_back() as session:
        seed = _seed(session)
        assert permissions.require(session, seed.ctx, "news", "read")[0].id == seed.channel.id
        for action in permissions.ACTIONS:
            with pytest.raises(ToolError) as error:
                permissions.require(session, seed.ctx, "news", action)
            assert error.value.error_code == "forbidden"


@database
def test_saving_keeps_the_grant_in_step_and_other_services_untouched():
    with rolled_back() as session:
        seed = _seed(session, "google_tasks_list_tasks")
        _allow(session, seed, send="ask", delete="direct")
        assert set(seed.grant.tools) == {
            "google_tasks_list_tasks",
            "telegram_list_destinations",
            "telegram_read_posts",
            "telegram_send_message",
            "telegram_delete_message",
        }
        _allow(session, seed, read=False)
        assert seed.grant.tools == ["google_tasks_list_tasks"]
        # Another client is unaffected by this one's settings.
        other = CallContext(
            user_id=seed.user.id,
            external_user_id=seed.ctx.external_user_id,
            request_id="r",
            oauth_client_id="client-b",
        )
        assert permissions.require(session, other, "news", "read")


@database
def test_the_channel_mode_decides_whether_the_user_is_asked():
    with rolled_back() as session:
        seed = _seed(session)
        _allow(session, seed, send="ask", react="direct")
        send = write._tier_for("send")
        react = write._tier_for("react")
        args = SimpleNamespace(destination="news")
        assert send(args, seed.ctx, session) is RiskTier.MEDIUM
        assert react(args, seed.ctx, session) is RiskTier.LOW
        with pytest.raises(ToolError):
            write._tier_for("delete")(args, seed.ctx, session)


@database
def test_received_posts_are_stored_encrypted_and_read_back(monkeypatch):
    with rolled_back() as session:
        seed = _seed(session)
        inbound.receive_update(session, seed.conn.id, _post(1, "first words"))
        inbound.receive_update(session, seed.conn.id, _post(2, "", photo=[{}], caption="sunset"))
        other_chat = _post(3, "not ours")
        other_chat["channel_post"]["chat"]["id"] = -999
        inbound.receive_update(session, seed.conn.id, other_chat)
        session.flush()
        stored = session.scalars(
            select(TelegramPost).where(TelegramPost.destination_id == seed.channel.id)
        ).all()
        assert len(stored) == 2
        assert all(b"words" not in p.encrypted_text for p in stored)

        result = read.read_posts(read.ReadPostsInput(destination="news"), seed.ctx, session)
        assert [(p["message_id"], p["text"]) for p in result["posts"]] == [
            (2, "[photo] sunset"),
            (1, "first words"),
        ]
        assert result["has_more"] is False


@database
def test_old_posts_expire_and_losing_admin_pauses_the_channel():
    with rolled_back() as session:
        seed = _seed(session)
        old = _post(1)
        old["channel_post"]["date"] = int(
            (datetime.now(UTC) - timedelta(days=inbound.RETENTION_DAYS + 1)).timestamp()
        )
        inbound.receive_update(session, seed.conn.id, old)
        session.flush()
        result = read.read_posts(read.ReadPostsInput(destination="news"), seed.ctx, session)
        assert result["posts"] == []

        member = {"my_chat_member": {"chat": {"id": -1001}, "new_chat_member": {"status": "left"}}}
        inbound.receive_update(session, seed.conn.id, member)
        assert seed.channel.enabled is False


@database
def test_only_posts_sent_through_the_gateway_can_be_edited_or_deleted(monkeypatch):
    calls = []
    monkeypatch.setattr(write, "_call", lambda _s, _c, method, body: calls.append(method))
    monkeypatch.setattr(write, "telegram_request", lambda *a, **k: {"result": {"message_id": 7}})
    monkeypatch.setattr(write.TELEGRAM_API_KEY, "get_credentials", lambda *a: "123:TOKEN")
    with rolled_back() as session:
        seed = _seed(session)
        _allow(session, seed, send="direct", edit="direct", delete="direct")
        inbound.receive_update(session, seed.conn.id, _post(5, "written by a person"))
        with pytest.raises(ToolError):
            write.delete_message(
                write.DeleteMessageInput(destination="news", message_id=5), seed.ctx, session
            )
        assert calls == []

        sent = write.send_message(
            write.SendMessageInput(destination="news", text="mine"), seed.ctx, session
        )
        assert sent["message_id"] == "7"
        write.edit_message(
            write.EditMessageInput(destination="news", message_id=7, text="mine, fixed"),
            seed.ctx,
            session,
        )
        posts = read.read_posts(read.ReadPostsInput(destination="news"), seed.ctx, session)
        assert posts["posts"][0]["text"] == "mine, fixed"
        assert posts["posts"][0]["sent_through_gateway"] is True
        write.delete_message(
            write.DeleteMessageInput(destination="news", message_id=7), seed.ctx, session
        )
        posts = read.read_posts(read.ReadPostsInput(destination="news"), seed.ctx, session)
        assert [p["message_id"] for p in posts["posts"]] == [5]
        assert calls == ["editMessageText", "deleteMessage"]


@database
def test_a_new_channel_is_read_only_for_approved_clients_and_removal_forgets():
    with rolled_back() as session:
        seed = _seed(session, "google_tasks_list_tasks")
        permissions.grant_reading_to_all(session, get_settings(), seed.user.id, seed.channel)
        assert "telegram_read_posts" in seed.grant.tools
        assert "telegram_send_message" not in seed.grant.tools
        _allow(session, seed, send="direct")
        permissions.forget_client(session, get_settings(), seed.user.id, "client-a")
        assert session.scalars(select(TelegramChannelPermission)).all() == []


@database
@pytest.mark.parametrize("tier,mode", [(None, "direct"), ("medium", "ask")])
def test_migration_keeps_today_s_senders_sending(tier, mode):
    path = (
        Path(__file__).parent.parent
        / "migrations"
        / "versions"
        / "0017_telegram_channels.py"
    )
    spec = importlib.util.spec_from_file_location("migration_0017", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with rolled_back() as session:
        seed = _seed(session, "telegram_send_message")
        if tier:
            session.execute(
                text(
                    "INSERT INTO user_tool_settings (id, user_id, tool_name, tier) "
                    "VALUES (:id, :user, 'telegram_send_message', :tier)"
                ),
                {"id": uuid.uuid4(), "user": seed.user.id, "tier": tier},
            )
        module._carry_over(session.connection())
        session.expire_all()
        assert set(seed.grant.tools) == {
            "telegram_list_destinations",
            "telegram_read_posts",
            "telegram_send_message",
        }
        row = session.scalar(
            select(TelegramChannelPermission).where(
                TelegramChannelPermission.destination_id == seed.channel.id
            )
        )
        assert (row.read, row.send, row.edit, row.delete, row.react) == (
            True,
            mode,
            "off",
            "off",
            "off",
        )


def test_the_webhook_needs_telegrams_secret_header(monkeypatch):
    received = []
    monkeypatch.setattr(
        telegram_webhook, "receive_update", lambda _s, cid, update: received.append(update)
    )

    @contextmanager
    def scope():
        yield None

    monkeypatch.setattr(telegram_webhook, "session_scope", scope)
    app = FastAPI()
    app.include_router(telegram_webhook.router)
    client = TestClient(app)
    connection = uuid.uuid4()
    url = f"/webhooks/telegram/{connection}"
    body = json.dumps({"update_id": 1})
    assert client.post(url, content=body).status_code == 403
    other = inbound.webhook_secret(get_settings(), uuid.uuid4())
    wrong = {"X-Telegram-Bot-Api-Secret-Token": other}
    assert client.post(url, content=body, headers=wrong).status_code == 403
    right = {"X-Telegram-Bot-Api-Secret-Token": inbound.webhook_secret(get_settings(), connection)}
    assert client.post(url, content=body, headers=right).status_code == 200
    assert received == [{"update_id": 1}]


@pytest.mark.parametrize(
    "current,state,set_called", [("", "on", True), ("https://else.test/x", "in_use", False)]
)
def test_another_programs_webhook_is_never_replaced(monkeypatch, current, state, set_called):
    calls = []

    def request(_settings, _token, method, json=None):
        calls.append(method)
        return {"result": {"url": current}}

    monkeypatch.setattr(inbound, "telegram_request", request)
    monkeypatch.setattr(inbound, "_token", lambda _conn: "123:TOKEN")
    settings = get_settings().model_copy(update={"base_url": "https://gw.example.test"})
    conn = SimpleNamespace(id=uuid.uuid4(), connection_metadata={})
    assert inbound.ensure_webhook(settings, conn) == state
    assert ("setWebhook" in calls) is set_called
    assert conn.connection_metadata["reading"] == state
