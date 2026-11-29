# Fitness (wger) connector

`/mcp/fitness` gives MCP clients the user's workouts, routines, body tracking and food diary,
backed by a [wger](https://wger.de) server. It is part of the one gateway process; there is no
separate service. `/mcp/wger`, the old mount, is a hidden alias that serves the same tools.

## Setup

1. **Pick the server.** `WGER_BASE_URL` (default `https://wger.de`) is deployment-wide, so every
   user shares one wger instance. Set it to your own instance to self-host. Optional
   `WGER_DEFAULT_LANGUAGE` (default `en`) is the language of exercise and food searches.
2. **Each user connects once.** In wger: *Settings → API key*. In the gateway: `/connections` →
   *Fitness (wger)* → **Connect**, paste the key. The gateway checks it against wger
   (`GET /api/v2/userprofile/`), then stores it Fernet-encrypted (the same storage as other
   per-user keys). **Replace API key** and **Disconnect** are on the same card.
3. **Grant the tools** to each OAuth client on `/access`, as for any connector. New tools are
   denied until selected.

The key is only ever handled by the private `/api/wger/*` routes (browser session + CSRF). No
tool accepts or returns it, and it never appears in errors, logs or audit records. A rejected or
revoked key makes tools return `reauth_required`; with no key they return `not_connected`.

## Tools (92)

| Group | Tools |
|---|---|
| Profile | `get_profile` |
| Catalog | `search_exercises`, `search_exercises_batch`, `get_exercise`, `search_exercises_by_filter`, `list_exercise_categories`, `list_muscles`, `list_equipment`, `get_equipment`, `search_ingredients`, `get_ingredient`, `search_ingredient_by_barcode` |
| Workout logs | `log_set`, `list_workout_logs`, `get_workout_log`, `update_workout_log`, `delete_workout_log` |
| Sessions | `log_workout_session`, `list_workout_sessions`, `get_workout_session`, `update_workout_session`, `delete_workout_session` |
| Body weight | `log_body_weight`, `get_body_weight_history`, `update_body_weight_entry`, `delete_body_weight_entry` |
| Measurements | `list/create/get/update/delete_measurement_category`, `list_measurements`, `log_measurement`, `get/update/delete_measurement`, `summarize_measurements`, `log_blood_pressure`, `get_blood_pressure_history` |
| Nutrition | `list/get/create/update/delete_nutrition_plan`, `create_meal`, `get_meal`, `add_meal_ingredient`, `list_ingredient_units`, `log_ingredient`, `list_log_items`, `update_log_item`, `delete_log_item`, `calculate_daily_calories`, `update_user_profile`, `get_nutrition_summary` |
| Routines (read) | `list_routines`, `list_templates`, `list_public_templates`, `get_routine`, `get_workout_for_date`, `list_routine_days`, `get_routine_day`, `list_slots`, `list_slot_entries`, `get_slot_entry`, `list_slot_entry_configs` |
| Routines (write) | `create/update/delete_routine`, `add_routine_day`, `update/delete_routine_day`, `add_slot_to_day`, `update/delete_slot`, `attach_exercise_to_slot`, `update/delete_slot_entry`, `set/update/delete_slot_entry_config`, `add_exercise_with_sets` |
| Analytics | `get_weekly_summary`, `get_exercise_history`, `get_personal_records`, `get_volume_trend`, `compare_periods` |
| Coaching | `get_coaching_context`, `save_coaching_strategy`, `create_workout_plan_batch`, `rebalance_workout_plan`, `log_checkin` |

All names carry the `fitness_` prefix (they were `wger_*` before migration 0013, which also
rewrites stored grants and per-tool tier overrides). A recipe is a meal in wger, so there are no separate recipe
tools. Open Food Facts barcode lookups are not included.

## Coaching tools

Five tools let a client run a whole coaching loop without dozens of calls. They never make
coaching decisions: the model reads data, decides, and the tools store and apply what it asked.

| Tool | What it does |
|---|---|
| `fitness_get_coaching_context` | One read of everything needed to judge progress: assessment, goals with their current value, the strategy in effect, the active routine and its `plan_version`, planned vs completed workouts, per-exercise performance (sets, reps, volume, best sets, average RiR, weekly volume), body weight trend and measurements, nutrition targets vs intake, recovery check-ins and earlier decisions. Input: `lookback_days` (7-180, default 28), `include` (sections), `as_of`. |
| `fitness_save_coaching_strategy` | Saves a new immutable **strategy version**: assessment, goals, training/cardio/nutrition/recovery strategy, adjustment rules, review frequency. Sections you omit keep their value, object sections are merged field by field, lists are replaced whole, `clear_sections` removes one. Needs `expected_version`. |
| `fitness_create_workout_plan_batch` | Creates a complete private routine in one call: days (weekdays or in order), exercises with sets, rep range, weight, RiR, rest, supersets (`superset_group`), per-side work (`unilateral`), timed/cardio/distance sets (`reps_unit`), bodyweight work and a per-iteration `progression`. `dry_run` previews. |
| `fitness_rebalance_workout_plan` | Applies explicitly requested changes to **future** workouts: `update_prescription`, `update_progression`, `substitute_exercise`, `add_exercise`, `remove_exercise`, `reorder_exercise`, `update_schedule`. Needs `expected_plan_version`. `dry_run` previews the diff, `rollback_to_version` restores an earlier version as a new one. |
| `fitness_log_checkin` | One day's recovery check-in (sleep, stress, soreness, energy, resting HR, HRV, steps, notes). wger has nowhere to keep these. |

All four writes need an `idempotency_key`. They are LOW tier (they only touch the user's own
records and can be reverted through plan revisions); raise one on `/access` and the user is asked
first, with a plain-language question.

### Coaching data (Capella)

wger keeps what it models: routines, workout logs, sessions, body weight, measurements and
nutrition. Everything else lives in the gateway's own Capella storage, never in wger:

| Document | Holds |
|---|---|
| `coach_strategy` / `coach_strategy_v` | The strategy head and one **immutable document per version**. The `assessment` (age in years, sex, height, experience, lifestyle, preferences, limitations) is Fernet-encrypted (`assessment_enc`). No names, emails or birthdates are accepted; every model rejects unknown fields. |
| `coach_plan` / `coach_plan_rev` | The head per wger routine and one immutable revision per plan version: reason, evidence, effective date, applied and rejected changes, a before/after diff and the resulting snapshot. |
| `coach_checkin` | One document per month of daily check-ins; notes are encrypted. |
| `coach_idem` | One record per `(tool, idempotency_key)` with the request fingerprint and result (30 days). |

wger records are referenced by id (exercise, muscle, equipment, nutrition plan, measurement
category) and never copied. Documents are owner-scoped like every Capella domain (keys embed the
user, reads verify it, someone else's document is `not_found`), and all access is by key, so no
index is needed. Setup: create scope `CAPELLA_FITNESS_SCOPE` (default `fitness`) with collection
`CAPELLA_FITNESS_COLLECTION` (default `coaching`) in the bucket and give the gateway user access
(`scripts/capella_admin.py check` verifies it). Without Capella the context still returns its
wger sections (the others are `unavailable`) and the write tools return `storage_not_configured`.

### Versions, concurrency and retries

- **Optimistic concurrency.** `expected_version` / `expected_plan_version` must equal the current
  version (read them from the context; `0` for the first strategy, or a routine the coaching tools
  have not touched yet). A mismatch is `version_conflict` and nothing changes. Inserting version
  N+1 is the commit point: two writers cannot both win it.
- **Idempotency.** The same key and request returns the first result with status
  `already_applied` and writes nothing; the same key with a different request is `invalid_input`;
  a request still running is `in_progress`. A retry is also recognised after the idempotency record
  expired, by the fingerprint stored with the version or revision.
- **No transactions in wger.** `create_workout_plan_batch` validates everything first (limits,
  schedule, units, progression arithmetic, every exercise id against the catalog, the strategy
  reference) and reports all problems together. Building the routine is compensated: any failure
  deletes the new routine (wger cascades). If that delete fails too, the routine id stays on the
  idempotency record and the retry with the same key removes the orphan before rebuilding.
- **Rebalance undo journal.** Every wger write of a rebalance records its inverse, persisted to the
  plan head as it grows. A failure replays it backwards; if the process dies, the next request
  replays it once the 5-minute lease runs out. Changes are first run against an in-memory copy
  (nothing written) to find rejections: any rejected change blocks everything unless
  `allow_partial=true`.

### What "future only" means

wger resolves a prescription per routine **iteration** (a week or cycle): a value set at
iteration N holds until a later one replaces it. A change starts at the first iteration of its day
that is scheduled on or after `effective_from` (default today, never in the past) and has no logged
sets yet, so earlier weeks' prescriptions and every logged set stay as they were (logs are never
written to). Structural edits are made in place so slot-entry ids stay stable; the previous state
is kept in the plan revisions. Caveats wger forces: renaming, reordering or substituting an
exercise also shows for earlier weeks (logged sets keep their original exercise); a newly added
exercise gets 0 sets before it starts; removing an exercise that has logs keeps it with 0 sets from
the change on (without logs it is deleted); a rollback recreates a deleted entry under a new id.
Edits made outside these tools are detected and reported as drift; the current wger state is the
starting point.

Days run as an explicit cycle (`fit_in_week` is off): with weekdays, a 7-day cycle starting on the
start date's weekday and padded with rest days; without, the days in the order given. wger limits a
routine to 120 days.

### Missing data, zero and determinism

All aggregates are computed in the gateway from wger records, rounded to two decimals, and the same
data gives the same answer. A metric with no data is `null` and `data_quality` says why (`missing`,
`stale` after 14 days without weight or logs and 7 without diary or check-ins, `unavailable`, or
`not_requested`); `0` only appears when a zero was recorded or counted. Body weight and nutrition
are compared in the wger profile's unit; strength figures are in kilograms.

## Behaviour worth knowing

- **Risk tiers.** Reads run directly. Every `fitness_delete_*` asks the user in chat first (MEDIUM,
  with a plain-language question). Other writes only touch the user's own wger records and run
  directly (LOW); raise any of them per tool on `/access`.
- **Units.** `log_set` and `add_exercise_with_sets` follow the weight unit in the user's wger
  profile when none is given, and refuse rather than guess when it cannot be read. Body weight
  is stored in the profile's unit with no conversion; results say which unit it is.
  `reps_unit` (`seconds`, `meters`, ...) must be set for timed or distance sets.
- **Analytics.** Totals are computed in the gateway from logged sets (up to 5000): volume is
  reps x weight in kg (pounds converted); sets counted in seconds or metres count as sets only.
- **Versions.** Measurements, including blood pressure, need wger 2.7 or newer.
- **Audit.** Calls record tool, outcome and ids/enums/units only. Weights, reps, measurements,
  blood pressure, calories, dates, names, notes and search text are never written. For the coaching
  tools that is ids, versions and flags (never the assessment, goals, reasons, evidence or
  prescriptions); the history that matters lives in the user's own Capella revisions.

## Provenance

wger's own MCP server (`wger-project/mcp-server`) is AGPL-3.0. This connector is an independent
implementation written against wger's public REST API and OpenAPI schema
(`{WGER_BASE_URL}/api/v2/schema`); its tool list was used only as a feature checklist and none
of its code or text was copied.

## Code map

`src/gateway/providers/wger/`: `client.py` (HTTP, per-user key, error mapping), `common.py`
(units, dates, patch bodies, tool registration helper), `service.py` (connect/disconnect), one
module per tool group, `analytics.py`, `metrics.py` (shared log aggregation) and `coaching/`
(`store.py` Capella + idempotency, `strategy.py`, `checkins.py`, `plan_create.py`,
`plan_rebalance.py`, `planner.py` + `applier.py` change engine with undo journal, `plan_store.py`
leases and revisions, `snapshot.py`, `context.py`). Routes: `src/gateway/api/wger.py`. Tests: `tests/test_wger_*.py`
run against a scripted server (`tests/wger_fakes.py`), no network. The coaching tests
(`tests/test_wger_coaching_*.py`, `test_wger_plan_*.py`) run the real tool pipeline over a stateful
in-memory wger (`tests/wger_routine_fake.py`) and the fake Capella cluster (`tests/capella_fakes.py`),
with injectable failures and a controllable clock (`tests/coaching_harness.py`).
