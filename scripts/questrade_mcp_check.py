"""Find out whether Questrade's MCP server accepts this gateway as a client, and for how long.

A stand-alone experiment: nothing in the gateway imports it. It registers as "Workspace MCP
Gateway", asks for read access only, and calls one tool, ``list_accounts``. It never calls a
trading tool.

    uv run python scripts/questrade_mcp_check.py login --name moe            # once per login
    uv run python scripts/questrade_mcp_check.py login --name moe --paste    # browser elsewhere
    uv run python scripts/questrade_mcp_check.py check --name moe            # renew, then read
    uv run python scripts/questrade_mcp_check.py forget --name moe           # delete local tokens

Tokens stay in ``~/.config/questrade-mcp-check/<name>.json`` (mode 0600), unencrypted, and are
never printed. Every ``check`` renews the token, so running it daily shows how long one sign-in
lasts. Exit status: 0 it worked, 1 it did not (the last line says at which step), 2 bad usage.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

SERVER = "https://mcp.questrade.com/v1/brokerage/mcp"
CLIENT_NAME = "Workspace MCP Gateway"
PORT = 8765
REDIRECT = f"http://127.0.0.1:{PORT}/callback"
SIGN_IN_SECONDS = 300
STATE_DIR = Path.home() / ".config" / "questrade-mcp-check"
READ_TOOL = "list_accounts"
# Scope names Questrade has not documented; leave out anything that sounds like more than reading.
NOT_READ = re.compile(r"trad|order|write|execut|manage|create|edit|flow|instruct", re.IGNORECASE)


class StepError(Exception):
    """One step of the experiment failed; the message is safe to show."""

    def __init__(self, step: str, detail: str) -> None:
        super().__init__(f"{step}: {detail}")


# --- local state -------------------------------------------------------------------------------


def _path(name: str) -> Path:
    return STATE_DIR / f"{name}.json"


def load_state(name: str) -> dict:
    try:
        return json.loads(_path(name).read_text())
    except FileNotFoundError:
        raise StepError("start", f"no saved sign-in '{name}'; run login first") from None


def save_state(name: str, state: dict) -> None:
    """Replace the file in one move: a renewed token must not be lost to a half-written file."""
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = STATE_DIR / f".{name}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump(state, handle, indent=2)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, _path(name))


# --- OAuth -------------------------------------------------------------------------------------


def _error(response: httpx.Response) -> str:
    """Status plus the OAuth error fields only, never the raw body (it could hold a token)."""
    try:
        body = response.json()
    except ValueError:
        body = {}
    parts = [str(body[k]) for k in ("error", "error_description") if k in body] if body else []
    return f"HTTP {response.status_code}" + (f" ({'; '.join(parts)[:300]})" if parts else "")


def _get_json(client: httpx.Client, urls: list[str], step: str) -> dict:
    seen = []
    for url in urls:
        response = client.get(url)
        if response.is_success:
            try:
                return response.json()
            except ValueError:
                seen.append("not JSON")
                continue
        seen.append(f"HTTP {response.status_code}")
    raise StepError(step, f"no usable metadata ({', '.join(seen)})")


def discover(client: httpx.Client, server: str) -> dict:
    """The authorization server's metadata, plus the resource name and scopes to ask for."""
    parsed = urlparse(server)
    root = f"{parsed.scheme}://{parsed.netloc}"
    well_known = f"{root}/.well-known/oauth-protected-resource"
    urls = [f"{well_known}{parsed.path}", well_known]
    challenge = client.post(server, json={}).headers.get("www-authenticate", "")
    hinted = re.search(r'resource_metadata="([^"]+)"', challenge)
    if hinted and urlparse(hinted[1]).netloc == parsed.netloc:
        urls.insert(0, hinted[1])
    resource = _get_json(client, urls, "discovery")

    issuer = (resource.get("authorization_servers") or [root])[0].rstrip("/")
    at = urlparse(issuer)
    base = f"{at.scheme}://{at.netloc}"
    meta = _get_json(
        client,
        [
            f"{base}/.well-known/oauth-authorization-server{at.path}",
            f"{base}/.well-known/openid-configuration{at.path}",
            f"{issuer}/.well-known/openid-configuration",
        ],
        "discovery",
    )
    if meta.get("issuer", "").rstrip("/") != issuer:
        raise StepError("discovery", "the sign-in server's name does not match its metadata")
    for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
        if meta.get(key) and urlparse(meta[key]).scheme != at.scheme:
            raise StepError("discovery", f"{key} is not a secure address")
    if not meta.get("authorization_endpoint") or not meta.get("token_endpoint"):
        raise StepError("discovery", "the sign-in server lists no sign-in or token address")
    offered = resource.get("scopes_supported") or meta.get("scopes_supported") or []
    return {
        "issuer": issuer,
        "authorization_endpoint": meta["authorization_endpoint"],
        "token_endpoint": meta["token_endpoint"],
        "registration_endpoint": meta.get("registration_endpoint"),
        "resource": resource.get("resource") or server,
        "offered_scopes": offered,
        "offline": "offline_access" in (meta.get("scopes_supported") or []),
    }


def read_scopes(meta: dict) -> str:
    wanted = [s for s in meta["offered_scopes"] if not NOT_READ.search(s)]
    if meta["offline"] and "offline_access" not in wanted:
        wanted.append("offline_access")
    return " ".join(wanted)


def register(client: httpx.Client, meta: dict, scope: str) -> dict:
    if not meta["registration_endpoint"]:
        raise StepError(
            "registration", "Questrade offers no self-registration, so it must add us as a client"
        )
    body = {
        "client_name": CLIENT_NAME,
        "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    if scope:
        body["scope"] = scope
    response = client.post(meta["registration_endpoint"], json=body)
    if not response.is_success:
        raise StepError("registration", f"Questrade refused this client, {_error(response)}")
    info = response.json()
    if not info.get("client_id"):
        raise StepError("registration", "the reply has no client id")
    return {
        "client_id": info["client_id"],
        "client_secret": info.get("client_secret"),
        "auth_method": info.get("token_endpoint_auth_method")
        or ("client_secret_basic" if info.get("client_secret") else "none"),
    }


def token_request(client: httpx.Client, state: dict, form: dict, step: str) -> dict:
    app, meta = state["client"], state["meta"]
    form = {**form, "client_id": app["client_id"], "resource": meta["resource"]}
    auth = None
    if app["client_secret"] and app["auth_method"] == "client_secret_post":
        form["client_secret"] = app["client_secret"]
    elif app["client_secret"] and app["auth_method"] == "client_secret_basic":
        auth = httpx.BasicAuth(app["client_id"], app["client_secret"])
    response = client.post(meta["token_endpoint"], data=form, auth=auth)
    if not response.is_success:
        raise StepError(step, f"Questrade refused, {_error(response)}")
    token = response.json()
    if not token.get("access_token"):
        raise StepError(step, "the reply has no access token")
    return token


def parse_callback(url: str, expected_state: str) -> str:
    query = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    if not secrets.compare_digest(query.get("state", "").encode(), expected_state.encode()):
        raise StepError("sign-in", "the reply does not belong to this sign-in; start again")
    if "error" in query:
        detail = query.get("error_description", "")
        raise StepError("sign-in", f"Questrade answered {query['error']} {detail}".strip()[:300])
    if not query.get("code"):
        raise StepError("sign-in", "the reply has no code")
    return query["code"]


def wait_for_callback() -> str:
    """Serve the redirect address on this machine until the browser comes back."""
    got: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - name set by http.server
            found = urlparse(self.path).path == "/callback"
            if found:
                got.append(self.path)
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Done. Go back to the terminal." if found else b"Not found")

        def log_message(self, *args) -> None:
            """Stay quiet: the default log line would print the sign-in code."""

    deadline = time.monotonic() + SIGN_IN_SECONDS
    with HTTPServer(("127.0.0.1", PORT), Handler) as server:
        server.timeout = 1
        while not got:
            if time.monotonic() > deadline:
                raise StepError("sign-in", "no reply within 5 minutes")
            server.handle_request()
    return got[0]


# --- reading through MCP -----------------------------------------------------------------------


async def read_accounts(server: str, access_token: str) -> tuple[list[str], list[dict]]:
    """Tool names the server offers, and the accounts behind this sign-in."""
    from mcp.client.client import Client
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client

    headers = {"Authorization": f"Bearer {access_token}"}
    async with create_mcp_http_client(headers=headers) as http:
        async with Client(streamable_http_client(server, http_client=http)) as client:
            names, cursor = [], None
            while True:
                page = await client.list_tools(cursor=cursor)
                names += [tool.name for tool in page.tools]
                cursor = page.next_cursor
                if not cursor:
                    break
            result = await client.call_tool(READ_TOOL, {})
    text = "".join(getattr(block, "text", "") for block in result.content)
    if result.is_error:
        raise StepError("reading", f"{READ_TOOL} failed: {text[:300]}")
    data = result.structured_content or json.loads(text)
    return names, data["accounts"]


def report(name: str, state: dict) -> None:
    try:
        names, accounts = asyncio.run(
            read_accounts(state["server"], state["token"]["access_token"])
        )
    except StepError:
        raise
    except Exception as exc:  # the SDK raises groups of transport errors
        while isinstance(exc, BaseExceptionGroup):
            exc = exc.exceptions[0]
        if isinstance(exc, StepError):
            raise exc from None
        raise StepError("reading", f"{type(exc).__name__}: {exc}"[:300]) from None
    age = (time.time() - state["signed_in_at"]) / 86400
    managed = sum(a.get("productType") == "QWP" for a in accounts)
    trading = [n for n in names if n.startswith("create_order") or n.startswith("create_option")]
    print(f"Accounts: {len(accounts)}, of which Questwealth: {managed}")
    for account in accounts:
        print(f"  {account.get('name')} ({account.get('productType')})")
    print(f"Tools offered: {len(names)}")
    if trading:
        print("Note: this sign-in can also see order tools. Remove the trade permission in")
        print("      Questrade > Settings > API Access > Permissions. This script never uses them.")
    print(f"OK: '{name}' works, {age:.1f} days and {state['renewals']} renewals after sign-in.")


# --- commands ----------------------------------------------------------------------------------


def login(args: argparse.Namespace, client: httpx.Client) -> None:
    meta = discover(client, args.server)
    scope = args.scope if args.scope is not None else read_scopes(meta)
    print(f"1. Found the sign-in server: {meta['issuer']}")
    print(f"   Permissions offered: {' '.join(meta['offered_scopes']) or 'not listed'}")
    print(f"   Permissions requested: {scope or 'none named'}")
    app = register(client, meta, scope)
    print(f"2. Registered as '{CLIENT_NAME}'")

    verifier, csrf = secrets.token_urlsafe(64), secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode()).digest()
    query = {
        "response_type": "code",
        "client_id": app["client_id"],
        "redirect_uri": REDIRECT,
        "state": csrf,
        "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
        "code_challenge_method": "S256",
        "resource": meta["resource"],
    }
    if scope:
        query["scope"] = scope
    if "offline_access" in scope.split():
        query["prompt"] = "consent"
    joiner = "&" if urlparse(meta["authorization_endpoint"]).query else "?"
    print("3. Open this address, sign in to Questrade and allow READ access only:\n")
    print(f"{meta['authorization_endpoint']}{joiner}{urlencode(query)}\n", flush=True)
    if args.paste:
        print("The browser will end on a page that cannot load. Copy its full address.")
        callback = getpass.getpass("Paste it here (hidden): ").strip()
    else:
        callback = wait_for_callback()
    code = parse_callback(callback, csrf)

    state = {"server": args.server, "meta": meta, "client": app, "scope": scope}
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT,
        "code_verifier": verifier,
    }
    state["token"] = token_request(client, state, form, "sign-in")
    state |= {"signed_in_at": time.time(), "renewals": 0}
    save_state(args.name, state)
    token = state["token"]
    print(f"4. Signed in. Access token lasts {token.get('expires_in', 'unknown')} seconds.")
    print(f"   Permissions granted: {token.get('scope', 'same as requested')}")
    if not token.get("refresh_token"):
        print("   WARNING: no renewal token, so someone must sign in again each time it expires.")
    report(args.name, state)


def check(args: argparse.Namespace, client: httpx.Client) -> None:
    state = load_state(args.name)
    print(datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"))
    refresh = state["token"].get("refresh_token")
    if not refresh:
        raise StepError("renewal", "Questrade gave no renewal token; sign in again")
    form = {"grant_type": "refresh_token", "refresh_token": refresh}
    try:
        token = token_request(client, state, form, "renewal")
    except StepError as exc:
        age = (time.time() - state["signed_in_at"]) / 86400
        raise StepError(str(exc), f"{age:.1f} days after sign-in") from None
    # A server that does not rotate leaves the renewal token out: keep the one we have.
    state["token"] = {"refresh_token": refresh, **token}
    state["renewals"] += 1
    save_state(args.name, state)
    rotated = state["token"]["refresh_token"] != refresh
    print(f"Renewed the token ({'new' if rotated else 'same'} renewal token).")
    report(args.name, state)


def forget(args: argparse.Namespace, _client: httpx.Client) -> None:
    _path(args.name).unlink(missing_ok=True)
    print("Deleted the local tokens. To end the access itself, revoke it in")
    print("Questrade > Settings > API Access > Permissions.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for command, run in (("login", login), ("check", check), ("forget", forget)):
        sub = commands.add_parser(command)
        sub.set_defaults(run=run)
        sub.add_argument("--name", required=True, help="a label for this Questrade login")
        if command == "login":
            sub.add_argument("--paste", action="store_true", help="the browser is elsewhere")
            sub.add_argument("--scope", help="ask for exactly these permissions")
            sub.add_argument("--server", default=SERVER, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9_-]{1,40}", args.name):
        parser.error("--name must be lowercase letters, digits, - or _")
    try:
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            args.run(args, client)
    except StepError as exc:
        print(f"STOPPED at {exc}", file=sys.stderr)
        return 1
    except httpx.HTTPError as exc:
        print(f"STOPPED: could not reach Questrade ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
