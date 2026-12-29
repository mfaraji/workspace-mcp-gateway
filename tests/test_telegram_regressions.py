"""Regressions: token in logs, repeated sends, alias reuse, previews, uncertain delivery,
reading staying off, and the webhook's state."""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select

from gateway.api.telegram import _tool_error
from gateway.config import get_settings
from gateway.db.models import TelegramDelivery, TelegramDestination
from gateway.logging import configure_logging
from gateway.providers.registry import ToolError
from gateway.providers.telegram import client, inbound, permissions, service, write
from tests.test_telegram_channels import _allow, database, rolled_back
from tests.test_telegram_channels import _seed as _seed_channel


def _seed(session, *tools):
    seed = _seed_channel(session, *tools)
    session.expire(seed.conn)  # load its token, as a new request would
    return seed


def _transport(monkeypatch, handler):
    """Real httpx requests answered by ``handler``."""

    def post(url, json=None, timeout=None):
        with httpx.Client(transport=httpx.MockTransport(handler)) as http:
            return http.post(url, json=json, timeout=timeout)

    monkeypatch.setattr(client.httpx, "post", post)


# --- 1. The bot token never reaches the log


def test_the_bot_token_is_not_logged(monkeypatch, caplog):
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    before = [logger.level for logger in loggers]
    try:
        for logger in loggers:
            logger.setLevel(logging.NOTSET)
        configure_logging()
        with caplog.at_level(logging.DEBUG):  # the root logger, as LOG_LEVEL=DEBUG would
            _transport(monkeypatch, lambda _r: httpx.Response(200, json={"ok": True}))
            client.telegram_request(get_settings(), "123:SECRET", "getMe")
        assert "SECRET" not in caplog.text
        assert all(logger.getEffectiveLevel() >= logging.WARNING for logger in loggers)
    finally:
        for logger, level in zip(loggers, before, strict=True):
            logger.setLevel(level)


# --- 2. The same text is not published twice


@pytest.fixture
def telegram(monkeypatch):
    """Counts sendMessage calls; ``fail`` makes them raise."""
    state = SimpleNamespace(sent=0, fail=None)

    def request(_settings, _token, _method, json=None):
        state.sent += 1
        if state.fail:
            raise state.fail
        return {"ok": True, "result": {"message_id": state.sent}}

    monkeypatch.setattr(write, "telegram_request", request)
    return state


def _send(session, seed, body="same", **ctx):
    ctx = replace(seed.ctx, request_id=uuid.uuid4().hex, **ctx)
    return write.send_message(write.SendMessageInput(destination="news", text=body), ctx, session)


def _age(session, by):
    for delivery in session.scalars(select(TelegramDelivery)):
        delivery.created_at = datetime.now(UTC) - by
    session.flush()


@database
def test_a_repeated_send_is_not_posted_again(telegram):
    with rolled_back() as session:
        seed = _seed(session)
        _allow(session, seed, send="direct")
        first, second = _send(session, seed), _send(session, seed)
        assert (first["duplicate"], second["duplicate"]) == (False, True)
        assert second["message_id"] == first["message_id"]
        assert telegram.sent == 1
        assert _send(session, seed, "other text")["duplicate"] is False
        # The same text later is a new post, and the first one still counts as ours.
        _age(session, write.REPEAT_WINDOW + timedelta(seconds=5))
        assert _send(session, seed)["duplicate"] is False
        assert write._require_own(session, seed.channel, int(first["message_id"]))


@database
def test_an_unconfirmed_send_is_refused_until_the_window_ends(telegram):
    telegram.fail = client.TelegramProviderError("provider_timeout", "?", delivery_unknown=True)
    with rolled_back() as session:
        seed = _seed(session)
        _allow(session, seed, send="direct")
        with pytest.raises(ToolError):
            _send(session, seed)
        with pytest.raises(ToolError) as error:
            _send(session, seed)
        assert error.value.error_code == "delivery_unknown"
        assert telegram.sent == 1


@database
def test_a_refused_send_can_be_retried_at_once(telegram):
    telegram.fail = client.TelegramProviderError("rate_limited", "slow down")
    with rolled_back() as session:
        seed = _seed(session)
        _allow(session, seed, send="direct")
        with pytest.raises(ToolError):
            _send(session, seed)
        telegram.fail = None
        assert _send(session, seed)["duplicate"] is False


@database
@pytest.mark.parametrize("change", ["edit", "delete"])
def test_text_no_longer_in_the_channel_can_be_sent_again(telegram, monkeypatch, change):
    monkeypatch.setattr(write, "_call", lambda *_: None)
    with rolled_back() as session:
        seed = _seed(session)
        _allow(session, seed, send="direct", edit="direct", delete="direct")
        target = {"destination": "news", "message_id": int(_send(session, seed)["message_id"])}
        if change == "edit":
            write.edit_message(write.EditMessageInput(**target, text="new"), seed.ctx, session)
        else:
            write.delete_message(write.DeleteMessageInput(**target), seed.ctx, session)
        assert _send(session, seed)["duplicate"] is False


@database
def test_a_missing_token_leaves_no_pending_delivery(telegram, monkeypatch):
    def missing(*_):
        raise ToolError("not_connected", "no token")

    with rolled_back() as session:
        seed = _seed(session)
        _allow(session, seed, send="direct")
        monkeypatch.setattr(write.TELEGRAM_API_KEY, "get_credentials", missing)
        with pytest.raises(ToolError):
            _send(session, seed)
        assert session.scalars(select(TelegramDelivery)).all() == []


# --- 3. An alias stays with its channel


@database
def test_an_alias_is_not_moved_to_another_channel(monkeypatch):
    chat = {"id": -2002, "type": "channel", "title": "Other"}
    answers = {"getMe": {"id": 123}, "getChat": chat, "getChatMember": {"status": "creator"}}
    monkeypatch.setattr(
        service, "telegram_request", lambda _s, _t, method, json=None: {"result": answers[method]}
    )
    with rolled_back() as session:
        seed = _seed(session)
        with pytest.raises(ToolError) as error:
            service.verify_destination(session, seed.ctx, "news", "@other", get_settings())
        assert _tool_error(error.value).status_code == 409
        assert seed.channel.chat_id == "-1001"
        # Checking the same channel again still works.
        chat["id"] = -1001
        again = service.verify_destination(session, seed.ctx, "news", "-1001", get_settings())
        assert again.id == seed.channel.id


# --- 4. The user sees everything they approve


def test_previews_show_the_whole_text():
    body = "a" * 4090 + "ENDING"
    send = write.SendMessageInput(destination="news", text=body)
    edit = write.EditMessageInput(destination="news", message_id=1, text=body)
    assert body in write._send_message_preview(send)
    assert body in write._edit_preview(edit)


# --- 5. Only a clear failure is reported as not sent


@pytest.mark.parametrize(
    "outcome,unknown",
    [
        (httpx.ConnectError("refused"), False),
        (httpx.ConnectTimeout("slow"), False),
        (httpx.ReadTimeout("slow"), True),
        (httpx.ReadError("reset"), True),
        (httpx.RemoteProtocolError("closed"), True),
        (httpx.Response(400, text="bad"), False),
        (httpx.Response(429, text="slow down"), False),
        (httpx.Response(502, text="bad gateway"), True),
        (httpx.Response(200, text="<html>"), True),
        (httpx.Response(200), True),
        (httpx.Response(200, json={"ok": False, "description": "no"}), False),
    ],
)
def test_delivery_certainty(monkeypatch, outcome, unknown):
    def handler(_request):
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    _transport(monkeypatch, handler)
    with pytest.raises(client.TelegramProviderError) as error:
        client.telegram_request(get_settings(), "123:TOKEN", "sendMessage")
    assert error.value.delivery_unknown is unknown
    # The composer widget recognises an unconfirmed delivery by these words.
    assert ("did not confirm" in str(error.value)) is unknown


# --- 6. Reading shown as off stays off


def _second_channel(session, seed):
    channel = TelegramDestination(
        connection_id=seed.conn.id,
        alias="private",
        chat_id="-1002",
        title="Private",
        verified_at=datetime.now(UTC),
    )
    session.add(channel)
    session.flush()
    return channel


def _may_read(session, seed, alias):
    try:
        permissions.require(session, seed.ctx, alias, "read")
    except ToolError:
        return False
    return permissions.READ_TOOL in seed.grant.tools


@database
def test_saving_one_channel_does_not_open_another():
    with rolled_back() as session:
        seed = _seed(session)  # no read tool: the screen shows reading as off everywhere
        _second_channel(session, seed)
        _allow(session, seed, read=True, send="direct")
        assert _may_read(session, seed, "news")
        assert not _may_read(session, seed, "private")


@database
def test_adding_a_channel_does_not_open_the_earlier_ones():
    with rolled_back() as session:
        seed = _seed(session)
        added = _second_channel(session, seed)
        permissions.grant_reading_to_all(session, get_settings(), seed.user.id, added)
        assert _may_read(session, seed, "private")
        assert not _may_read(session, seed, "news")


@database
def test_a_client_that_reads_keeps_reading_the_other_channels():
    with rolled_back() as session:
        seed = _seed(session, permissions.LIST_TOOL, permissions.READ_TOOL)
        _second_channel(session, seed)
        _allow(session, seed, send="direct")
        assert _may_read(session, seed, "private")


# --- 7. The webhook's state


class _Bot:
    """Telegram's side of one bot's webhook."""

    def __init__(self, monkeypatch, url=""):
        self.url, self.calls, self.fail = url, [], None
        monkeypatch.setattr(inbound, "telegram_request", self.request)
        monkeypatch.setattr(inbound, "_token", lambda _conn: "123:TOKEN")

    def request(self, _settings, _token, method, json=None):
        self.calls.append(method)
        if self.fail:
            raise self.fail
        if method == "setWebhook":
            self.url = json["url"]
        if method == "deleteWebhook":
            self.url = ""
        return {"result": {"url": self.url}}


def _settings(**changes):
    return get_settings().model_copy(update={"base_url": "https://gw.example.test", **changes})


def _conn():
    return SimpleNamespace(id=uuid.uuid4(), connection_metadata={}, token=object())


def test_only_our_own_webhook_is_deleted(monkeypatch):
    conn = _conn()
    bot = _Bot(monkeypatch)
    inbound.ensure_webhook(_settings(), conn)
    bot.url = "https://else.test/hook"
    inbound.remove_webhook(_settings(), conn)
    assert bot.url == "https://else.test/hook"
    bot.url = inbound.webhook_url(_settings(), conn.id)
    inbound.remove_webhook(_settings(), conn)
    assert bot.url == ""


def test_a_webhook_taken_over_is_noticed(monkeypatch):
    conn = _conn()
    bot = _Bot(monkeypatch)
    assert inbound.ensure_webhook(_settings(), conn) == "on"
    bot.url = "https://else.test/hook"
    assert inbound.ensure_webhook(_settings(), conn) == "in_use"
    assert bot.url == "https://else.test/hook"


@pytest.mark.parametrize(
    "changes", [{"base_url": "https://new.example.test"}, {"session_secret": "rotated"}]
)
def test_a_changed_address_or_secret_registers_again(monkeypatch, changes):
    conn = _conn()
    bot = _Bot(monkeypatch)
    inbound.ensure_webhook(_settings(), conn)
    inbound.ensure_webhook(_settings(), conn)
    assert bot.calls.count("setWebhook") == 1  # unchanged: left alone
    assert inbound.ensure_webhook(_settings(**changes), conn) == "on"
    assert bot.calls.count("setWebhook") == 2
    assert bot.url == inbound.webhook_url(_settings(**changes), conn.id)


def test_a_passing_failure_keeps_a_working_webhook_on(monkeypatch):
    conn = _conn()
    bot = _Bot(monkeypatch)
    inbound.ensure_webhook(_settings(), conn)
    bot.fail = ToolError("provider_timeout", "slow")
    assert inbound.ensure_webhook(_settings(), conn) == "on"
    bot.fail = ToolError("unauthorized", "revoked token")
    assert inbound.ensure_webhook(_settings(), conn) == "unavailable"


@database
def test_opening_the_channels_screen_checks_the_webhook(monkeypatch):
    from contextlib import contextmanager

    from gateway.api import telegram as api

    with rolled_back() as session:
        seed = _seed(session)  # stored as "on"

        @contextmanager
        def scope():
            yield session

        monkeypatch.setattr(api, "session_scope", scope)
        monkeypatch.setattr(api, "_authenticate", lambda _r: (None, seed.user.id))
        _Bot(monkeypatch, url="https://else.test/hook")
        monkeypatch.setattr(api, "get_settings", _settings)
        response = api.channels(SimpleNamespace(session={}))
        assert b'"reading":"in_use"' in response.body
