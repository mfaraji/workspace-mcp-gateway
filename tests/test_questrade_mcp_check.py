"""The Questrade sign-in experiment, run end to end against a stand-in server on localhost."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

ACCOUNTS = [
    {"id": "a", "name": "TFSA ••••0001", "productType": "SD"},
    {"id": "b", "name": "RRSP ••••0002", "productType": "QWP"},
]


@pytest.fixture
def cli(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "questrade_mcp_check.py"
    spec = importlib.util.spec_from_file_location("questrade_mcp_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "STATE_DIR", tmp_path / "state")
    return module


@pytest.fixture
def questrade():
    """OAuth plus MCP on one port, with single-use renewal tokens like Questrade's REST API."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, status=200, headers=None):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            srv = self.server
            if self.path == "/.well-known/oauth-protected-resource/mcp":
                scopes = ["accounts.read", "orders.trade"]
                self.reply(
                    {
                        "resource": f"{srv.base}/mcp",
                        "authorization_servers": [srv.base],
                        "scopes_supported": scopes,
                    }
                )
            elif self.path == "/.well-known/oauth-authorization-server":
                self.reply(
                    {
                        "issuer": srv.base,
                        "authorization_endpoint": f"{srv.base}/authorize",
                        "token_endpoint": f"{srv.base}/token",
                        "registration_endpoint": f"{srv.base}/register",
                        "scopes_supported": ["offline_access"],
                    }
                )
            else:
                self.reply({}, 404)

        def do_POST(self):  # noqa: N802
            srv = self.server
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if self.path == "/register":
                srv.registered = json.loads(raw)
                if srv.refuse:
                    self.reply({"error": "invalid_client_metadata"}, 403)
                else:
                    self.reply({"client_id": "gateway-1"}, 201)
            elif self.path == "/token":
                form = {k: v[0] for k, v in parse_qs(raw.decode()).items()}
                srv.forms.append(form)
                if form["grant_type"] == "refresh_token" and form["refresh_token"] != srv.refresh:
                    self.reply({"error": "invalid_grant", "token": "do-not-print"}, 400)
                    return
                n = len(srv.forms)
                srv.access, srv.refresh = f"access-{n}", f"refresh-{n}"
                self.reply(
                    {"access_token": srv.access, "refresh_token": srv.refresh, "expires_in": 900}
                )
            elif self.headers.get("Authorization") != f"Bearer {srv.access}":
                self.reply({}, 401)
            else:
                self.mcp(json.loads(raw))

        def mcp(self, message):
            method, params = message["method"], message.get("params") or {}
            if "id" not in message:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if method == "initialize":
                result = {
                    "protocolVersion": params["protocolVersion"],
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "fake", "version": "1"},
                }
            elif method == "tools/list":
                result = {
                    "tools": [
                        {"name": n, "inputSchema": {"type": "object"}}
                        for n in ("list_accounts", "create_order_instruction")
                    ]
                }
            elif method == "tools/call":
                self.server.called.append(params["name"])
                text = json.dumps({"accounts": ACCOUNTS})
                result = {"content": [{"type": "text", "text": text}]}
            else:
                error = {"code": -32601, "message": "unknown method"}
                self.reply({"jsonrpc": "2.0", "id": message["id"], "error": error})
                return
            self.reply({"jsonrpc": "2.0", "id": message["id"], "result": result})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.base = f"http://127.0.0.1:{server.server_port}"
    server.access = server.refresh = "none"
    server.refuse, server.forms, server.called = False, [], []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _login(cli, server, monkeypatch, capsys, **change):
    """Sign in with --paste, answering as the browser would."""

    def browser(_prompt):
        output = capsys.readouterr().out
        url = next(line for line in output.splitlines() if "/authorize?" in line)
        server.query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        reply = {"code": "code-1", "state": server.query["state"], **change}
        return f"{cli.REDIRECT}?" + "&".join(f"{k}={v}" for k, v in reply.items())

    monkeypatch.setattr(cli.getpass, "getpass", browser)
    return cli.main(["login", "--name", "moe", "--paste", "--server", f"{server.base}/mcp"])


def test_login_then_daily_checks(cli, questrade, monkeypatch, capsys):
    assert _login(cli, questrade, monkeypatch, capsys) == 0
    out = capsys.readouterr().out
    assert "Accounts: 2, of which Questwealth: 1" in out
    assert "can also see order tools" in out
    assert questrade.registered["client_name"] == "Workspace MCP Gateway"
    # Trading is not requested, and the code is bound to this sign-in.
    assert questrade.query["scope"] == "accounts.read offline_access"
    digest = hashlib.sha256(questrade.forms[0]["code_verifier"].encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
    assert questrade.query["code_challenge"] == challenge
    assert stat.S_IMODE(cli._path("moe").stat().st_mode) == 0o600

    # Renewal tokens are single use, so the second check passes only if the first was saved.
    for renewals in (1, 2):
        assert cli.main(["check", "--name", "moe"]) == 0
        out = capsys.readouterr().out
        assert f"{renewals} renewals after sign-in" in out
        assert "access-" not in out and "refresh-" not in out
    assert set(questrade.called) == {"list_accounts"}


def test_refused_registration_names_the_step(cli, questrade, monkeypatch, capsys):
    questrade.refuse = True
    assert _login(cli, questrade, monkeypatch, capsys) == 1
    assert "STOPPED at registration: Questrade refused this client" in capsys.readouterr().err
    assert not cli._path("moe").exists()


def test_expired_sign_in_is_reported_without_the_reply_body(cli, questrade, monkeypatch, capsys):
    assert _login(cli, questrade, monkeypatch, capsys) == 0
    questrade.refresh = "expired"
    assert cli.main(["check", "--name", "moe"]) == 1
    err = capsys.readouterr().err
    assert "renewal" in err and "invalid_grant" in err and "days after sign-in" in err
    assert "do-not-print" not in err


def test_reply_from_another_sign_in_is_rejected(cli, questrade, monkeypatch, capsys):
    assert _login(cli, questrade, monkeypatch, capsys, state="other") == 1
    assert "does not belong to this sign-in" in capsys.readouterr().err
    assert questrade.forms == []


def test_browser_callback_is_received_on_this_machine(cli):
    import httpx

    got = []
    waiter = threading.Thread(target=lambda: got.append(cli.wait_for_callback()))
    waiter.start()
    with httpx.Client(transport=httpx.HTTPTransport(retries=5), trust_env=False) as client:
        assert client.get(f"http://127.0.0.1:{cli.PORT}/favicon.ico").status_code == 404
        assert client.get(f"{cli.REDIRECT}?code=c&state=s").status_code == 200
    waiter.join(5)
    assert cli.parse_callback(got[0], "s") == "c"
