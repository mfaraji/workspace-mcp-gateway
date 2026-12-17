"""Web search pool: round-robin, failover, quota, caching, adapters and error text."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr

from gateway.config import Settings
from gateway.providers.registry import ToolError
from gateway.providers.websearch.adapters import (
    ExaAdapter,
    FirecrawlAdapter,
    LinkupAdapter,
    TavilyAdapter,
)
from gateway.providers.websearch.adapters.base import (
    Adapter,
    FailureKind,
    ProviderFailure,
    TokenFailure,
)
from gateway.providers.websearch.cache import ResultCache
from gateway.providers.websearch.models import PageResult, SearchHit, SearchImage
from gateway.providers.websearch.pool import TokenPool
from gateway.providers.websearch.router import WebSearchRouter
from gateway.providers.websearch.store import MemoryStateStore
from gateway.providers.websearch.tokens import PoolToken, env_tokens, merge

T0 = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


class FakeAdapter(Adapter):
    """Scripted adapter: ``script`` maps a token secret to an exception to raise."""

    supports_fetch = True

    def __init__(self, name: str, cost: float = 1) -> None:
        super().__init__(5)
        self.name = name
        self.display = name.title()
        self.cost = cost
        self.script: dict[str, Exception] = {}
        self.calls: list[str] = []

    def estimate(self, op, depth, n):
        return self.cost

    def _go(self, secret):
        self.calls.append(secret)
        if secret in self.script:
            raise self.script[secret]

    def search(self, secret, query, n, depth):
        self._go(secret)
        return [SearchHit(f"{self.name} hit", "https://e.test/1", "snippet")], self.cost

    def fetch(self, secret, url):
        self._go(secret)
        return PageResult(url, "T", "# T\nbody"), self.cost


def tok(provider, nickname, backup=False, limit=0.0):
    return PoolToken(provider, nickname, f"{provider}-{nickname}-secret", backup, limit)


def make(tokens, ttl=21600, adapters=None):
    clock = Clock()
    store = MemoryStateStore()
    adapters = adapters or {n: FakeAdapter(n) for n in ("tavily", "firecrawl", "exa", "linkup")}
    router = WebSearchRouter(
        adapters, TokenPool(store, 60, clock), ResultCache(ttl), lambda: tokens
    )
    return router, adapters, store, clock


def failure(kind, retry_after=None):
    return TokenFailure(kind, "http_x", retry_after)


def test_round_robin_splits_calls_evenly():
    tokens = [tok("tavily", n) for n in ("a", "b", "c")]
    router, adapters, *_ = make(tokens, ttl=0)
    for i in range(30):
        router.search(f"query {i}", 5, "basic")
    calls = adapters["tavily"].calls
    assert {s: calls.count(s) for s in set(calls)} == {t.secret: 10 for t in tokens}


def test_rate_limit_fails_over_to_next_token_then_recovers():
    a, b = tok("tavily", "a"), tok("tavily", "b")
    router, adapters, store, clock = make([a, b], ttl=0)
    adapters["tavily"].script[a.secret] = failure(FailureKind.RATE_LIMITED, retry_after=120)
    first = router.search("q1", 5, "basic")
    assert first["provider"] == "tavily"
    assert adapters["tavily"].calls == [a.secret, b.secret]  # same call retried on b
    state = store.states("tavily")["a"]
    assert state.status == "rate_limited" and state.until == T0 + timedelta(seconds=120)
    adapters["tavily"].calls.clear()
    for i in range(4):
        router.search(f"later {i}", 5, "basic")
    assert set(adapters["tavily"].calls) == {b.secret}  # a is skipped while cooling down
    clock.now = T0 + timedelta(seconds=121)
    del adapters["tavily"].script[a.secret]
    adapters["tavily"].calls.clear()
    for i in range(4):
        router.search(f"again {i}", 5, "basic")
    assert set(adapters["tavily"].calls) == {a.secret, b.secret}
    assert store.states("tavily")["a"].status == "working"


def test_out_of_quota_fails_over_and_lasts_until_next_month():
    a, b = tok("tavily", "a"), tok("tavily", "b")
    router, adapters, store, clock = make([a, b], ttl=0)
    adapters["tavily"].script[a.secret] = failure(FailureKind.OUT_OF_QUOTA)
    router.search("q", 5, "basic")
    state = store.states("tavily")["a"]
    assert state.status == "out_of_quota"
    assert state.until == datetime(2026, 12, 1, tzinfo=UTC)
    clock.now = T0 + timedelta(days=10)
    adapters["tavily"].calls.clear()
    router.search("q2", 5, "basic")
    assert adapters["tavily"].calls == [b.secret]


def test_all_tokens_of_a_provider_fail_over_to_next_provider():
    tokens = [tok("tavily", "a"), tok("tavily", "b"), tok("firecrawl", "f")]
    router, adapters, *_ = make(tokens, ttl=0)
    adapters["tavily"].script[tokens[0].secret] = failure(FailureKind.RATE_LIMITED)
    adapters["tavily"].script[tokens[1].secret] = failure(FailureKind.OUT_OF_QUOTA)
    result = router.search("q", 5, "basic")
    assert result["provider"] == "firecrawl"
    assert result["results"][0]["title"] == "firecrawl hit"


def test_provider_orders():
    tokens = [tok(p, "x") for p in ("tavily", "firecrawl", "exa", "linkup")]
    router, adapters, *_ = make(tokens, ttl=0)
    assert router.search("q", 5, "basic")["provider"] == "tavily"
    assert router.search("q", 5, "deep")["provider"] == "exa"
    adapters["exa"].script[tokens[2].secret] = failure(FailureKind.INVALID)
    assert router.search("q2", 5, "deep")["provider"] == "linkup"
    assert router.fetch("https://e.test/p", 1000)["provider"] == "firecrawl"
    adapters["firecrawl"].script[tokens[1].secret] = failure(FailureKind.OUT_OF_QUOTA)
    assert router.fetch("https://e.test/p", 1000)["provider"] == "tavily"


def test_deep_search_never_uses_firecrawl():
    router, adapters, *_ = make([tok("firecrawl", "f")], ttl=0)
    with pytest.raises(ToolError):
        router.search("q", 5, "deep")
    assert adapters["firecrawl"].calls == []


def test_invalid_token_is_skipped_logged_and_reset_by_a_new_value(caplog):
    a, b = tok("tavily", "a"), tok("tavily", "b")
    router, adapters, store, _ = make([a, b], ttl=0)
    adapters["tavily"].script[a.secret] = failure(FailureKind.INVALID)
    with caplog.at_level(logging.INFO, logger="gateway.web_search"):
        router.search("q", 5, "basic")
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors and "token=a" in errors[0].getMessage() and a.secret not in caplog.text
    adapters["tavily"].calls.clear()
    router.search("q2", 5, "basic")
    assert adapters["tavily"].calls == [b.secret]
    fixed = PoolToken("tavily", "a", "tavily-a-new-secret")
    router.token_source = lambda: [fixed, b]
    del adapters["tavily"].script[a.secret]
    for i in range(4):
        router.search(f"n{i}", 5, "basic")
    assert store.states("tavily")["a"].status == "working"
    assert "tavily-a-new-secret" in adapters["tavily"].calls


def test_monthly_budget_skips_a_token_before_the_limit():
    a, b = tok("tavily", "a", limit=2), tok("tavily", "b")
    router, adapters, store, _ = make([a, b], ttl=0)
    store.add_usage("tavily", "a", "2026-11", 1.5)  # 1.5 + estimate 1 > 2
    router.search("q", 5, "basic")
    assert adapters["tavily"].calls == [b.secret]
    store.add_usage("tavily", "a", "2026-11", 1.0)  # now spent
    router.search("q2", 5, "basic")
    assert store.states("tavily")["a"].reason == "gateway_quota"


def test_backup_tokens_only_when_no_regular_token_is_available():
    regular, backup = tok("tavily", "reg"), tok("tavily", "paid", backup=True)
    router, adapters, *_ = make([regular, backup], ttl=0)
    for i in range(3):
        router.search(f"q{i}", 5, "basic")
    assert set(adapters["tavily"].calls) == {regular.secret}
    adapters["tavily"].script[regular.secret] = failure(FailureKind.RATE_LIMITED)
    adapters["tavily"].calls.clear()
    router.search("q-fail", 5, "basic")
    # Every regular token failed in this call, so the backup takes over immediately.
    assert adapters["tavily"].calls == [regular.secret, backup.secret]
    adapters["tavily"].calls.clear()
    router.search("q-next", 5, "basic")
    assert adapters["tavily"].calls == [backup.secret]


def test_cached_search_makes_no_provider_call():
    router, adapters, *_ = make([tok("tavily", "a")])
    first = router.search("Python  Docs", 5, "basic")
    assert first["cached"] is False
    again = router.search(" python docs ", 5, "basic")
    assert again["cached"] is True and again["results"] == first["results"]
    assert len(adapters["tavily"].calls) == 1
    router.search("python docs", 6, "basic")  # different max_results is a different search
    assert len(adapters["tavily"].calls) == 2


def test_all_failures_name_providers_and_nicknames_not_tokens():
    tokens = [tok("tavily", "main"), tok("firecrawl", "paid"), tok("linkup", "lk")]
    router, adapters, *_ = make(tokens, ttl=0)
    adapters["tavily"].script[tokens[0].secret] = failure(FailureKind.RATE_LIMITED)
    adapters["firecrawl"].script[tokens[1].secret] = failure(FailureKind.INVALID)
    adapters["linkup"].script[tokens[2].secret] = ProviderFailure("http 503")
    with pytest.raises(ToolError) as caught:
        router.search("q", 5, "basic")
    message = str(caught.value)
    assert caught.value.error_code == "provider_error"
    for expected in (
        "Tavily (main: rate-limited",
        "Firecrawl (paid: invalid token)",
        "Exa (not configured)",
        "Linkup (lk: http 503)",
    ):
        assert expected in message
    assert "secret" not in message


def test_error_code_is_rate_limited_only_when_everything_was_rate_limited():
    token = tok("tavily", "main")
    router, adapters, *_ = make([token], ttl=0)
    adapters["tavily"].script[token.secret] = failure(FailureKind.RATE_LIMITED)
    with pytest.raises(ToolError) as caught:
        router.search("q", 5, "basic")
    assert caught.value.error_code == "rate_limited"


def test_nothing_configured():
    router, *_ = make([], ttl=0)
    with pytest.raises(ToolError) as caught:
        router.search("q", 5, "basic")
    assert caught.value.error_code == "not_configured"


def test_fetch_truncates():
    router, *_ = make([tok("firecrawl", "f")], ttl=0)
    page = router.fetch("https://e.test/p", 3)
    assert page["markdown"] == "# T" and page["truncated"] is True and page["title"] == "T"


# -- adapters over a mock transport ---------------------------------------------------------


def adapter(cls, handler):
    return cls(5, transport=httpx.MockTransport(handler))


def respond(status, body=None, headers=None):
    return lambda request: httpx.Response(status, json=body or {}, headers=headers)


def failing(cls, status, body=None, headers=None):
    with pytest.raises((TokenFailure, ProviderFailure)) as caught:
        adapter(cls, respond(status, body, headers)).search("k", "q", 5, "basic")
    return caught.value


@pytest.mark.parametrize(
    ("cls", "status", "kind"),
    [
        (TavilyAdapter, 401, FailureKind.INVALID),
        (TavilyAdapter, 429, FailureKind.RATE_LIMITED),
        (TavilyAdapter, 432, FailureKind.OUT_OF_QUOTA),
        (TavilyAdapter, 433, FailureKind.OUT_OF_QUOTA),
        (FirecrawlAdapter, 401, FailureKind.INVALID),
        (FirecrawlAdapter, 402, FailureKind.OUT_OF_QUOTA),
        (FirecrawlAdapter, 429, FailureKind.RATE_LIMITED),
        (ExaAdapter, 401, FailureKind.INVALID),
        (ExaAdapter, 402, FailureKind.OUT_OF_QUOTA),
        (ExaAdapter, 429, FailureKind.RATE_LIMITED),
        (LinkupAdapter, 401, FailureKind.INVALID),
        (LinkupAdapter, 403, FailureKind.INVALID),
    ],
)
def test_error_codes_classify_per_provider(cls, status, kind):
    error = failing(cls, status)
    assert isinstance(error, TokenFailure) and error.kind is kind


@pytest.mark.parametrize("cls", [TavilyAdapter, FirecrawlAdapter, ExaAdapter, LinkupAdapter])
def test_server_errors_are_provider_failures(cls):
    assert isinstance(failing(cls, 503), ProviderFailure)


def test_retry_after_is_read():
    assert failing(TavilyAdapter, 429, headers={"Retry-After": "42"}).retry_after == 42


def test_linkup_429_distinguishes_credit_from_rate_limit():
    def handler(balance):
        def inner(request):
            if request.url.path.endswith("/credits/balance"):
                return httpx.Response(200, json={"balance": balance})
            return httpx.Response(429, json={})

        return inner

    for balance, kind in ((0, FailureKind.OUT_OF_QUOTA), (5, FailureKind.RATE_LIMITED)):
        with pytest.raises(TokenFailure) as caught:
            adapter(LinkupAdapter, handler(balance)).search("k", "q", 5, "basic")
        assert caught.value.kind is kind


def test_every_provider_normalizes_to_the_same_shape():
    bodies = {
        TavilyAdapter: {
            "results": [
                {
                    "title": "T",
                    "url": "https://a.test",
                    "content": "c",
                    "published_date": "2026-01-02",
                }
            ],
            "usage": {"credits": 2},
        },
        FirecrawlAdapter: {
            "data": {"web": [{"title": "T", "url": "https://a.test", "description": "c"}]},
            "creditsUsed": 2,
        },
        ExaAdapter: {
            "results": [
                {
                    "title": "T",
                    "url": "https://a.test",
                    "highlights": ["c"],
                    "publishedDate": "2026-01-02",
                }
            ],
            "costDollars": {"total": 0.008},
        },
        LinkupAdapter: {
            "results": [
                {
                    "type": "text",
                    "name": "T",
                    "url": "https://a.test",
                    "content": "c",
                    "publishedAt": "2026-01-02",
                },
                {"type": "image", "name": "pic", "url": "https://a.test/i.png"},
            ]
        },
    }
    for cls, body in bodies.items():
        hits, cost = adapter(cls, respond(200, body)).search("k", "q", 5, "basic")
        assert [h.as_dict()["title"] for h in hits] == ["T"], cls
        assert hits[0].url == "https://a.test" and hits[0].snippet == "c"
        assert cost > 0
    dated = adapter(TavilyAdapter, respond(200, bodies[TavilyAdapter])).search("k", "q", 5, "basic")
    assert dated[0][0].published_date == "2026-01-02"
    assert (
        adapter(FirecrawlAdapter, respond(200, bodies[FirecrawlAdapter]))
        .search("k", "q", 5, "basic")[0][0]
        .published_date
        is None
    )


def test_fetch_mapping_tavily_and_firecrawl():
    tavily = adapter(TavilyAdapter, respond(200, {"results": [{"raw_content": "# Hi\nbody"}]}))
    page, _ = tavily.fetch("k", "https://a.test")
    assert page.markdown.startswith("# Hi") and page.title == "Hi"
    empty = adapter(TavilyAdapter, respond(200, {"results": [], "failed_results": [{}]}))
    with pytest.raises(ProviderFailure):
        empty.fetch("k", "https://a.test")
    fire = adapter(
        FirecrawlAdapter,
        respond(200, {"data": {"markdown": "text", "metadata": {"title": "Page"}}}),
    )
    page, cost = fire.fetch("k", "https://a.test")
    assert (page.title, page.markdown, cost) == ("Page", "text", 1)


# -- env parsing ----------------------------------------------------------------------------


def settings(**kwargs) -> Settings:
    values = {
        "database_url": "postgresql+psycopg://x/y",
        "google_client_id": "g",
        "google_client_secret": "g",
        "token_encryption_key": "k",
        "trusted_open_webui_origin": "http://x",
        "session_secret": "s",
    }
    values.update({k: SecretStr(v) if k.endswith("tokens") else v for k, v in kwargs.items()})
    return Settings(**values)


def test_env_tokens_parse_groups_limits_and_skip_bad_entries(caplog):
    cfg = settings(
        web_search_tavily_tokens="main=tvly-1, second=tvly-2,bad,Bad Name=x,main=dup",
        web_search_tavily_backup_tokens="paid=tvly-3",
        web_search_exa_tokens="e1=exa-1",
    )
    with caplog.at_level(logging.WARNING, logger="gateway.web_search"):
        tokens = env_tokens(cfg)
    got = {(t.provider, t.nickname, t.backup, t.monthly_limit) for t in tokens}
    assert got == {
        ("tavily", "main", False, 1000),
        ("tavily", "second", False, 1000),
        ("tavily", "paid", True, 0),
        ("exa", "e1", False, 10),
    }
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3
    assert "tvly-" not in caplog.text and "dup" not in caplog.text


def test_pool_token_repr_hides_the_secret():
    assert "secret" not in repr(tok("tavily", "a"))


def test_ui_token_cannot_shadow_an_env_token(caplog):
    env = [PoolToken("tavily", "main", "env-secret")]
    ui = [PoolToken("tavily", "main", "ui-secret", source="ui")]
    merged = merge(env, ui)
    assert [t.secret for t in merged] == ["env-secret"]


# -- pictures ---------------------------------------------------------------------------------


def test_tavily_returns_https_images_only_when_asked():
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(
            200,
            json={
                "results": [{"title": "T", "url": "https://e.test/a", "content": "c"}],
                "images": [
                    {"url": "https://img.test/1.jpg", "description": "sway bar link"},
                    {"url": "http://img.test/plain.jpg", "description": "not https"},
                    "https://img.test/2.jpg",
                    {"url": "https://img.test/1.jpg", "description": "duplicate"},
                ],
                "usage": {"credits": 1},
            },
        )

    tavily = adapter(TavilyAdapter, handler)
    hits, cost = tavily.search("k", "q", 5, "basic")
    assert len(hits) == 1 and cost == 1 and "include_images" not in seen[-1]

    (hits, images), cost = tavily.search_with_images("k", "q", 5, "basic")
    assert seen[-1]["include_images"] is True and seen[-1]["include_image_descriptions"] is True
    assert [i.as_dict() for i in images] == [
        {"url": "https://img.test/1.jpg", "description": "sway bar link"},
        {"url": "https://img.test/2.jpg", "description": ""},
    ]


def test_router_images_prefer_picture_providers_and_cache_separately():
    class PictureAdapter(FakeAdapter):
        supports_images = True

        def search_with_images(self, secret, query, n, depth):
            self._go(secret)
            return (
                [SearchHit("hit", "https://e.test/1", "s")],
                [SearchImage("https://i.test/p.jpg", "d")],
            ), 1

    adapters = {n: FakeAdapter(n) for n in ("firecrawl", "exa", "linkup")}
    adapters["tavily"] = PictureAdapter("tavily")
    tokens = [tok("exa", "e"), tok("tavily", "t")]
    router, *_ = make(tokens, adapters=adapters)

    deep = router.search("q", 5, "deep", images=True)  # deep order starts with exa
    assert deep["provider"] == "tavily"
    assert deep["images"] == [{"url": "https://i.test/p.jpg", "description": "d"}]

    plain = router.search("q", 5, "deep")
    assert plain["provider"] == "exa" and "images" not in plain and plain["cached"] is False
    assert router.search("q", 5, "deep", images=True)["cached"] is True


def test_providers_without_pictures_still_answer_image_searches():
    router, *_ = make([tok("firecrawl", "f")], ttl=0)
    result = router.search("q", 5, "basic", images=True)
    assert result["provider"] == "firecrawl" and result["images"] == []
