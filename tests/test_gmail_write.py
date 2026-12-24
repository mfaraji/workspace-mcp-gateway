"""Tests for Gmail draft tools: HTML drafts, reply scoping, ownership, sending what was shown."""

from __future__ import annotations

import base64
import copy
import email
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from gateway.audit.log import summarize_input
from gateway.db.base import Base
from gateway.db.models import GmailAgentDraft, User
from gateway.providers.base import CallContext, RiskLevel, RiskTier
from gateway.providers.google.gmail import read, write
from gateway.providers.registry import ToolError, ToolRegistry
from tests.test_gmail_read import LABEL, LABELS, _Exec, _msg, _Resource


class _Drafts:
    def __init__(self):
        self.created = []
        self.deleted = []
        self.sent = []
        self.message = _msg("m9", [])
        self.answer = {"id": "s1", "threadId": "t9", "labelIds": ["SENT"]}

    def create(self, **kw):
        self.created.append(kw)
        thread = kw["body"]["message"].get("threadId", "t9")
        return _Exec({"id": "d1", "message": {"id": "m9", "threadId": thread}})

    def delete(self, **kw):
        self.deleted.append(kw)
        return _Exec({})

    def get(self, **kw):
        return _Exec({"id": kw["id"], "message": copy.deepcopy(self.message)})

    def update(self, **kw):
        self.updated = kw
        return _Exec({"id": kw["id"]})

    def send(self, **kw):
        self.sent.append(kw)
        if isinstance(self.answer, Exception):
            raise self.answer
        return _Exec(self.answer)


class _Svc:
    def __init__(self, messages):
        self.drafts_res = _Drafts()
        self.labels_res = _Resource({"list": lambda **k: {"labels": LABELS}})
        self.messages_res = _Resource({"get": lambda **k: messages[k["id"]]})

    def users(self):
        return self

    def drafts(self):
        return self.drafts_res

    def labels(self):
        return self.labels_res

    def messages(self):
        return self.messages_res


@pytest.fixture
def ctx():
    return CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[User.__table__, GmailAgentDraft.__table__])
    with Session(engine) as s:
        yield s


def _use(monkeypatch, svc):
    conn = SimpleNamespace(provider_account_id="acct", provider_email="me@example.com")
    conn.status = "active"
    monkeypatch.setattr(write, "gmail_service_and_connection", lambda _s, _c: (svc, conn))
    monkeypatch.setattr(write, "list_connections", lambda *_a: [conn])


def _raw_message(svc):
    raw = svc.drafts_res.created[0]["body"]["message"]["raw"]
    return email.message_from_bytes(base64.urlsafe_b64decode(raw))


def test_drafts_need_no_question_and_the_only_send_tool_does():
    registry = ToolRegistry()
    write.register(registry)
    read.register(registry)
    assert [s.name for s in registry._specs if "send" in s.name] == ["google_gmail_send_draft"]
    for s in registry._specs:
        if s.risk is RiskLevel.MUTATING:
            asks = s.name == "google_gmail_send_draft"
            assert s.default_tier is (RiskTier.MEDIUM if asks else RiskTier.LOW)
            assert s.read_only_hint is False
            assert not (asks and s.ui_app_callable)  # a widget cannot send


def test_html_draft_is_multipart_with_text_fallback(monkeypatch, ctx, session):
    svc = _Svc({})
    _use(monkeypatch, svc)
    out = write.create_draft(
        write.CreateDraftInput(to=["a@example.com"], subject="S", body_html="<p>Hello</p>"),
        ctx,
        session,
    )
    assert out["status"] == "draft_created"
    msg = _raw_message(svc)
    assert msg.get_content_type() == "multipart/alternative"
    types = [p.get_content_type() for p in msg.get_payload()]
    assert types == ["text/plain", "text/html"]
    assert "Hello" in msg.get_payload()[0].get_payload(decode=True).decode()


def test_reply_to_unlabelled_rejected(monkeypatch, ctx, session):
    _use(monkeypatch, _Svc({"m": _msg("m", ["INBOX"])}))
    with pytest.raises(ToolError) as e:
        args = write.CreateDraftInput(body_text="x", reply_to_message_id="m")
        write.create_draft(args, ctx, session)
    assert e.value.error_code == "not_found"


def test_reply_threads_message(monkeypatch, ctx, session):
    orig = _msg("m", [LABEL])
    orig["payload"]["headers"].append({"name": "Message-ID", "value": "<abc@x>"})
    svc = _Svc({"m": orig})
    _use(monkeypatch, svc)
    write.create_draft(write.CreateDraftInput(body_text="x", reply_to_message_id="m"), ctx, session)
    assert svc.drafts_res.created[0]["body"]["message"]["threadId"] == "t1"
    msg = _raw_message(svc)
    assert msg["In-Reply-To"] == "<abc@x>"
    assert msg["To"] == "a@example.com"
    assert msg["Subject"] == "Re: Hi"


def test_requires_a_body(monkeypatch, ctx, session):
    _use(monkeypatch, _Svc({}))
    with pytest.raises(ToolError):
        write.create_draft(write.CreateDraftInput(to=["a@example.com"]), ctx, session)


def test_invalid_address_rejected():
    with pytest.raises(ValueError):
        write.CreateDraftInput(to=["bad\nBcc: x@y.com"], body_text="x")


def test_update_delete_require_ownership(monkeypatch, ctx, session):
    svc = _Svc({})
    _use(monkeypatch, svc)
    with pytest.raises(ToolError) as e:
        write.delete_draft(write.DeleteDraftInput(draft_id="foreign"), ctx, session)
    assert e.value.error_code == "not_found"
    with pytest.raises(ToolError):
        write.update_draft(write.UpdateDraftInput(draft_id="foreign", subject="s"), ctx, session)
    assert svc.drafts_res.deleted == []


def test_create_then_delete_owned(monkeypatch, ctx, session):
    svc = _Svc({})
    _use(monkeypatch, svc)
    session.add(User(id=ctx.user_id, external_user_id="u"))
    session.flush()
    write.create_draft(write.CreateDraftInput(body_text="x"), ctx, session)
    session.flush()
    write.delete_draft(write.DeleteDraftInput(draft_id="d1"), ctx, session)
    assert svc.drafts_res.deleted[0]["id"] == "d1"


def test_draft_of_another_account_is_not_found(monkeypatch, ctx, session):
    svc = _Svc({})
    _use(monkeypatch, svc)
    session.add(User(id=ctx.user_id, external_user_id="u"))
    session.flush()
    write.create_draft(write.CreateDraftInput(body_text="x"), ctx, session)
    session.flush()
    other = CallContext(
        user_id=ctx.user_id, external_user_id="u", request_id="r", account="other@example.com"
    )
    with pytest.raises(ToolError) as e:
        write.delete_draft(write.DeleteDraftInput(draft_id="d1"), other, session)
    assert e.value.error_code == "not_found"
    assert svc.drafts_res.deleted == []


def test_audit_drops_content():
    s = summarize_input(
        "google_gmail_create_draft",
        {
            "to": ["a@b.com"],
            "subject": "secret",
            "body_html": "<p>x</p>",
            "reply_to_message_id": "m",
        },
    )
    assert "secret" not in s and "a@b.com" not in s and "reply_to_message_id='m'" in s


def _drafted(monkeypatch, ctx, session):
    svc = _Svc({})
    _use(monkeypatch, svc)
    session.add(User(id=ctx.user_id, external_user_id="u"))
    session.flush()
    made = write.create_draft(
        write.CreateDraftInput(to=["a@example.com"], body_text="x"), ctx, session
    )
    session.flush()
    return svc, made


def _send(ctx, session, fingerprint, draft_id="d1"):
    args = write.SendDraftInput(draft_id=draft_id, fingerprint=fingerprint)
    return write.send_draft(args, ctx, session)


def test_the_draft_that_was_shown_is_sent_once_by_its_id(monkeypatch, ctx, session):
    svc, made = _drafted(monkeypatch, ctx, session)
    shown = read.get_draft(read.GetDraftInput(draft_id="d1"), ctx, session)
    assert shown["fingerprint"] == made["fingerprint"] and len(made["fingerprint"]) == 64
    out = _send(ctx, session, shown["fingerprint"])
    assert out == {"status": "sent", "message_id": "s1", "thread_id": "t9"}
    # By id alone: a connection that repeats the request finds no draft the second time.
    assert svc.drafts_res.sent == [{"userId": "me", "body": {"id": "d1"}}]


def test_only_its_own_drafts_can_be_sent(monkeypatch, ctx, session):
    svc, made = _drafted(monkeypatch, ctx, session)
    with pytest.raises(ToolError) as e:
        _send(ctx, session, made["fingerprint"], draft_id="written-in-gmail")
    assert e.value.error_code == "not_found"
    stranger = CallContext(user_id=uuid.uuid4(), external_user_id="v", request_id="r")
    with pytest.raises(ToolError):
        _send(stranger, session, made["fingerprint"])
    assert svc.drafts_res.sent == []


def _header(name, value):
    return lambda m: m["payload"]["headers"].append({"name": name, "value": value})


def _attach(message):
    message["payload"]["parts"][1]["filename"] = "b.pdf"


def _rewrite(message):
    data = base64.urlsafe_b64encode(b"other").decode()
    message["payload"]["parts"][0]["parts"][0]["body"]["data"] = data


@pytest.mark.parametrize(
    "edit",
    [
        _header("To", "b@example.com"),
        _header("Cc", "b@example.com"),
        _header("Bcc", "b@example.com"),
        lambda m: m["payload"]["headers"][0].update(value="Other"),
        _rewrite,
        _attach,
        lambda m: m.update(id="m10"),  # Gmail gives every saved version a new id
    ],
)
def test_a_draft_edited_in_gmail_is_not_sent(monkeypatch, ctx, session, edit):
    svc, made = _drafted(monkeypatch, ctx, session)
    edit(svc.drafts_res.message)
    out = _send(ctx, session, made["fingerprint"])
    assert out["status"] == "changed" and "nothing was sent" in out["message"].lower()
    assert svc.drafts_res.sent == []


def _http_error(status):
    from googleapiclient.errors import HttpError

    return HttpError(SimpleNamespace(status=status, reason="r"), b"{}")


@pytest.mark.parametrize(
    "error, status",
    [
        (_http_error(400), "not_sent"),
        (_http_error(403), "not_sent"),
        (_http_error(429), "not_sent"),
        (_http_error(404), "unknown"),  # gone since we read it a moment ago: perhaps sent
        (_http_error(500), "unknown"),
        (_http_error(503), "unknown"),
        (TimeoutError("no answer"), "unknown"),
        (ConnectionResetError(), "unknown"),
    ],
)
def test_only_a_clear_no_is_reported_as_not_sent(monkeypatch, ctx, session, error, status):
    svc, made = _drafted(monkeypatch, ctx, session)
    svc.drafts_res.answer = error
    assert _send(ctx, session, made["fingerprint"])["status"] == status
    assert len(svc.drafts_res.sent) == 1  # never a second try


def test_a_draft_that_is_gone_says_so(monkeypatch, ctx, session):
    svc, made = _drafted(monkeypatch, ctx, session)
    monkeypatch.setattr(svc.drafts_res, "get", lambda **_k: (_ for _ in ()).throw(_http_error(404)))
    with pytest.raises(ToolError) as e:
        _send(ctx, session, made["fingerprint"])
    assert e.value.error_code == "not_found" and "no longer in Gmail" in str(e.value)
    assert svc.drafts_res.sent == []


def test_a_draft_shows_bcc_and_parts_without_a_name(monkeypatch, ctx, session):
    svc, _ = _drafted(monkeypatch, ctx, session)
    _header("Bcc", "quiet@example.com")(svc.drafts_res.message)
    svc.drafts_res.message["payload"]["parts"].append(
        {"mimeType": "text/calendar", "body": {"data": "eA==", "size": 1}}
    )
    shown = read.get_draft(read.GetDraftInput(draft_id="d1"), ctx, session)
    assert shown["headers"]["Bcc"] == "quiet@example.com"
    assert shown["account"] == "me@example.com"
    assert [(a["filename"], a["mime_type"]) for a in shown["attachments"]] == [
        ("a.pdf", "application/pdf"),
        ("", "text/calendar"),
    ]


def test_an_update_keeps_bcc_and_gives_the_new_fingerprint(monkeypatch, ctx, session):
    svc, made = _drafted(monkeypatch, ctx, session)
    _header("Bcc", "quiet@example.com")(svc.drafts_res.message)
    out = write.update_draft(write.UpdateDraftInput(draft_id="d1", subject="New"), ctx, session)
    raw = svc.drafts_res.updated["body"]["message"]["raw"]
    assert email.message_from_bytes(base64.urlsafe_b64decode(raw))["Bcc"] == "quiet@example.com"
    assert len(out["fingerprint"]) == 64 and out["fingerprint"] != made["fingerprint"]


def test_a_draft_is_made_even_when_it_cannot_be_read_back(monkeypatch, ctx, session):
    svc = _Svc({})
    _use(monkeypatch, svc)
    monkeypatch.setattr(svc.drafts_res, "get", lambda **_k: (_ for _ in ()).throw(TimeoutError()))
    out = write.create_draft(write.CreateDraftInput(body_text="x"), ctx, session)
    assert out["status"] == "draft_created" and out["fingerprint"] is None
