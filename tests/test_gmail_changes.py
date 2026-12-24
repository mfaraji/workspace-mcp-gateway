"""What changed in a mailbox since a cursor, within what is shared. All mail here is invented."""

from __future__ import annotations

import base64
import json
import uuid
from types import SimpleNamespace

import pytest

from gateway.audit.log import summarize_input
from gateway.providers.base import CallContext
from gateway.providers.google.gmail import changes, read
from gateway.providers.registry import ToolError

LABELS = [{"id": "L1", "name": "agent-access"}, {"id": "L2", "name": "Projects"}]
ALL = {"gmail_sharing": {"mode": "all"}}


class Gone(Exception):
    resp = SimpleNamespace(status=404)


class _Call:
    def __init__(self, fn, kwargs):
        self.fn, self.kwargs = fn, kwargs

    def execute(self):
        return self.fn(**self.kwargs)


class Mailbox:
    """A mailbox with a history, as far as these tools use the Gmail API."""

    def __init__(self):
        self.messages_by_id: dict[str, dict] = {}
        self.log: list[tuple[int, dict]] = []
        self.now = 100
        self.oldest = 0
        self.on_list = None  # runs once, when messages are listed
        self.calls: list[tuple[str, dict]] = []
        self.page = 100

    def add(self, mid, labels=("INBOX",), record=True, **headers):
        parts = headers.pop("parts", [])
        self.messages_by_id[mid] = {
            "id": mid,
            "threadId": headers.pop("thread", f"t-{mid}"),
            "labelIds": list(labels),
            "snippet": headers.pop("snippet", "Your visit is confirmed"),
            "internalDate": "1766500000000",
            "payload": {
                "mimeType": "multipart/mixed",
                "headers": [
                    {"name": k.replace("_", "-"), "value": v}
                    for k, v in {
                        "From": "Clinic <hello@clinic.example>",
                        "To": "me@home.example",
                        "Subject": "Appointment",
                        **headers,
                    }.items()
                ],
                "parts": parts,
            },
        }
        if record:
            self.record("messagesAdded", mid)

    def record(self, kind, mid, label_ids=None):
        self.now += 1
        msg = self.messages_by_id[mid]
        entry = {"message": {"id": mid, "threadId": msg["threadId"], "labelIds": msg["labelIds"]}}
        if label_ids:
            entry["labelIds"] = label_ids
        self.log.append((self.now, {"id": str(self.now), kind: [entry]}))

    def delete(self, mid):
        self.record("messagesDeleted", mid)
        del self.messages_by_id[mid]

    def relabel(self, mid, add=(), remove=()):
        msg = self.messages_by_id[mid]
        msg["labelIds"] = [x for x in msg["labelIds"] if x not in remove] + list(add)
        if add:
            self.record("labelsAdded", mid, list(add))
        if remove:
            self.record("labelsRemoved", mid, list(remove))

    # the API

    def users(self):
        return self

    def getProfile(self, **k):  # noqa: N802
        return _Call(lambda **_: {"historyId": str(self.now)}, k)

    def labels(self):
        return SimpleNamespace(list=lambda **k: _Call(lambda **_: {"labels": LABELS}, k))

    def messages(self):
        return SimpleNamespace(
            list=lambda **k: _Call(self._list, k), get=lambda **k: _Call(self._get, k)
        )

    def history(self):
        return SimpleNamespace(list=lambda **k: _Call(self._history, k))

    def _list(self, **k):
        self.calls.append(("list", k))
        if self.on_list:
            hook, self.on_list = self.on_list, None
            hook()
        wanted = set(k.get("labelIds") or [])
        ids = [i for i, m in self.messages_by_id.items() if wanted <= set(m["labelIds"])]
        at = int(k.get("pageToken") or 0)
        out = {"messages": [{"id": i} for i in ids[at : at + self.page]]}
        if at + self.page < len(ids):
            out["nextPageToken"] = str(at + self.page)
        return out

    def _get(self, **k):
        self.calls.append(("get", k))
        if k["id"] not in self.messages_by_id:
            raise Gone()
        return self.messages_by_id[k["id"]]

    def _history(self, **k):
        self.calls.append(("history", k))
        start = int(k["startHistoryId"])
        if start < self.oldest:
            raise Gone()
        rows = [entry for at, entry in self.log if at > start]
        at = int(k.get("pageToken") or 0)
        out = {"history": rows[at : at + self.page], "historyId": str(self.now)}
        if at + self.page < len(rows):
            out["nextPageToken"] = str(at + self.page)
        return out


@pytest.fixture
def ctx():
    return CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")


@pytest.fixture
def box(monkeypatch):
    mailbox = Mailbox()
    mailbox.metadata = dict(ALL)

    def service(_session, _ctx):
        return mailbox, SimpleNamespace(
            connection_metadata=mailbox.metadata, provider_email="me+x@home.example"
        )

    monkeypatch.setattr(changes, "gmail_service_and_connection", service)
    monkeypatch.setattr(read, "gmail_service_and_connection", service)
    return mailbox


def look(ctx, **args):
    return changes.list_changes(changes.ListChangesInput(**args), ctx, None)


def ids(out):
    return [m["id"] for m in out["messages"]]


def everything(ctx, **args):
    pages = [look(ctx, **args)]
    while pages[-1]["next_page_token"]:
        pages.append(look(ctx, **args, page_token=pages[-1]["next_page_token"]))
    return pages


def test_a_mail_that_arrives_between_the_two_first_calls_is_not_missed(ctx, box):
    box.add("old")
    box.on_list = lambda: box.add("between")
    # Listed now or with the next look: never in neither.
    first = look(ctx, lookback_days=14)
    second = look(ctx, cursor=first["cursor"])
    assert "between" in ids(second)
    assert box.calls[0][1]["q"] == "newer_than:14d"


def test_without_a_lookback_only_what_comes_from_now_on(ctx, box):
    box.add("old")
    first = look(ctx)
    assert ids(first) == [] and not first["reset"] and first["cursor"]
    box.add("new")
    assert ids(look(ctx, cursor=first["cursor"])) == ["new"]


def test_changes_since_a_cursor_and_the_next_cursor(ctx, box):
    start = look(ctx)["cursor"]
    box.add(
        "a", From="=?utf-8?b?2LPYp9ix2Kc=?= <sara@x.example>", labels=("INBOX", "CATEGORY_UPDATES")
    )
    box.add("b", labels=("SENT",))
    box.add(
        "news", labels=("INBOX", "CATEGORY_PROMOTIONS"), List_Unsubscribe="<mailto:x@y.example>"
    )
    box.add("away", Auto_Submitted="auto-replied")
    box.add("inv", parts=[{"mimeType": "text/calendar", "filename": "", "body": {"data": "eA"}}])
    for label in ("SPAM", "TRASH", "DRAFT", "CHAT"):
        box.add(label, labels=(label,))
    out = look(ctx, cursor=start)
    assert ids(out) == ["a", "b", "news", "away", "inv"] and out["next_page_token"] is None
    a, b, news, away, inv = out["messages"]
    assert a == {
        "id": "a",
        "thread_id": "t-a",
        "at": 1766500000,
        "direction": "in",
        "from": "سارا <sara@x.example>",
        "to": "me@home.example",
        "subject": "Appointment",
        "snippet": "Your visit is confirmed",
        "category": "updates",
        "bulk": False,
        "auto": False,
        "has_invite": False,
        "link": "https://mail.google.com/mail/?authuser=me%2Bx%40home.example#all/a",
    }
    assert b["direction"] == "out" and b["category"] == "personal"
    assert news["bulk"] and news["category"] == "promotions" and away["auto"] and inv["has_invite"]
    assert ids(look(ctx, cursor=out["cursor"])) == []
    box.delete("a")
    after = look(ctx, cursor=out["cursor"])
    assert ids(after) == [] and after["removed"] == ["a"]


def test_the_body_is_never_asked_for(ctx, box):
    box.add("a")
    look(ctx, lookback_days=3)
    [get] = [k for name, k in box.calls if name == "get"]
    assert "body" not in get["fields"] and "data" not in get["fields"]


def test_every_page_belongs_to_one_look(ctx, box):
    box.page = 2
    for i in range(5):
        box.add(f"m{i}")
    pages = everything(ctx, lookback_days=14)
    assert [i for p in pages for i in ids(p)] == [f"m{i}" for i in range(5)]
    assert len({p["cursor"] for p in pages}) == 1
    box.add("later")
    start = pages[-1]["cursor"]
    for i in range(4):
        box.add(f"n{i}")
    pages = everything(ctx, cursor=start)
    assert [i for p in pages for i in ids(p)] == ["later", "n0", "n1", "n2", "n3"]
    assert ids(look(ctx, cursor=pages[-1]["cursor"])) == []


def test_history_that_is_gone_says_reset_and_returns_nothing(ctx, box):
    start = look(ctx)["cursor"]
    box.add("a")
    box.oldest = 10_000
    out = look(ctx, cursor=start)
    assert out["reset"] and out["messages"] == [] and out["cursor"] is None
    assert look(ctx, cursor="not a cursor")["reset"]


def test_unshared_mail_is_never_listed_also_not_as_removed(ctx, box):
    box.metadata = {}
    box.add("shared", labels=("INBOX", "L1"))
    box.add("private")
    first = look(ctx, lookback_days=14)
    assert ids(first) == ["shared"] and first["can_see_sent"] is False
    box.add("private2")
    box.delete("private")
    box.relabel("shared", remove=["L1"])
    out = look(ctx, cursor=first["cursor"])
    assert ids(out) == [] and out["removed"] == ["shared"]
    assert "private" not in json.dumps(out)


def test_a_mail_put_in_the_trash_is_removed_and_one_taken_out_is_new(ctx, box):
    box.add("a")
    start = look(ctx)["cursor"]
    box.relabel("a", add=["TRASH"])
    out = look(ctx, cursor=start)
    assert out["removed"] == ["a"] and ids(out) == []
    box.relabel("a", remove=["TRASH"])
    assert ids(look(ctx, cursor=out["cursor"])) == ["a"]


def test_a_label_added_later_makes_the_mail_new(ctx, box):
    box.metadata = {}
    box.add("a")
    start = look(ctx)["cursor"]
    box.relabel("a", add=["L2"])
    assert ids(look(ctx, cursor=start)) == []
    box.relabel("a", add=["L1"])
    assert ids(look(ctx, cursor=start)) == ["a"]


def test_changing_the_sharing_setting_resets_the_cursor(ctx, box):
    start = look(ctx)
    assert start["can_see_sent"] is True
    box.metadata = {"gmail_sharing": {"mode": "labels", "labels": ["Projects"]}}
    out = look(ctx, cursor=start["cursor"])
    assert out["reset"] and out["cursor"] is None


def test_a_missing_shared_label_is_said_not_raised(ctx, box):
    box.metadata = {"gmail_sharing": {"mode": "labels", "labels": ["Nowhere"]}}
    out = look(ctx, lookback_days=14)
    assert out["problem"] == "label_not_found" and out["messages"] == [] and out["cursor"] is None


def test_several_shared_labels_are_all_looked_through(ctx, box):
    box.metadata = {"gmail_sharing": {"mode": "labels", "labels": ["agent-access", "Projects"]}}
    box.add("one", labels=("L1",))
    box.add("two", labels=("L2",))
    pages = everything(ctx, lookback_days=14)
    assert sorted({i for p in pages for i in ids(p)}) == ["one", "two"]


def _calendar_part(text, filename="", attached=False, mime="text/calendar"):
    data = base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")
    body = {"attachmentId": "att"} if attached else {"data": data}
    return {"mimeType": mime, "filename": filename, "body": body}, data


@pytest.mark.parametrize(
    "filename,attached,mime",
    [("", False, "text/calendar"), ("invite.ics", True, "application/ics")],
)
def test_an_invitation_comes_with_the_mail_with_and_without_a_file_name(
    ctx, box, filename, attached, mime
):
    ics = "BEGIN:VCALENDAR\nSUMMARY:ویزیت\nEND:VCALENDAR"
    part, data = _calendar_part(ics, filename, attached, mime)
    box.add("m", parts=[{"mimeType": "multipart/alternative", "parts": [part]}])
    messages = box.messages
    fetch = SimpleNamespace(get=lambda **k: _Call(lambda **_: {"data": data}, k))
    box.messages = lambda: SimpleNamespace(**vars(messages()), attachments=lambda: fetch)
    out = read.get_message(read.GetMessageInput(message_id="m"), ctx, None)
    assert out["invite"] == ics
    box.add("plain")
    assert read.get_message(read.GetMessageInput(message_id="plain"), ctx, None)["invite"] is None
    big, _ = _calendar_part("x" * 70_000)
    box.add("big", parts=[big])
    assert read.get_message(read.GetMessageInput(message_id="big"), ctx, None)["invite"] is None


def test_an_unshared_mail_has_no_invitation_either(ctx, box):
    box.metadata = {}
    box.add("m", parts=[_calendar_part("BEGIN:VCALENDAR")[0]])
    with pytest.raises(ToolError):
        read.get_message(read.GetMessageInput(message_id="m"), ctx, None)


def test_the_audit_record_holds_no_cursor():
    text = summarize_input(
        "google_gmail_list_changes",
        {"cursor": "secret-cursor", "page_token": "secret-page", "lookback_days": 14},
    )
    assert text == "lookback_days=14"
