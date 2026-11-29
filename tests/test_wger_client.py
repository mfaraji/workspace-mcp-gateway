"""wger HTTP client: auth, error mapping, pagination."""

from __future__ import annotations

from datetime import date, datetime

import httpx
import pytest

from gateway.providers.registry import ToolError
from gateway.providers.wger.client import WgerClient, _clean_params
from tests.wger_fakes import BASE, KEY, FakeWger


def test_request_hits_api_v2_with_token_header_and_trailing_slash():
    fake = FakeWger()
    fake.on("GET", "userprofile", {"username": "ann"})
    assert fake.client().get("userprofile") == {"username": "ann"}
    assert fake.calls[0].path == "userprofile"


def test_none_params_dropped_and_values_serialised():
    params = _clean_params(
        {
            "a": None,
            "b": True,
            "c": date(2026, 1, 2),
            "d": datetime(2026, 1, 2, 3, 4),
            "e": [1, 2, 3],
            "f": 0,
        }
    )
    assert params == {
        "b": "true",
        "c": "2026-01-02",
        "d": "2026-01-02T03:04:00",
        "e": "1,2,3",
        "f": "0",
    }


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "invalid_input"),
        (401, "reauth_required"),
        (403, "forbidden"),
        (404, "not_found"),
        (429, "rate_limited"),
        (500, "provider_error"),
        (502, "provider_error"),
    ],
)
def test_status_maps_to_error_code(status, code):
    fake = FakeWger()
    fake.on("GET", "weightentry", {"detail": "nope"}, status=status)
    with pytest.raises(ToolError) as exc:
        fake.client().get("weightentry")
    assert exc.value.error_code == code
    assert KEY not in str(exc.value)


def test_bad_request_carries_wgers_field_errors():
    fake = FakeWger()
    fake.on("POST", "weightentry", {"weight": ["Ensure this value is greater than 20."]}, 400)
    with pytest.raises(ToolError) as exc:
        fake.client().post("weightentry", {"weight": "1"})
    assert "Ensure this value is greater than 20" in str(exc.value)


def test_unauthorized_message_tells_user_where_to_fix_it():
    fake = FakeWger()
    fake.on("GET", "userprofile", {"detail": "Invalid token."}, 401)
    with pytest.raises(ToolError) as exc:
        fake.client().get("userprofile")
    assert "Connections page" in str(exc.value)


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (httpx.ReadTimeout("slow"), "provider_timeout"),
        (httpx.ConnectTimeout("slow"), "provider_timeout"),
        (httpx.ConnectError("down"), "provider_error"),
    ],
)
def test_transport_errors_are_sanitised(raised, code):
    def boom(_request):
        raise raised

    client = WgerClient(BASE, KEY, http=httpx.Client(transport=httpx.MockTransport(boom)))
    with pytest.raises(ToolError) as exc:
        client.get("userprofile")
    assert exc.value.error_code == code
    assert KEY not in str(exc.value)


def test_empty_body_returns_none_and_delete_works():
    fake = FakeWger()
    fake.on("DELETE", "workoutlog/abc", None, 204)
    assert fake.client().delete("workoutlog/abc") is None


def test_non_json_success_is_a_provider_error():
    client = WgerClient(
        BASE,
        KEY,
        http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<"))),
    )
    with pytest.raises(ToolError) as exc:
        client.get("x")
    assert exc.value.error_code == "provider_error"


def _paged(rows, total=None):
    def handler(call):
        limit = int(call.params["limit"])
        offset = int(call.params.get("offset", 0))
        return {"count": total or len(rows), "results": rows[offset : offset + limit]}

    return handler


def test_paginate_collects_across_pages_in_chunks_of_999():
    rows = [{"id": i} for i in range(2500)]
    fake = FakeWger()
    fake.on("GET", "workoutlog", _paged(rows))
    got = fake.client().paginate("workoutlog", 2500)
    assert [r["id"] for r in got] == list(range(2500))
    assert [(c.params["limit"], c.params.get("offset")) for c in fake.calls] == [
        ("999", None),
        ("999", "999"),
        ("502", "1998"),
    ]


def test_paginate_stops_on_short_page_and_respects_limit():
    fake = FakeWger()
    fake.on("GET", "muscle", _paged([{"id": 1}, {"id": 2}], total=50))
    assert len(fake.client().paginate("muscle", 10)) == 2
    assert len(fake.calls) == 1
    assert len(fake.client().paginate("muscle", 1)) == 1


def test_paginate_stops_when_count_reached():
    fake = FakeWger()
    fake.on("GET", "muscle", _paged([{"id": i} for i in range(5)]))
    assert len(fake.client().paginate("muscle", 5)) == 5
    assert len(fake.calls) == 1


def test_paginate_passes_filters():
    fake = FakeWger()
    fake.page("exerciseinfo", [])
    fake.client().paginate("exerciseinfo", 5, name__search="bench", muscles=None)
    assert fake.calls[0].params["name__search"] == "bench"
    assert "muscles" not in fake.calls[0].params
