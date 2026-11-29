"""A scripted wger server for tests: real WgerClient + httpx.MockTransport, no network."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from gateway.config import Settings
from gateway.providers.base import CallContext
from gateway.providers.wger import common, exercises
from gateway.providers.wger.client import WgerClient

BASE = "https://wger.test"
KEY = "super-secret-wger-key"


@dataclass
class Call:
    method: str
    path: str  # without /api/v2/ and the trailing slash, e.g. "workoutlog/abc"
    params: dict[str, str]
    json: Any


class FakeWger:
    """Routes ``(METHOD, path)`` to a canned JSON body (or a callable of the Call)."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], Any] = {}
        self.calls: list[Call] = []

    def on(self, method: str, path: str, response: Any = None, status: int = 200) -> None:
        self.routes[(method.upper(), path.strip("/"))] = (status, response)

    def page(self, path: str, rows: list[dict[str, Any]]) -> None:
        self.on("GET", path, {"count": len(rows), "next": None, "results": rows})

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v2").strip("/")
        call = Call(
            request.method,
            path,
            dict(request.url.params),
            json.loads(request.content) if request.content else None,
        )
        self.calls.append(call)
        assert request.headers["Authorization"] == f"Token {KEY}"
        route = self.routes.get((request.method, path))
        if route is None:
            return httpx.Response(404, text=f"no fake route for {request.method} {path}")
        status, response = route
        if callable(response):
            response = response(call)
        if response is None:
            return httpx.Response(status)
        return httpx.Response(status, json=response)

    def client(self) -> WgerClient:
        return WgerClient(BASE, KEY, http=httpx.Client(transport=httpx.MockTransport(self.handler)))

    def of(self, method: str, path: str) -> list[Call]:
        return [c for c in self.calls if c.method == method and c.path == path]


def ctx() -> CallContext:
    return CallContext(user_id=uuid.uuid4(), external_user_id="u", request_id="r")


def settings() -> Settings:
    return Settings(
        database_url="postgresql+psycopg://u:p@127.0.0.1:5432/db",
        base_url="http://localhost:8000",
        google_client_id="cid",
        google_client_secret="secret",
        token_encryption_key="x" * 43 + "=",
        gateway_shared_secret="shared-secret-value",
        trusted_open_webui_origin="https://openwebui.internal",
        session_secret="sess",
        wger_base_url=BASE,
    )


def install(monkeypatch, fake: FakeWger) -> FakeWger:
    """Make every tool handler talk to ``fake`` (and read settings without an .env)."""
    client = fake.client()
    monkeypatch.setattr(common, "api", lambda _ctx, _session: client)
    monkeypatch.setattr(exercises, "get_settings", settings)
    common._LANGUAGE_IDS.clear()
    return fake


def run(handler: Callable[..., Any], args: Any) -> Any:
    return handler(args, ctx(), None)
