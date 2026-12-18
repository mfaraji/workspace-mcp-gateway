"""Two-step receipt upload: create URL -> PUT /uploads/<id> -> complete (no DB needed)."""

from __future__ import annotations

import hashlib
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gateway.api import uploads as uploads_api
from gateway.config import Settings
from gateway.providers.apex import client as apex_client
from gateway.providers.apex import expenses, receipt_uploads
from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError

PDF = b"%PDF-1.4 receipt bytes"
SHA = hashlib.sha256(PDF).hexdigest()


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


class _Result:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class FakeDB:
    """One-row stand-in for the session (the tests only ever hold one upload)."""

    def __init__(self):
        self.row = None

    def add(self, row):
        self.row = row

    def flush(self):
        pass

    def scalars(self, _stmt):
        return _Result(self.row)

    def get(self, _model, _id):
        return self.row

    def execute(self, stmt):
        if "DELETE" in str(stmt).upper() and "expires_at" not in str(stmt):
            self.row = None

    def delete(self, row):
        self.row = None


@pytest.fixture
def env(monkeypatch):
    db = FakeDB()
    cipher = SimpleNamespace(encrypt=lambda s: s.encode(), decrypt=lambda b: b.decode())
    uploaded: list[dict] = []

    @contextmanager
    def fake_scope():
        yield db

    def fake_upload(settings, creds, path, *, filename, mime_type, data):
        uploaded.append({"path": path, "filename": filename, "mime": mime_type, "data": data})
        return {"ok": True}

    monkeypatch.setattr(uploads_api, "session_scope", fake_scope)
    monkeypatch.setattr(uploads_api, "get_settings", _settings)
    monkeypatch.setattr(uploads_api, "get_cipher", lambda: cipher)
    monkeypatch.setattr(receipt_uploads, "get_settings", _settings)
    monkeypatch.setattr(receipt_uploads, "get_cipher", lambda: cipher)
    monkeypatch.setattr(expenses, "get_settings", _settings)
    monkeypatch.setattr(expenses, "apex_upload", fake_upload)
    monkeypatch.setattr(
        expenses,
        "apex_credentials",
        lambda settings, ctx, *, scopes, workspace_id, capability: apex_client.ApexCredentials(
            "tok"
        ),
    )
    # purge_expired issues a DELETE ... WHERE expires_at; the fake ignores it.
    monkeypatch.setattr(receipt_uploads, "purge_expired", lambda session: None)
    app = FastAPI()
    app.include_router(uploads_api.router)
    return SimpleNamespace(db=db, uploaded=uploaded, client=TestClient(app), cipher=cipher)


def _ctx(user_id=None) -> CallContext:
    return CallContext(
        user_id=user_id or uuid.uuid4(),
        external_user_id="u",
        request_id="r",
        clerk_subject="user_clerk",
        oauth_client_id="client-1",
    )


def _create(env, ctx, **over):
    args = receipt_uploads.CreateReceiptUploadInput(
        workspace_id="w1",
        expense_id="exp/1",
        fileName="r.pdf",
        contentMimeType="application/pdf",
        size_bytes=len(PDF),
        sha256=SHA,
        **over,
    )
    return receipt_uploads.create_upload(args, ctx, env.db)


def _path(out) -> str:
    return out["upload_url"].removeprefix("http://gw.local")


def _put(env, out, data=PDF, ctype="application/pdf"):
    return env.client.put(_path(out), content=data, headers={"Content-Type": ctype})


def test_happy_path_attaches_like_the_inline_tool(env):
    ctx = _ctx()
    out = _create(env, ctx)
    assert out["method"] == "PUT" and out["headers"] == {"Content-Type": "application/pdf"}
    assert out["upload_url"].startswith(f"http://gw.local/uploads/{out['upload_id']}?sig=")
    assert "curl" in out["example"]

    assert _put(env, out).status_code == 200
    result = receipt_uploads.complete_upload(
        receipt_uploads.CompleteReceiptUploadInput(upload_id=out["upload_id"]), ctx, env.db
    )
    assert result == {"ok": True}
    sent = env.uploaded[0]
    assert sent["data"] == PDF and sent["filename"] == "r.pdf"
    assert "/api/expense-inbox/exp%2F1/receipt?workspaceId=w1" in sent["path"]
    assert env.db.row is None  # single use


def test_expired_signature_is_refused(env, monkeypatch):
    out = _create(env, _ctx())
    monkeypatch.setattr(receipt_uploads, "UPLOAD_TTL", timedelta(seconds=-1))
    assert _put(env, out).status_code == 403  # signature past its max age


def test_expired_row_is_refused_at_put_and_complete(env):
    ctx = _ctx()
    out = _create(env, ctx)
    env.db.row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    assert _put(env, out).status_code == 404
    with pytest.raises(ToolError) as e:
        receipt_uploads.complete_upload(
            receipt_uploads.CompleteReceiptUploadInput(upload_id=out["upload_id"]), ctx, env.db
        )
    assert e.value.error_code == "not_found"


def test_reused_url_is_refused(env):
    out = _create(env, _ctx())
    assert _put(env, out).status_code == 200
    again = _put(env, out)
    assert again.status_code == 409 and again.json()["error"] == "already_used"


def test_hash_mismatch_is_refused_and_spends_the_upload(env):
    ctx = _ctx()
    out = _create(env, ctx)
    bad = b"%PDF-1.4 receipt BYTES"  # same length, different content
    assert len(bad) == len(PDF)
    r = _put(env, out, bad)
    assert r.status_code == 400 and r.json()["error"] == "hash_mismatch"
    assert env.db.row is None
    with pytest.raises(ToolError) as e:
        receipt_uploads.complete_upload(
            receipt_uploads.CompleteReceiptUploadInput(upload_id=out["upload_id"]), ctx, env.db
        )
    assert e.value.error_code == "not_found"


def test_wrong_content_type_is_refused_without_spending_the_upload(env):
    out = _create(env, _ctx())
    assert _put(env, out, ctype="image/png").status_code == 415
    assert _put(env, out).status_code == 200


def test_oversize_and_wrong_size_are_refused(env):
    with pytest.raises(ValidationError):
        receipt_uploads.CreateReceiptUploadInput(
            workspace_id="w1",
            expense_id="e",
            fileName="r.pdf",
            contentMimeType="application/pdf",
            size_bytes=10 * 1024 * 1024 + 1,
            sha256=SHA,
        )
    out = _create(env, _ctx())
    assert _put(env, out, PDF + b"extra").status_code in (400, 413)
    assert env.db.row is None or env.db.row.status != "uploaded"


def test_tampered_or_foreign_signature_is_refused(env):
    out = _create(env, _ctx())
    forged = _path(out).split("sig=")[0] + "sig=" + "x" * 20
    assert env.client.put(forged, content=PDF).status_code == 403
    other = _create(env, _ctx())
    swapped = _path(out).split("sig=")[0] + "sig=" + other["upload_url"].split("sig=")[1]
    assert env.client.put(swapped, content=PDF).status_code == 403


def test_other_user_cannot_complete_and_unknown_workspace_cannot_create(env, monkeypatch):
    out = _create(env, _ctx())
    assert _put(env, out).status_code == 200
    with pytest.raises(ToolError) as e:
        receipt_uploads.complete_upload(
            receipt_uploads.CompleteReceiptUploadInput(upload_id=out["upload_id"]), _ctx(), env.db
        )
    assert e.value.error_code == "not_found"

    def deny(*a, **k):
        raise ToolError("forbidden", "no such workspace")

    monkeypatch.setattr(expenses, "apex_credentials", deny)
    with pytest.raises(ToolError) as e:
        _create(env, _ctx())
    assert e.value.error_code == "forbidden"


def test_complete_before_upload_is_refused(env):
    ctx = _ctx()
    out = _create(env, ctx)
    with pytest.raises(ToolError) as e:
        receipt_uploads.complete_upload(
            receipt_uploads.CompleteReceiptUploadInput(upload_id=out["upload_id"]), ctx, env.db
        )
    assert e.value.error_code == "invalid_input"


def test_duplicate_receipt_surfaces_apex_error(env, monkeypatch):
    def dup(*a, **k):
        raise ToolError("duplicate", "already attached to another expense")

    monkeypatch.setattr(expenses, "apex_upload", dup)
    ctx = _ctx()
    out = _create(env, ctx)
    assert _put(env, out).status_code == 200
    with pytest.raises(ToolError) as e:
        receipt_uploads.complete_upload(
            receipt_uploads.CompleteReceiptUploadInput(upload_id=out["upload_id"]), ctx, env.db
        )
    assert e.value.error_code == "duplicate"


# --- the same route for a filed T2 return (apex_tax_create/complete_import_upload) ---------


def test_tax_import_upload_round_trip(env, monkeypatch):
    from gateway.providers.apex import corporate_tax as tax

    sent: list[dict] = []
    monkeypatch.setattr(tax, "get_settings", _settings)
    monkeypatch.setattr(tax, "get_cipher", lambda: env.cipher)
    monkeypatch.setattr(tax, "purge_expired", lambda session: None)
    monkeypatch.setattr(
        tax,
        "apex_credentials",
        lambda settings, ctx, *, scopes, workspace_id, capability: apex_client.ApexCredentials(
            "tok"
        ),
    )

    def fake_upload(settings, creds, path, **kwargs):
        sent.append({"path": path, **kwargs})
        return {"imported": {"year": 2025}}

    monkeypatch.setattr(tax, "apex_upload", fake_upload)
    ctx = _ctx()
    out = tax.create_import_upload(
        tax.CreateImportUploadInput(
            workspace_id="w1",
            fileName="t2.pdf",
            contentMimeType="application/pdf",
            size_bytes=len(PDF),
            sha256=SHA,
        ),
        ctx,
        env.db,
    )
    assert env.db.row.expense_id == tax.TAX_IMPORT_TARGET
    put = env.client.put(_path(out), content=PDF, headers={"Content-Type": "application/pdf"})
    assert put.status_code == 200

    # The receipt tool cannot complete a tax import upload.
    with pytest.raises(ToolError):
        receipt_uploads.complete_upload(
            receipt_uploads.CompleteReceiptUploadInput(upload_id=out["upload_id"]), ctx, env.db
        )
    result = tax.complete_import_upload(
        tax.CompleteImportUploadInput(upload_id=out["upload_id"], year=2025, replace=True),
        ctx,
        env.db,
    )
    assert result == {"imported": {"year": 2025}}
    assert sent == [
        {
            "path": "/api/corporate-tax/import",
            "filename": "t2.pdf",
            "mime_type": "application/pdf",
            "data": PDF,
            "fields": {"year": "2025", "replace": "true"},
        }
    ]
    assert env.db.row is None  # single use


def test_tax_import_upload_is_owner_only_and_a_receipt_row_is_not_a_tax_import(env, monkeypatch):
    from gateway.providers.apex import corporate_tax as tax

    ctx = _ctx()
    out = _create(env, ctx)  # a receipt upload
    env.client.put(_path(out), content=PDF, headers={"Content-Type": "application/pdf"})
    with pytest.raises(ToolError):
        tax.complete_import_upload(
            tax.CompleteImportUploadInput(upload_id=out["upload_id"]), ctx, env.db
        )
