"""fitness_save_coaching_strategy and fitness_log_checkin: versions, merging, idempotency,
concurrency, encryption at rest and isolation."""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta

from couchbase import exceptions as cbx

SECRET_LIMITATION = "left shoulder impingement after surgery"


def key() -> str:
    return str(uuid.uuid4())


def save(env, user="alice", *, expected=0, idem=None, **sections):
    sections.setdefault("reason", "initial assessment")
    return env.call(
        "save_coaching_strategy",
        user,
        expected_version=expected,
        idempotency_key=idem or key(),
        **sections,
    )


FIRST = {
    "assessment": {
        "demographics": {"age_years": 34, "sex": "male", "height_cm": 181},
        "experience": {"level": "intermediate", "years_training": 4},
        "limitations": [{"area": "shoulder", "severity": "mild", "notes": SECRET_LIMITATION}],
    },
    "goals": [
        {"metric": "body_weight", "baseline": 90, "target": 82, "unit": "kg", "priority": 1},
        {"metric": "exercise_e1rm", "exercise_id": 1, "target": 120, "unit": "kg"},
    ],
    "training_strategy": {"frequency_per_week": 4, "split": "upper_lower", "session_minutes": 60},
    "nutrition_strategy": {"calories_kcal": 2400, "protein_g": 180},
    "review_frequency_days": 28,
}


def test_first_save_creates_version_one(env):
    out = save(env, **FIRST)
    assert out["version"] == 1
    assert out["previous_version"] is None
    assert out["status"] == "created"
    assert set(out["changed_sections"]) == {
        "assessment",
        "goals",
        "training_strategy",
        "nutrition_strategy",
        "review_frequency_days",
    }
    assert uuid.UUID(out["strategy_id"])


def test_partial_update_keeps_everything_not_mentioned(env):
    save(env, **FIRST)
    out = save(
        env,
        expected=1,
        reason="raise protein",
        nutrition_strategy={"protein_g": 200},
        assessment={"experience": {"years_training": 5}},
    )
    assert (out["version"], out["previous_version"], out["status"]) == (2, 1, "updated")
    assert set(out["changed_sections"]) == {"nutrition_strategy", "assessment"}
    ctx = env.call("get_coaching_context", "alice", include=["strategy", "profile", "goals"])
    assert ctx["strategy"]["nutrition_strategy"]["protein_g"] == 200
    assert ctx["strategy"]["nutrition_strategy"]["calories_kcal"] == 2400  # merged, not replaced
    assert ctx["strategy"]["training_strategy"]["split"] == "upper_lower"
    assert ctx["profile"]["experience"] == {
        "level": "intermediate",
        "years_training": 5.0,
        "currently_training": None,
        "inactive_months": None,
        "notes": None,
    }
    assert ctx["profile"]["limitations"][0]["area"] == "shoulder"
    assert len(ctx["goals"]) == 2


def test_lists_are_replaced_and_sections_can_be_cleared(env):
    save(env, **FIRST)
    save(
        env,
        expected=1,
        reason="one goal",
        goals=[{"metric": "weekly_sessions", "target": 4}],
        clear_sections=["nutrition_strategy"],
    )
    ctx = env.call("get_coaching_context", "alice", include=["goals", "strategy"])
    assert [g["metric"] for g in ctx["goals"]] == ["weekly_sessions"]
    assert ctx["strategy"]["nutrition_strategy"] is None


def test_clearing_and_setting_a_section_together_is_refused(env):
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="x",
        nutrition_strategy={"protein_g": 1},
        clear_sections=["nutrition_strategy"],
    )
    assert err.error_code == "invalid_input"


def test_history_is_immutable(env):
    save(env, **FIRST)
    v1_docs = {
        k: json.dumps(v, sort_keys=True) for k, v in env.docs().items() if "coach_strategy_v" in k
    }
    save(env, expected=1, reason="change", nutrition_strategy={"protein_g": 210})
    after = {
        k: json.dumps(v, sort_keys=True) for k, v in env.docs().items() if "coach_strategy_v" in k
    }
    assert len(after) == 2
    for k, doc in v1_docs.items():
        assert after[k] == doc  # version 1 was not touched by version 2


def test_expected_version_must_match(env):
    save(env, **FIRST)
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="stale",
        goals=[{"metric": "weekly_sessions", "target": 3}],
    )
    assert err.error_code == "version_conflict"
    assert "expected_version=1" in str(err)


def test_same_idempotency_key_replays_without_a_new_version(env):
    idem = key()
    first = save(env, idem=idem, **FIRST)
    again = save(env, idem=idem, **FIRST)
    assert again["status"] == "already_applied"
    assert (again["version"], again["strategy_id"]) == (first["version"], first["strategy_id"])
    assert len([k for k in env.docs() if "coach_strategy_v" in k]) == 1


def test_replay_still_works_when_the_idempotency_record_is_gone(env):
    idem = key()
    save(env, idem=idem, **FIRST)
    for doc_key in [k for k in env.cluster.collection_.docs if "coach_idem" in k]:
        del env.cluster.collection_.docs[doc_key]
    again = save(env, idem=idem, **FIRST)
    assert again["status"] == "already_applied"
    assert again["version"] == 1


def test_same_key_with_a_different_request_is_refused(env):
    idem = key()
    save(env, idem=idem, **FIRST)
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=1,
        idempotency_key=idem,
        reason="other",
        nutrition_strategy={"protein_g": 1},
    )
    assert err.error_code == "invalid_input"
    assert "different request" in str(err)


def test_saving_the_same_content_again_creates_no_version(env):
    save(env, **FIRST)
    out = save(env, expected=1, reason="same", nutrition_strategy={"protein_g": 180})
    assert out["status"] == "unchanged"
    assert out["version"] == 1
    assert len([k for k in env.docs() if "coach_strategy_v" in k]) == 1


def test_two_writers_with_the_same_expected_version_cannot_both_win(env):
    save(env, **FIRST)
    results = []
    for name in ("one", "two"):
        try:
            results.append(
                save(
                    env, expected=1, reason=name, nutrition_strategy={"protein_g": 190 + len(name)}
                )
            )
        except Exception as exc:  # noqa: BLE001
            results.append(exc)
    assert results[0]["version"] == 2
    assert getattr(results[1], "error_code", None) == "version_conflict"


def test_a_writer_that_loses_the_race_for_the_next_version_gets_a_conflict(env, monkeypatch):
    from gateway.providers.wger.coaching import strategy

    save(env, **FIRST)
    real = strategy.load_head
    calls = {"n": 0}

    def racing(ctx):
        head, cas = real(ctx)
        calls["n"] += 1
        if calls["n"] == 1:  # another writer commits version 2 right after we read version 1
            save(env, expected=1, reason="other writer", nutrition_strategy={"protein_g": 111})
        return head, cas

    monkeypatch.setattr(strategy, "load_head", racing)
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=1,
        idempotency_key=key(),
        reason="mine",
        nutrition_strategy={"protein_g": 150},
    )
    assert err.error_code == "version_conflict"
    monkeypatch.setattr(strategy, "load_head", real)
    ctx = env.call("get_coaching_context", "alice", include=["strategy"])
    assert ctx["strategy"]["version"] == 2
    assert ctx["strategy"]["nutrition_strategy"]["protein_g"] == 111  # the winner, intact


def test_a_writer_that_stopped_before_updating_the_head_is_rolled_forward(env):
    save(env, **FIRST)
    coll = env.cluster.collection_
    real_replace = coll.replace
    state = {"fail": True}

    def flaky(key_, value, options=None):
        if state["fail"] and "::coach_strategy::" in key_:
            state["fail"] = False
            raise cbx.CasMismatchException()  # a reader finished our head update meanwhile
        return real_replace(key_, value, options)

    coll.replace = flaky
    out = save(env, expected=1, reason="second", nutrition_strategy={"protein_g": 175})
    assert out["version"] == 2
    ctx = env.call("get_coaching_context", "alice", include=["strategy"])
    assert ctx["strategy"]["version"] == 2


def test_assessment_is_encrypted_at_rest_and_nothing_personal_is_plain(env):
    save(env, **FIRST)
    blob = json.dumps(env.docs())
    assert SECRET_LIMITATION not in blob
    assert "intermediate" not in blob
    assert "assessment_enc" in blob
    # the plain parts stay queryable
    assert "upper_lower" in blob


def test_personal_identifiers_and_ownership_cannot_be_supplied(env):
    for extra in ({"name": "Ann"}, {"email": "a@b.c"}, {"owner_user_id": str(uuid.uuid4())}):
        err = env.error(
            "save_coaching_strategy",
            "alice",
            expected_version=0,
            idempotency_key=key(),
            reason="x",
            goals=[{"metric": "weekly_sessions", "target": 3}],
            **extra,
        )
        assert err.error_code == "invalid_input"
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="x",
        assessment={"demographics": {"birthdate": "1990-01-01"}},
    )
    assert err.error_code == "invalid_input"


def test_goal_references_are_validated(env):
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="x",
        goals=[{"metric": "exercise_e1rm", "target": 100}],
    )
    assert err.error_code == "invalid_input"
    assert "exercise_id" in str(err)


def test_users_are_isolated(env):
    save(env, "alice", **FIRST)
    bob = env.call(
        "get_coaching_context", "bob", include=["strategy", "profile", "goals", "decisions"]
    )
    assert bob["strategy"] is None and bob["profile"] is None and bob["goals"] is None
    assert bob["data_quality"]["strategy"]["status"] == "missing"
    # bob starts at version 0 regardless of alice
    out = save(env, "bob", reason="mine", goals=[{"metric": "weekly_sessions", "target": 3}])
    assert out["version"] == 1
    assert (
        out["strategy_id"]
        != save(env, "alice", expected=1, reason="r", nutrition_strategy={"protein_g": 1})[
            "strategy_id"
        ]
    )


def test_without_capella_the_tool_says_so_and_wger_is_untouched(env_without_capella):
    env = env_without_capella
    err = env.error(
        "save_coaching_strategy",
        "alice",
        expected_version=0,
        idempotency_key=key(),
        reason="x",
        goals=[{"metric": "weekly_sessions", "target": 3}],
    )
    assert err.error_code == "storage_not_configured"
    assert env.wger.writes() == []


def test_unauthenticated_calls_are_refused(env):
    err = env.error(
        "save_coaching_strategy",
        None,
        expected_version=0,
        idempotency_key=key(),
        reason="x",
        goals=[{"metric": "weekly_sessions", "target": 3}],
    )
    assert err.error_code == "unauthorized"


def test_audit_never_records_the_assessment_or_reason(env):
    save(env, reason="private reason text", **{k: v for k, v in FIRST.items()})
    summary = env.audits[-1].input_summary
    assert "private reason" not in summary and SECRET_LIMITATION not in summary
    assert "expected_version=0" in summary


# --- check-ins -----------------------------------------------------------------------------------


def checkin(env, user="alice", **values):
    return env.call("log_checkin", user, **values)


def test_checkin_merges_into_the_same_day_and_encrypts_notes(env):
    today = date.today().isoformat()
    first = checkin(env, sleep_hours=6.5, stress=4, notes="private worry about work")
    assert first["created"] is True and first["has_notes"] is True
    second = checkin(env, soreness=3)
    assert second["updated"] is True
    assert (second["sleep_hours"], second["stress"], second["soreness"]) == (6.5, 4, 3)
    assert "private worry" not in json.dumps(env.docs())
    ctx = env.call("get_coaching_context", "alice", include=["recovery"])
    entry = ctx["recovery"]["recent_entries"][-1]
    assert entry["date"] == today and entry["notes"] == "private worry about work"


def test_checkin_retry_changes_nothing_and_missing_values_stay_missing(env):
    checkin(env, sleep_hours=7)
    again = checkin(env, sleep_hours=7)
    assert (again["created"], again["updated"]) == (False, False)
    ctx = env.call("get_coaching_context", "alice", include=["recovery"])
    assert ctx["recovery"]["average"]["stress"] is None  # never logged: null, not 0
    assert ctx["recovery"]["values_recorded"]["stress"] == 0
    assert ctx["recovery"]["average"]["sleep_hours"] == 7.0


def test_checkin_can_clear_a_value_and_zero_is_kept(env):
    checkin(env, steps=0, stress=2)
    out = checkin(env, clear_fields=["stress"])
    assert "stress" not in out and out["steps"] == 0


def test_checkin_validation(env):
    assert env.error("log_checkin", "alice").error_code == "invalid_input"
    future = (date.today() + timedelta(days=5)).isoformat()
    assert env.error("log_checkin", "alice", day=future, stress=2).error_code == "invalid_input"
    assert env.error("log_checkin", "alice", stress=9).error_code == "invalid_input"


def test_checkins_are_private_to_their_owner(env):
    checkin(env, "alice", stress=5)
    ctx = env.call("get_coaching_context", "bob", include=["recovery"])
    assert ctx["recovery"] is None
    assert ctx["data_quality"]["recovery"]["status"] == "missing"


def test_checkin_audit_records_no_values(env):
    checkin(env, sleep_hours=5, notes="secret")
    assert env.audits[-1].input_summary == ""
