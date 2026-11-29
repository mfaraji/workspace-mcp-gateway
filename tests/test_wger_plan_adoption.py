"""Adopting an existing wger routine into versioned coaching, without changing it."""

from __future__ import annotations

import copy
from datetime import timedelta

from gateway.providers.wger.coaching import snapshot as snap
from tests.test_wger_plan_rebalance import (
    START,
    TODAY,
    all_configs,
    configs,
    key,
    revisions,
    update_weight,
)


def existing_routine(env, user="alice", *, days=2):
    """A routine built by hand in wger (not by the coaching tools), with logged history."""
    client = env.wger.client(f"key-{user}")
    routine = client.post(
        "routine",
        {
            "name": "Hand built",
            "start": START.isoformat(),
            "end": (START + timedelta(days=84)).isoformat(),
        },
    )
    made = {"routine": routine["id"], "days": [], "entries": []}
    for order in range(1, days + 1):
        day = client.post("day", {"routine": routine["id"], "name": f"Day {order}", "order": order})
        slot = client.post("slot", {"day": day["id"], "order": 1})
        entry = client.post(
            "slot-entry", {"slot": slot["id"], "exercise": order, "order": 1, "type": "normal"}
        )
        for kind, value in (("sets", 3), ("weight", "60"), ("repetitions", "8")):
            client.post(
                f"{kind}-config",
                {
                    "slot_entry": entry["id"],
                    "iteration": 1,
                    "value": value,
                    "operation": "r",
                    "step": "na",
                    "repeat": True,
                },
            )
        made["days"].append(day["id"])
        made["entries"].append(entry["id"])
    world = env.world(user)
    world.add_log(
        START.isoformat(),
        1,
        8,
        60,
        routine=routine["id"],
        slot_entry=made["entries"][0],
        iteration=1,
    )
    return made


def save_strategy(env, user="alice"):
    return env.call(
        "save_coaching_strategy",
        user,
        expected_version=0,
        idempotency_key=key(),
        reason="goals",
        training_strategy={"frequency_per_week": 3},
    )


def adopt(env, rid, *, user="alice", expected=0, **extra):
    body = {
        "routine_id": rid,
        "expected_plan_version": expected,
        "adopt_existing": True,
        "reason": "start coaching this routine",
        "idempotency_key": key(),
        **extra,
    }
    return env.call("rebalance_workout_plan", user, **body)


def wger_state(env, user="alice"):
    world = env.world(user)
    return (
        copy.deepcopy(world.routines),
        copy.deepcopy(world.days),
        copy.deepcopy(world.slots),
        copy.deepcopy(world.entries),
        all_configs(env, user),
        copy.deepcopy(world.logs),
    )


def test_adopting_records_the_routine_as_version_one_and_changes_nothing_in_wger(env):
    made = existing_routine(env)
    strategy = save_strategy(env)
    before = wger_state(env)
    calls = len(env.wger.calls)

    out = adopt(env, made["routine"], strategy_version=1)

    assert out["status"] == "adopted"
    assert (out["previous_version"], out["new_version"]) == (0, 1)
    assert out["adopted"] == {
        "routine_name": "Hand built",
        "days": 2,
        "slots": 2,
        "entries": 2,
        "configs": 6,
    }
    assert out["applied_changes"][0]["operation"] == "adopt_existing"
    assert out["before_after_diff"] == []
    # nothing was written to wger: same routine, days, slots, entries, configs and logs
    assert wger_state(env) == before
    assert not [c for c in env.wger.calls[calls:] if c.method != "GET"]

    # the plan is now tracked, linked to the strategy, and the baseline is the historical snapshot
    ctx = env.call("get_coaching_context", "alice", include=["plan"])["plan"]
    assert ctx["routine_id"] == made["routine"]
    assert (ctx["plan_version"], ctx["tracked"]) == (1, True)
    assert ctx["strategy_id"] == strategy["strategy_id"] and ctx["strategy_version"] == 1
    [revision] = revisions(env)
    assert revision["operation"] == "adopt" and revision["version"] == 1
    assert revision["reason"] == "start coaching this routine"
    snapshot = revision["snapshot_after"]
    assert [d["id"] for d in snapshot["days"]] == made["days"]  # ids are the existing ones
    assert [e["id"] for _d, _s, e in snap.all_entries(snapshot)] == made["entries"]
    first = snapshot["days"][0]["slots"][0]["entries"][0]
    assert [r["value"] for r in first["configs"]["weight"]] == [60.0]
    assert revision["baseline_snapshot"] == snapshot


def test_a_dry_run_shows_what_would_be_recorded_and_writes_nothing(env):
    made = existing_routine(env)
    docs = dict(env.docs())
    out = adopt(env, made["routine"], dry_run=True)
    assert out["status"] == "preview" and out["adopted"]["entries"] == 2
    assert out["new_version"] == 0
    assert env.docs() == docs  # no plan, revision or idempotency document
    assert head_missing(env)


def head_missing(env):
    return not [k for k in env.docs() if "coach_plan" in k]


def test_adoption_needs_no_artificial_change_and_later_rebalances_build_on_it(env):
    made = existing_routine(env)
    adopt(env, made["routine"])
    entry = made["entries"][0]
    assert configs(env, entry, "weight") == {1: "60"}  # the prescription was not touched
    out = env.call(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=1,
        reason="add 5kg",
        changes=[update_weight(entry, 65)],
        idempotency_key=key(),
    )
    assert (out["previous_version"], out["new_version"]) == (1, 2)
    assert configs(env, entry, "weight") == {1: "60", 8: "65"}  # iteration 1 stays the baseline
    back = env.call(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=2,
        reason="undo",
        rollback_to_version=1,
        idempotency_key=key(),
    )
    assert back["status"] == "applied" and configs(env, entry, "weight") == {1: "60"}


def test_retrying_with_the_same_key_returns_the_first_result(env):
    made = existing_routine(env)
    idem = key()
    adopt(env, made["routine"], idempotency_key=idem)
    again = adopt(env, made["routine"], idempotency_key=idem)
    assert again["status"] == "already_applied" and again["new_version"] == 1
    assert len(revisions(env)) == 1


def test_a_retry_after_the_idempotency_record_is_gone_is_still_recognised(env):
    made = existing_routine(env)
    idem = key()
    adopt(env, made["routine"], idempotency_key=idem)
    for doc_key in [k for k in env.docs() if "coach_idem" in k]:
        env.cluster.collection_.docs.pop(doc_key)
    again = adopt(env, made["routine"], idempotency_key=idem)
    assert again["status"] == "already_applied"
    assert len(revisions(env)) == 1


def test_the_same_key_for_a_different_request_is_refused(env):
    made = existing_routine(env)
    idem = key()
    adopt(env, made["routine"], idempotency_key=idem)
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=0,
        adopt_existing=True,
        reason="a different reason",
        idempotency_key=idem,
    )
    assert err.error_code == "invalid_input"


def test_optimistic_concurrency_a_second_adoption_cannot_win(env):
    made = existing_routine(env)
    adopt(env, made["routine"])
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=0,
        adopt_existing=True,
        reason="me too",
        idempotency_key=key(),
    )
    assert err.error_code == "version_conflict"
    # asking for the right version still refuses: it is already tracked
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=1,
        adopt_existing=True,
        reason="again",
        idempotency_key=key(),
    )
    assert err.error_code == "invalid_input" and "already tracked" in str(err)
    assert len(revisions(env)) == 1


def test_two_writers_racing_to_adopt_one_commits_and_the_other_is_told(env):
    made = existing_routine(env)
    args = {
        "routine_id": made["routine"],
        "expected_plan_version": 0,
        "adopt_existing": True,
        "reason": "x",
    }
    first = env.call("rebalance_workout_plan", "alice", **args, idempotency_key=key())
    other = {**args, "reason": "a different writer"}
    err = env.error("rebalance_workout_plan", "alice", **other, idempotency_key=key())
    assert first["status"] == "adopted" and err.error_code == "version_conflict"
    # the very same request under a fresh key is recognised as already done
    same = env.call("rebalance_workout_plan", "alice", **args, idempotency_key=key())
    assert same["status"] == "already_applied"
    assert len(revisions(env)) == 1


def test_a_live_lease_blocks_adoption_instead_of_racing_it(env):
    made = existing_routine(env)
    adopt(env, made["routine"])  # tracked now; simulate another writer holding the lease
    from gateway.providers.wger.coaching import plan_store, store

    ident = plan_store.plan_id(_ctx(env), made["routine"])
    doc_key = next(k for k in env.docs() if str(ident) in k)
    doc, cas = env.cluster.collection_.docs[doc_key]
    doc["pending"] = {
        "version": 2,
        "request_fingerprint": "x",
        "lease_expires_at": store.iso(store.now() + timedelta(seconds=60)),
        "undo": [],
    }
    env.cluster.collection_.docs[doc_key] = (doc, cas)
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=1,
        reason="x",
        changes=[update_weight(made["entries"][0], 70)],
        idempotency_key=key(),
    )
    assert err.error_code == "in_progress"


def _ctx(env):
    from types import SimpleNamespace

    return SimpleNamespace(user_id=env.users["alice"])


def test_an_unknown_strategy_version_is_refused_and_nothing_is_recorded(env):
    made = existing_routine(env)
    err = env.error(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=0,
        adopt_existing=True,
        strategy_version=7,
        reason="x",
        idempotency_key=key(),
    )
    assert err.error_code == "invalid_input"
    assert revisions(env) == [] and head_missing(env)
    # and the key is free again once the problem is fixed
    assert adopt(env, made["routine"])["status"] == "adopted"


def test_logs_and_history_survive_adoption(env):
    made = existing_routine(env)
    world = env.world("alice")
    logs = copy.deepcopy(world.logs)
    adopt(env, made["routine"])
    assert world.logs == logs
    perf = env.call("get_coaching_context", "alice", include=["performance"])
    assert perf["performance"]["totals"]["sets"] == 1


def test_adopting_someone_elses_or_a_missing_routine_is_not_found(env):
    mine = existing_routine(env, "alice")
    for rid, user in ((mine["routine"], "bob"), (9999, "alice")):
        err = env.error(
            "rebalance_workout_plan",
            user,
            routine_id=rid,
            expected_plan_version=0,
            adopt_existing=True,
            reason="x",
            idempotency_key=key(),
        )
        assert err.error_code == "not_found", user
    assert revisions(env) == []


def test_adoption_is_its_own_request_mode(env):
    made = existing_routine(env)
    base = {
        "routine_id": made["routine"],
        "expected_plan_version": 0,
        "reason": "x",
        "idempotency_key": key(),
    }
    for extra in (
        {"adopt_existing": True, "changes": [update_weight(made["entries"][0], 70)]},
        {"adopt_existing": True, "rollback_to_version": 1},
        {},
    ):
        assert env.error("rebalance_workout_plan", "alice", **base, **extra).error_code == (
            "invalid_input"
        )


def test_an_empty_routine_is_adopted_with_a_warning(env):
    client = env.wger.client("key-alice")
    routine = client.post(
        "routine",
        {
            "name": "Empty",
            "start": START.isoformat(),
            "end": (TODAY + timedelta(days=30)).isoformat(),
        },
    )
    out = adopt(env, routine["id"])
    assert out["status"] == "adopted"
    assert any("no exercises" in w for w in out["validation_warnings"])


def test_a_routine_that_already_ended_is_adopted_with_a_warning(env):
    client = env.wger.client("key-alice")
    routine = client.post(
        "routine",
        {
            "name": "Over",
            "start": (TODAY - timedelta(days=90)).isoformat(),
            "end": (TODAY - timedelta(days=5)).isoformat(),
        },
    )
    out = adopt(env, routine["id"])
    assert any("ended on" in w for w in out["validation_warnings"])


def test_a_user_who_raises_the_tier_is_asked_before_adopting(env, monkeypatch):
    made = existing_routine(env)
    from gateway.providers.base import RiskTier

    monkeypatch.setattr("gateway.access.policy.effective_tier", lambda *_a, **_k: RiskTier.MEDIUM)
    asked = env.call(
        "rebalance_workout_plan",
        "alice",
        routine_id=made["routine"],
        expected_plan_version=0,
        adopt_existing=True,
        reason="x",
        idempotency_key=key(),
    )
    assert asked["status"] == "confirmation_required" and asked["confirmation_token"]
    assert "start tracking this routine" in asked["question"]
    assert revisions(env) == [] and head_missing(env)
