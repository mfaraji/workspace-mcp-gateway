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
| `fitness_get_coaching_context` | One read of everything needed to judge progress: assessment, goals with their current value, the strategy in effect, the active routine and its `plan_version`, planned vs completed workouts, per-exercise performance (sets, reps, volume, best sets, average RiR, weekly volume), body weight trend and measurements, nutrition targets vs intake, recovery check-ins and earlier decisions. Input: `lookback_days` (7-180, default 28), `include` (sections), `as_of`, `timezone`. |
| `fitness_save_coaching_strategy` | Saves a new immutable **strategy version**: assessment, goals, training/cardio/nutrition/recovery strategy, adjustment rules, review frequency. Sections you omit keep their value, object sections are merged field by field, lists are replaced whole, `clear_sections` removes one. Needs `expected_version`. |
| `fitness_create_workout_plan_batch` | Creates a complete private routine in one call: days (weekdays or in order), exercises with sets, rep range, weight, RiR, rest, supersets (`superset_group`), per-side work (`unilateral`), timed/cardio/distance sets (`reps_unit`), bodyweight work and a per-iteration `progression`. `dry_run` returns the complete normalised plan (see below). |
| `fitness_rebalance_workout_plan` | Applies explicitly requested changes to **future** workouts: `update_prescription`, `update_progression`, `substitute_exercise`, `add_exercise`, `remove_exercise`, `reorder_exercise`, `update_schedule`. Needs `expected_plan_version`. `dry_run` previews the diff, `rollback_to_version` restores an earlier version as a new one, `adopt_existing` brings an existing routine under version control without changing it. |
| `fitness_log_checkin` | One day's recovery check-in (sleep, stress, soreness, energy, resting HR, HRV, steps, notes). wger has nowhere to keep these. |

The strategy, plan and rebalance writes need an `idempotency_key` (a check-in is naturally idempotent). They are LOW tier (they only touch the user's own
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

### Optional fields, null and the MCP layer

An optional field can be left out or sent as `null`; both mean "no value". `null` never erases
anything, at any depth of a strategy update: only `clear_sections` / `clear_fields` remove data. The
published schema lists a field as required only when the model requires it, and a contract test
(`tests/test_wger_coaching_contract.py`) calls the tools through `MCPServer.call_tool` and checks
that, for every `fitness_*` tool, the fields MCP enforces are exactly the fields the schema calls
required. (The MCP SDK validates against a model built from the tool's signature before the gateway
pipeline runs; a `default_factory` field used to be read there as required, and `null` for an
optional list was refused, see `ToolRegistry._build_callable`.)

### Published schemas

`tools/list` publishes each tool's input model through `providers/schema.normalize_schema`: local
`$ref`s are inlined, `anyOf: [X, null]` becomes `type: [X.type, "null"]` (nullable and optional
semantics unchanged), and only a recursive reference stays a `$ref` with one `$defs` entry. Required
fields, enums, limits, patterns, defaults, array `items`, descriptions and `additionalProperties`
are carried over, so the schema accepts exactly what the runtime model accepts. Validation errors
(`invalid_input`) name every failing path, list the allowed properties of an unexpected one with a
close-match hint, and echo only short numbers and rejected enum choices, never free text.

### Assessment and body composition

`assessment` has `demographics`, `experience` (incl. `inactive_months`), `lifestyle` (sleep, daily
steps, stress, timezone), `preferences` (location, equipment, available/preferred weekdays, session
length), `body_composition` and `limitations`. `body_composition` is a dated baseline with
provenance (`source` or per-value `sources`); weight over time stays in wger and circumferences stay
in wger measurement categories, referenced by id. An assessment-only save creates a new immutable
strategy version and changes nothing else; plans keep the `strategy_version` they were linked to
until a rebalance passes a newer one.

### Time zone

"Today" is the user's calendar date. The context takes `timezone` (IANA name); without it the
`assessment.lifestyle.timezone` saved in the strategy is used, else UTC. `window.timezone` and
`window.timezone_source` (`input`, `assessment`, `default`) report which. The same rule decides which
nutrition plan is active, which workouts are due, and the default date of a check-in.

### Workout adherence

Each scheduled training day (from `date-sequence-gym`) gets one status on the user's calendar:
`upcoming` (after today), `pending` (today, nothing logged), `in_progress` (today, some prescribed
sets logged or a session opened), `completed` (every prescribed set has a logged set that day; a day
with no prescription counts when anything was logged), `partially_completed` (an earlier day with some
sets or a session, not all) or `missed` (an earlier day with nothing). Logs of another routine do not
count. `excused` is not supported: wger cannot excuse a workout.

`counts` = `scheduled, upcoming, pending, in_progress, due` (before today), `eligible` (`due` plus
today's workout once completed), `completed, partially_completed, missed`. `completion_rate` =
completed / eligible and `set_completion_rate` = prescribed sets that were logged / prescribed sets,
both over eligible workouts only, and both `null` (not 0) when nothing is eligible. Today's unfinished
workout and future ones never lower a rate.

### Nutrition targets

The context reads the user's wger nutrition plans itself; the strategy need not reference one. A plan
is `active` when the local date is inside `start..end` (the end date included, no end = open), else
`future` or `expired`; only an active plan supplies targets, and the others are listed in
`other_wger_plans`. With several active plans: the one `nutrition_strategy.wger_nutrition_plan_id`
points at, then one that sets a goal, then the latest start, then the latest creation date, then the
id; the rest are named in `warnings`. Per macro, a target the strategy sets wins, an unset macro comes
from the plan, and a macro neither sets is `null`; `target_sources` says which and `target_conflicts`
lists real disagreements. Targets are returned without any food diary. Intake is averaged over days
that have diary entries (any plan); a day without entries is missing (`days_without_entries`), never a
zero-calorie day, and `diary_status` is `no_entries` when none exist.

### Plan preview

`fitness_create_workout_plan_batch` with `dry_run=true` returns `routine` (the body sent to wger),
`schedule` (weekly or sequential, cycle length, iterations, `total_workouts`), `plan[]` (days, the
generated rest days flagged, `slots[]` with a `superset` flag) and, for every exercise, its name,
order, sets, min/max reps and unit, weight and unit, RiR, rest, `unilateral`, `superset_group`, the
stored notes, `progression` and `persisted_configs` (each config row with its wger endpoint, iteration
and value), plus `write_counts`, `planned_writes` and `validation_warnings`. Preview and execution
share the same validation and the same payload builders (`routine_body`, `day_body`, `entry_body`,
`config_writes`), and a test sends the real call and compares every POST with the preview. Nothing is
written and no idempotency key is claimed.

### Adopting an existing routine

`fitness_rebalance_workout_plan` with `adopt_existing=true`, `expected_plan_version=0` and no changes
records a routine the coaching tools have not touched as plan version 1: its current days, slots,
entries and configs (with the existing ids) become the revision snapshot (also kept as
`baseline_snapshot`), linked to `strategy_version` if given. It performs no wger write, so there is
nothing to undo and logs are untouched. It is idempotent (same key, or the same request, returns the
first result), guarded by `expected_plan_version` (a second adoption is `version_conflict`, or
`invalid_input` "already tracked" at the right version) and by the plan lease. `dry_run` previews what
would be recorded. A first rebalance on an untracked routine also stores the pre-change state as
`baseline_snapshot`.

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
  idempotency record and the retry with the same key removes the orphan before rebuilding. If a
  timeout hides whether the routine POST itself was applied, the attempt start is recorded and the
  failure path (or the retry) removes an *empty* routine with this request's name and dates created
  since then; routines with content, other dates or older creation times are never touched.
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
written to). Structural edits are made in place so slot-entry ids stay stable, except where that
would rewrite history; the previous state is kept in the plan revisions. History rules: an exercise
with logged sets is never edited or deleted under its logs. Removing it keeps the entry with 0 sets
from the change on (and drops any later `sets` step that would bring it back); substituting it keeps
the old entry (so earlier weeks and their logs still mean the old exercise) and adds a new entry in
the same slot from the change on, reported as `slot_entry_id` with `replaces_slot_entry_id`. Without
logs a substitution edits the entry in place. Other caveats wger forces: renaming or reordering shows
for earlier weeks; a newly added exercise gets 0 sets before it starts; a rollback recreates a
deleted entry under a new id. `applied_changes` reports the real ids of anything created.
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
