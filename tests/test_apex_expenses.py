"""Tests for the Apex expense tools, staged files and the one-time upload route."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from gateway.audit.log import summarize_input
from gateway.config import Settings
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import expenses
from gateway.providers.base import CallContext, RiskLevel, RiskTier
from gateway.providers.registry import ToolError, ToolRegistry
from gateway.storage import staged_files


def _settings() -> Settings:
    return Settings(
        database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
        base_url="http://gw.local",
        google_client_id="cid",
        google_client_secret="secret",
        apex_base_url="http://apex.local",
        token_encryption_key="x" * 43 + "=",
        gateway_shared_secret="shared-secret-value",
        trusted_open_webui_origin="https://openwebui.internal",
        session_secret="sess",
    )


def _ctx() -> CallContext:
    return CallContext(
        user_id=uuid.uuid4(),
        external_user_id="u",
        request_id="r",
        clerk_subject="user_clerk",
        oauth_client_id="client-1",
    )


@pytest.fixture
def captured(monkeypatch):
    calls: list[dict] = []

    def fake_call(settings, creds, method, path, *, params=None, json=None):
        calls.append(
            {"kind": "json", "method": method, "path": path, "params": params, "json": json}
        )
        return {"id": "exp/1"} if method == "POST" else [{"id": "c1"}]

    def fake_upload(settings, creds, path, *, filename, mime_type, data):
        calls.append({"kind": "upload", "path": path, "filename": filename, "data": data})
        return {"ok": True}

    monkeypatch.setattr(expenses, "get_settings", _settings)
    monkeypatch.setattr(expenses, "apex_call", fake_call)
    monkeypatch.setattr(expenses, "apex_upload", fake_upload)

    def fake_creds(settings, ctx, *, scopes, workspace_id, capability):
        calls.append({"kind": "creds", "workspace_id": workspace_id, "capability": capability})
        return apex_client.ApexCredentials("tok", {"X-Workspace-Id": workspace_id})

    monkeypatch.setattr(
        expenses, "apex_user_credentials", lambda *a, **k: apex_client.ApexCredentials("tok")
    )
    monkeypatch.setattr(expenses, "apex_credentials", fake_creds)
    return calls


def _api(captured):
    """Calls that reached Apex, without the credential checks."""
    return [c for c in captured if c["kind"] != "creds"]


def test_tools_registered_with_expected_tiers():
    registry = ToolRegistry()
    expenses.register(registry)
    specs = {s.name: s for s in registry._specs}
    assert set(specs) == {
        "apex_list_expense_categories",
        "apex_create_expense",
        "apex_upload_expense_receipt",
    }
    assert specs["apex_list_expense_categories"].risk is RiskLevel.READ
    assert specs["apex_create_expense"].default_tier is RiskTier.LOW
    assert specs["apex_upload_expense_receipt"].default_tier is RiskTier.LOW


def test_list_categories_passes_kind(captured):
    expenses.list_categories(expenses.ListExpenseCategoriesInput(kind="business"), _ctx(), None)
    assert captured[0]["path"] == "/api/expense-categories"
    assert captured[0]["params"] == {"kind": "business"}


def test_create_expense_builds_body_and_stable_external_ref(captured):
    ctx = _ctx()
    args = expenses.CreateExpenseInput(
        merchant="Home Depot", amount=42.5, date="2026-11-20", category_id="c1", workspace_id="w1"
    )
    expenses.create_expense(args, ctx, None)
    expenses.create_expense(args, ctx, None)
    calls = _api(captured)
    first, second = calls[0]["json"], calls[1]["json"]
    assert calls[0]["path"] == "/api/expense-inbox"
    assert first["merchant"] == "Home Depot" and first["categoryId"] == "c1"
    assert first["workspaceId"] == "w1" and first["externalRef"] == second["externalRef"]


def test_create_expense_passes_business_share_and_gst_only_when_given(captured):
    base = {"merchant": "Home Depot", "amount": 10, "date": "2026-11-20", "workspace_id": "w1"}
    expenses.create_expense(expenses.CreateExpenseInput(**base), _ctx(), None)
    expenses.create_expense(
        expenses.CreateExpenseInput(**base, business_share_percent=60, gst_percent=0),
        _ctx(),
        None,
    )
    plain, custom = (c["json"] for c in _api(captured))
    assert "businessSharePercent" not in plain and "gstPercent" not in plain
    assert custom["businessSharePercent"] == 60 and custom["gstPercent"] == 0


def test_create_expense_from_receipt_alone_omits_scannable_fields(monkeypatch, captured):
    monkeypatch.setattr(
        expenses,
        "take",
        lambda *_: staged_files.StagedContent("r.pdf", "application/pdf", b"x", "s"),
    )
    expenses.create_expense(
        expenses.CreateExpenseInput(receipt_file_ref="ref", workspace_id="w1"), _ctx(), None
    )
    calls = _api(captured)
    assert set(calls[0]["json"]) == {"externalRef", "workspaceId", "fileSha256"}
    assert calls[1]["kind"] == "upload"


def test_create_expense_without_receipt_requires_details():
    with pytest.raises(ValueError):
        expenses.CreateExpenseInput(merchant="x", workspace_id="w1")


def test_create_expense_validates_workspace_for_receipt_review(captured):
    args = expenses.CreateExpenseInput(
        merchant="HD", amount=5, date="2026-11-20", workspace_id="w1"
    )
    expenses.create_expense(args, _ctx(), None)
    assert captured[0] == {"kind": "creds", "workspace_id": "w1", "capability": "receiptReview"}
    assert _api(captured)[0]["json"]["workspaceId"] == "w1"


def test_also_workspaces_are_validated_and_sent(captured):
    args = expenses.CreateExpenseInput(
        merchant="HD",
        amount=5,
        date="2026-11-20",
        workspace_id="rent",
        also_workspace_ids=["biz", "rent", "biz"],
    )
    expenses.create_expense(args, _ctx(), None)
    creds = [c["workspace_id"] for c in captured if c["kind"] == "creds"]
    assert creds == ["rent", "biz"]
    assert _api(captured)[0]["json"]["suggestedWorkspaceIds"] == ["biz"]


def test_workspace_id_is_mandatory():
    with pytest.raises(ValueError):
        expenses.CreateExpenseInput(merchant="HD", amount=5, date="2026-11-20")
    with pytest.raises(ValueError):
        expenses.CreateExpenseInput(merchant="HD", amount=5, date="2026-11-20", workspace_id="")
    with pytest.raises(ValueError):
        expenses.UploadExpenseReceiptInput(expense_id="e1")


def test_unknown_workspace_is_rejected_before_calling_apex(monkeypatch, captured):
    def deny(*a, **k):
        raise ToolError("invalid_input", "workspace_id is not one of your Apex workspaces")

    monkeypatch.setattr(expenses, "apex_credentials", deny)
    args = expenses.CreateExpenseInput(
        merchant="HD", amount=5, date="2026-11-20", workspace_id="nope"
    )
    with pytest.raises(ToolError):
        expenses.create_expense(args, _ctx(), None)
    assert captured == []


def test_create_expense_rejects_bad_input():
    base = {"merchant": "x", "amount": 1, "date": "2026-11-20", "workspace_id": "w"}
    with pytest.raises(ValueError):
        expenses.CreateExpenseInput(**base, business_share_percent=101)
    with pytest.raises(ValueError):
        expenses.CreateExpenseInput(**base, gst_percent=-1)
    with pytest.raises(ValueError):
        expenses.CreateExpenseInput(merchant="x", amount=0, date="2026-11-20", workspace_id="w")
    with pytest.raises(ValueError):
        expenses.CreateExpenseInput(merchant="x", amount=1, date="20/11/2026", workspace_id="w")


def test_create_expense_with_file_ref_uploads_receipt(monkeypatch, captured):
    staged = staged_files.StagedContent("r.pdf", "application/pdf", b"%PDF", "sha")
    monkeypatch.setattr(expenses, "take", lambda _s, _u, ref: staged)
    args = expenses.CreateExpenseInput(
        merchant="HD", amount=5, date="2026-11-20", receipt_file_ref="ref", workspace_id="w1"
    )
    out = expenses.create_expense(args, _ctx(), None)
    assert out["receipt_uploaded"] is True
    upload = _api(captured)[1]
    assert upload["path"] == (
        "/api/expense-inbox/exp%2F1/receipt?workspaceId=w1&discardIfDuplicate=true"
    )
    assert upload["data"] == b"%PDF"


def test_create_expense_reports_receipt_failure_without_losing_expense(monkeypatch, captured):
    monkeypatch.setattr(
        expenses,
        "take",
        lambda *_: staged_files.StagedContent("r.pdf", "application/pdf", b"x", "s"),
    )

    def boom(*a, **k):
        raise ToolError("provider_error", "nope")

    monkeypatch.setattr(expenses, "apex_upload", boom)
    args = expenses.CreateExpenseInput(
        merchant="HD", amount=5, date="2026-11-20", receipt_file_ref="ref", workspace_id="w1"
    )
    out = expenses.create_expense(args, _ctx(), None)
    assert out["id"] == "exp/1" and out["receipt_uploaded"] is False
    assert out["receipt_error"] == "provider_error"


def test_upload_with_file_ref_sends_workspace(monkeypatch, captured):
    staged = staged_files.StagedContent("r.pdf", "application/pdf", b"%PDF", "sha")
    monkeypatch.setattr(expenses, "take", lambda _s, _u, ref: staged)
    args = expenses.UploadExpenseReceiptInput(expense_id="e1", workspace_id="w1", file_ref="ref")
    expenses.upload_receipt(args, _ctx(), None)
    assert _api(captured)[0]["path"] == "/api/expense-inbox/e1/receipt?workspaceId=w1"


def test_audit_summaries_drop_free_text():
    out = summarize_input(
        "apex_create_expense", {"category_id": "c1", "merchant": "Secret", "amount": 9}
    )
    assert "c1" in out and "Secret" not in out and "9" not in out
    assert "e1" in summarize_input("apex_upload_expense_receipt", {"expense_id": "e1"})


# --- staged files -------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, row=None):
        self.row, self.deleted = row, False

    def scalars(self, _stmt):
        return SimpleNamespace(first=lambda: self.row)

    def delete(self, _row):
        self.deleted = True

    def flush(self):
        pass


@pytest.fixture
def cipher(monkeypatch):
    monkeypatch.setattr(
        staged_files,
        "get_cipher",
        lambda: SimpleNamespace(encrypt=lambda s: s.encode(), decrypt=lambda b: b.decode()),
    )


def _row(user_id, expires_in=timedelta(minutes=5)):
    import base64

    return SimpleNamespace(
        user_id=user_id,
        filename="a.pdf",
        mime_type="application/pdf",
        sha256="s",
        content=base64.b64encode(b"data").decode().encode(),
        expires_at=datetime.now(UTC) + expires_in,
    )


def test_take_returns_and_deletes_for_owner(cipher):
    uid = uuid.uuid4()
    session = _FakeSession(_row(uid))
    out = staged_files.take(session, uid, str(uuid.uuid4()))
    assert out.data == b"data" and session.deleted


def test_take_rejects_foreign_expired_and_malformed(cipher):
    uid = uuid.uuid4()
    for session, ref in (
        (_FakeSession(_row(uuid.uuid4())), str(uuid.uuid4())),
        (_FakeSession(_row(uid, timedelta(minutes=-1))), str(uuid.uuid4())),
        (_FakeSession(None), str(uuid.uuid4())),
        (_FakeSession(_row(uid)), "not-a-uuid"),
    ):
        with pytest.raises(ToolError) as e:
            staged_files.take(session, uid, ref)
        assert e.value.error_code == "not_found"
        assert not session.deleted


def test_stage_rejects_oversize():
    with pytest.raises(ToolError) as e:
        staged_files.stage(
            None,
            uuid.uuid4(),
            filename="a",
            mime_type="x",
            data=b"0" * (staged_files.MAX_FILE_BYTES + 1),
            source="t",
        )
    assert e.value.error_code == "too_large"


def test_apex_user_credentials_mints_without_workspace(monkeypatch):
    seen = {}
    monkeypatch.setattr(apex_client, "user_workspaces", lambda *a: [{"id": "w"}])
    monkeypatch.setattr(
        apex_client, "_mint", lambda s, sub, cid, scopes, wid: seen.update(wid=wid) or ("t", "j")
    )
    creds = apex_client.apex_user_credentials(_settings(), _ctx(), scopes=["apex:expenses.read"])
    assert seen["wid"] is None and creds.headers == {}


# --- inline receipts (base64Content) ---------------------------------------------------

import base64  # noqa: E402


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _no_staged(monkeypatch):
    def fail(*_a):
        raise AssertionError("file_ref must not be consulted")

    monkeypatch.setattr(expenses, "take", fail)


def test_create_expense_inline_pdf_uploads_receipt(monkeypatch, captured):
    _no_staged(monkeypatch)
    args = expenses.CreateExpenseInput(
        workspace_id="w1",
        base64Content=_b64(b"%PDF-1.4 hi"),
        contentMimeType="application/pdf",
        fileName="r.pdf",
    )  # details may be omitted: Apex scans the receipt
    out = expenses.create_expense(args, _ctx(), None)
    assert out["receipt_uploaded"] is True
    upload = _api(captured)[1]
    assert upload["path"] == (
        "/api/expense-inbox/exp%2F1/receipt?workspaceId=w1&discardIfDuplicate=true"
    )
    assert upload["data"] == b"%PDF-1.4 hi" and upload["filename"] == "r.pdf"


def test_upload_receipt_inline_pdf(monkeypatch, captured):
    _no_staged(monkeypatch)
    args = expenses.UploadExpenseReceiptInput(
        expense_id="e1",
        workspace_id="w1",
        base64Content=_b64(b"%PDF-1.4"),
        contentMimeType="application/pdf",
    )
    assert expenses.upload_receipt(args, _ctx(), None) == {"ok": True}
    up = _api(captured)[0]
    assert up["path"] == "/api/expense-inbox/e1/receipt?workspaceId=w1"
    assert up["data"] == b"%PDF-1.4" and up["filename"] == "receipt"


def test_inline_file_ref_takes_precedence(monkeypatch, captured):
    staged = staged_files.StagedContent("s.pdf", "application/pdf", b"STAGED", "sha")
    monkeypatch.setattr(expenses, "take", lambda *_: staged)
    args = expenses.UploadExpenseReceiptInput(
        expense_id="e1",
        workspace_id="w1",
        file_ref="ref",
        base64Content=_b64(b"inline"),
        contentMimeType="application/pdf",
    )
    expenses.upload_receipt(args, _ctx(), None)
    assert _api(captured)[0]["data"] == b"STAGED"


def test_inline_requires_mime_type_and_rejects_bad_one():
    with pytest.raises(ValueError):
        expenses.UploadExpenseReceiptInput(
            expense_id="e1", workspace_id="w1", base64Content=_b64(b"x")
        )
    for model, extra in (
        (expenses.UploadExpenseReceiptInput, {"expense_id": "e1"}),
        (expenses.CreateExpenseInput, {}),
    ):
        with pytest.raises(ValueError):
            model(workspace_id="w1", base64Content=_b64(b"x"), contentMimeType="text/html", **extra)
    with pytest.raises(ToolError) as err:  # handler-level guard too
        expenses.decode_inline_receipt(_b64(b"x"), "text/html", None)
    assert err.value.error_code == "invalid_input"


@pytest.mark.parametrize("which", ["create", "upload"])
def test_inline_oversize_rejected_before_calling_apex(captured, which):
    big = _b64(b"0" * (staged_files.MAX_FILE_BYTES + 1))
    common = {"workspace_id": "w1", "base64Content": big, "contentMimeType": "image/png"}
    with pytest.raises(ToolError) as err:
        if which == "create":
            expenses.create_expense(expenses.CreateExpenseInput(**common), _ctx(), None)
        else:
            args = expenses.UploadExpenseReceiptInput(expense_id="e1", **common)
            expenses.upload_receipt(args, _ctx(), None)
    assert err.value.error_code == "too_large"
    assert _api(captured) == []  # no expense booked


def test_inline_exactly_10mb_is_accepted(captured):
    args = expenses.UploadExpenseReceiptInput(
        expense_id="e1",
        workspace_id="w1",
        base64Content=_b64(b"0" * staged_files.MAX_FILE_BYTES),
        contentMimeType="image/jpeg",
    )
    expenses.upload_receipt(args, _ctx(), None)
    assert len(_api(captured)[0]["data"]) == staged_files.MAX_FILE_BYTES


@pytest.mark.parametrize("bad", ["not base64!!", "/Users/me/receipt.pdf", "A", "  "])
def test_inline_invalid_base64_rejected(captured, bad):
    args = expenses.CreateExpenseInput(
        workspace_id="w1", base64Content=bad, contentMimeType="application/pdf"
    )
    with pytest.raises(ToolError) as err:
        expenses.create_expense(args, _ctx(), None)
    assert err.value.error_code == "invalid_input" and "base64" in str(err.value)
    assert _api(captured) == []


def test_descriptions_start_with_file_references_sentence():
    registry = ToolRegistry()
    expenses.register(registry)
    for name in ("apex_create_expense", "apex_upload_expense_receipt"):
        spec = {x.name: x for x in registry._specs}[name]
        assert spec.description.startswith(
            "FILE REFERENCES: to upload a file you can read here, don't type its base64; set "
            "base64Content to a file reference, sha256:<64 lowercase hex>:<its absolute path>. "
            "The app fills in the file's content when the call runs."
        )


def test_upload_requires_a_file():
    with pytest.raises(ValueError):
        expenses.UploadExpenseReceiptInput(expense_id="e1", workspace_id="w1")


@pytest.mark.parametrize(
    "encode",
    [
        lambda d: "data:application/pdf;base64," + base64.b64encode(d).decode(),
        lambda d: "\n".join(base64.encodebytes(d).decode().split()),  # line-wrapped
        lambda d: base64.urlsafe_b64encode(d).decode().rstrip("="),  # url-safe, unpadded
    ],
)
def test_inline_accepts_common_base64_variants(captured, encode):
    data = bytes(range(256)) * 3  # exercises + / and padding
    args = expenses.UploadExpenseReceiptInput(
        expense_id="e1",
        workspace_id="w1",
        base64Content=encode(data),
        contentMimeType="application/pdf",
    )
    expenses.upload_receipt(args, _ctx(), None)
    assert _api(captured)[0]["data"] == data


@pytest.mark.parametrize("which", ["create", "upload"])
def test_unfilled_file_reference_gets_a_clear_error(captured, which):
    ref = "sha256:" + "ab" * 32 + ":/Users/me/Downloads/receipt.pdf"
    common = {"workspace_id": "w1", "base64Content": ref, "contentMimeType": "application/pdf"}
    with pytest.raises(ToolError) as err:
        if which == "create":
            expenses.create_expense(expenses.CreateExpenseInput(**common), _ctx(), None)
        else:
            args = expenses.UploadExpenseReceiptInput(expense_id="e1", **common)
            expenses.upload_receipt(args, _ctx(), None)
    assert err.value.error_code == "invalid_input"
    assert "file reference" in str(err.value) and "no file was sent" in str(err.value)
    assert _api(captured) == []  # no expense booked without its receipt


def test_expense_tools_point_large_files_to_the_two_step_upload():
    registry = ToolRegistry()
    expenses.register(registry)
    by_name = {spec.name: spec.description for spec in registry._specs}
    assert "apex_create_receipt_upload" in by_name["apex_upload_expense_receipt"]
    assert "upload_url" not in "".join(by_name.values())


# --- duplicates -------------------------------------------------------------------------


def test_create_expense_sends_the_receipt_hash(monkeypatch, captured):
    staged = staged_files.StagedContent("r.pdf", "application/pdf", b"%PDF", "f" * 64)
    monkeypatch.setattr(expenses, "take", lambda *_: staged)
    args = expenses.CreateExpenseInput(workspace_id="w1", receipt_file_ref="ref")
    expenses.create_expense(args, _ctx(), None)
    assert _api(captured)[0]["json"]["fileSha256"] == "f" * 64


def test_create_expense_without_receipt_sends_no_hash(captured):
    args = expenses.CreateExpenseInput(
        merchant="HD", amount=5, date="2026-11-20", workspace_id="w1"
    )
    expenses.create_expense(args, _ctx(), None)
    assert "fileSha256" not in _api(captured)[0]["json"]


def test_duplicate_found_by_the_scan_is_reported_not_swallowed(monkeypatch, captured):
    staged = staged_files.StagedContent("r.pdf", "application/pdf", b"%PDF", "s")
    monkeypatch.setattr(expenses, "take", lambda *_: staged)

    def duplicate(*a, **k):
        raise ToolError("duplicate", "Duplicate expense, not created: ...")

    monkeypatch.setattr(expenses, "apex_upload", duplicate)
    args = expenses.CreateExpenseInput(workspace_id="w1", receipt_file_ref="ref")
    with pytest.raises(ToolError) as err:
        expenses.create_expense(args, _ctx(), None)
    assert err.value.error_code == "duplicate"


def test_apex_duplicate_body_maps_to_duplicate_code():
    import httpx

    body = {
        "statusCode": 409,
        "error": "duplicate_expense",
        "message": "Duplicate expense, not created: the same amount, date and merchant "
        "already exist as transaction tx-7 (Costco, 45.10, 2026-11-20).",
        "duplicateOf": {"kind": "transaction", "id": "tx-7"},
    }
    response = httpx.Response(409, json=body, request=httpx.Request("POST", "http://a/x"))
    with pytest.raises(ToolError) as err:
        apex_client._raise_for_apex_status(response)
    assert err.value.error_code == "duplicate"
    assert str(err.value).startswith("Duplicate expense, not created")
    assert "tx-7" in str(err.value)


def test_other_conflicts_keep_the_generic_code():
    import httpx

    body = {"statusCode": 409, "message": "This item has already been reviewed."}
    response = httpx.Response(409, json=body, request=httpx.Request("POST", "http://a/x"))
    with pytest.raises(ToolError) as err:
        apex_client._raise_for_apex_status(response)
    assert err.value.error_code == "provider_error"


def test_descriptions_explain_duplicates():
    registry = ToolRegistry()
    expenses.register(registry)
    specs = {x.name: x for x in registry._specs}
    for name in ("apex_create_expense", "apex_upload_expense_receipt"):
        assert "error duplicate" in specs[name].description
