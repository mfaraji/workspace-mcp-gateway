"""The coaching store's building blocks: deterministic ids, encryption, claims and expiry."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from gateway.providers.base import CallContext
from gateway.providers.registry import ToolError
from gateway.providers.wger.coaching import store


def ctx(user: uuid.UUID | None = None) -> CallContext:
    return CallContext(user_id=user or uuid.uuid4(), external_user_id="u", request_id="r")


def test_ids_are_deterministic_per_user_and_never_collide_across_users():
    a, b = ctx(), ctx()
    assert store.doc_id(a, "plan", 7) == store.doc_id(a, "plan", 7)
    assert store.doc_id(a, "plan", 7) != store.doc_id(a, "plan", 8)
    assert store.doc_id(a, "plan", 7) != store.doc_id(b, "plan", 7)


def test_sealed_values_round_trip_and_hide_the_content(monkeypatch):
    from gateway.crypto.tokens import TokenCipher

    monkeypatch.setattr(store, "get_cipher", lambda: TokenCipher("x" * 43 + "="))
    sealed = store.seal({"limitations": ["left shoulder"]})
    assert "shoulder" not in sealed
    assert store.unseal(sealed) == {"limitations": ["left shoulder"]}


def test_fingerprints_ignore_key_order_but_not_content():
    assert store.fingerprint({"a": 1, "b": [1, 2]}) == store.fingerprint({"b": [1, 2], "a": 1})
    assert store.fingerprint({"a": 1}) != store.fingerprint({"a": 2})


def test_a_claim_is_kept_for_thirty_days_and_a_finished_one_replays(env):
    c = ctx()
    held = store.claim(c, "tool", "key-12345", "fp")
    insert_options = next(iter(env.cluster.collection_.insert_options.values()))
    assert insert_options[0]["expiry"] == store.IDEMPOTENCY_RETENTION == timedelta(days=30)
    store.finish(c, held, {"answer": 42})
    again = store.claim(c, "tool", "key-12345", "fp")
    assert again.result == {"answer": 42}


def test_a_claim_with_a_live_lease_is_in_progress_and_an_expired_one_is_taken_over(env):
    c = ctx()
    store.claim(c, "tool", "key-12345", "fp")
    with pytest.raises(ToolError) as busy:
        store.claim(c, "tool", "key-12345", "fp")
    assert busy.value.error_code == "in_progress"
    env.clock.advance(seconds=store.LEASE_SECONDS + 1)
    taken = store.claim(c, "tool", "key-12345", "fp")
    assert taken.result is None


def test_a_taken_over_claim_hands_back_what_the_dead_attempt_recorded(env):
    c = ctx()
    held = store.claim(c, "tool", "key-12345", "fp")
    store.record_resources(c, held, routine_id=77)
    env.clock.advance(seconds=store.LEASE_SECONDS + 1)
    taken = store.claim(c, "tool", "key-12345", "fp")
    assert taken.leftovers == {"routine_id": 77} and taken.resumed


def test_an_abandoned_claim_can_be_retried_immediately(env):
    c = ctx()
    held = store.claim(c, "tool", "key-12345", "fp")
    store.record_resources(c, held, routine_id=5)
    store.abandon(c, held)
    assert store.claim(c, "tool", "key-12345", "fp").leftovers == {"routine_id": 5}


def test_a_released_claim_leaves_nothing_behind(env):
    c = ctx()
    held = store.claim(c, "tool", "key-12345", "fp")
    store.release(c, held)
    again = store.claim(c, "tool", "key-12345", "other-fingerprint")  # not refused: it is gone
    assert again.result is None


def test_the_same_key_for_another_user_is_a_separate_claim(env):
    store.claim(ctx(), "tool", "key-12345", "fp-a")
    store.claim(ctx(), "tool", "key-12345", "fp-b")  # a different owner: no clash
