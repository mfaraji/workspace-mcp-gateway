# MCP workflow and contracts

The Fitness server (`/mcp/fitness`; every tool is prefixed `fitness_`) has five high-level coaching tools. Prefer them to the single-record tools listed at the end. Always read the live tool schema first: if a tool or field below is not offered, say so instead of guessing. Never call a tool the connected server does not expose.

## Rules that apply to every coaching tool

- **Optional means optional.** Leave a field out, or send `null`: both mean "no value" (the default). An empty list is the same as leaving a list out, except where noted. Only `clear_sections` / `clear_fields` remove stored data; `null` never erases anything, at any depth.
- **Required on every write:** `idempotency_key` (a fresh UUID per *new* request). Reuse the same key only to retry the identical request after an error or lost reply: you get the first result back with `status: "already_applied"`, never a second write. A different request with a used key is `invalid_input`.
- **Versions are optimistic locks.** `expected_version` (strategy) and `expected_plan_version` (plan) must be what the last read said. A `version_conflict` means: call `fitness_get_coaching_context` again, re-evaluate, then retry with the new version and a new key. `in_progress` means another change is running: wait a few seconds and retry the same request.
- **Dry runs.** `dry_run=true` validates and previews exactly what a real call would store, writes nothing and does not use up the key. A preview is not a saved change: never report it as done.
- **Time zone.** "Today" is the user's calendar date. Pass `timezone` (IANA name, e.g. `America/Toronto`) or save it once in the assessment (`assessment.lifestyle.timezone`); otherwise UTC is used and `window.timezone_source` says `default`. Mention it if a day boundary matters.
- **Missing is not zero.** `null` / absent means no data; `0` means a recorded zero. Never turn one into the other, and say how much data backs a number (`data_quality`, counts).
- **Confirmation.** If a call returns `confirmation_required`, show the `question`, wait for an explicit yes, then repeat the same arguments plus the `confirmation_token`. Never show the token.
- **Errors you can act on:** `invalid_input` (the message lists every problem; fix them all), `not_found` (wrong id, or not the user's), `version_conflict`, `in_progress`, `storage_not_configured` (the coaching store is off: fall back as below), `not_connected` (the user must connect their wger key).

## fitness_get_coaching_context (read)

Input (all optional): `lookback_days` (7-180, default 28), `include` (any of `profile, goals, strategy, plan, adherence, performance, body, nutrition, recovery, decisions`; default all), `as_of` (date-time; default now), `timezone`.

Output: `as_of`, `window` (`start`, `end`, `lookback_days`, `weight_unit`, `timezone`, `timezone_source`), one object per requested section (or `null`), and `data_quality[section]` = `status` (`ok | missing | stale | unavailable | not_requested`), `last_recorded`, `age_days`, `reason`. One failing source marks only its section `unavailable`.

- **plan:** `routine_id`, `plan_version` (0 = not tracked yet), `tracked`, `strategy_id`, `strategy_version`, `current_iteration`, `days[]` with `exercises[]` (ids, names, the prescription in force on the next occurrence).
- **adherence:** `counts` = `scheduled, upcoming, pending, in_progress, due, eligible, completed, partially_completed, missed`; `completion_rate` (completed / eligible), `set_completion_rate` (prescribed sets that were logged), `missed_dates`, `unplanned_training_days`, `weekly[]`, `workouts[]` (date, day, `status`, `planned_sets`, `logged_sets`). Rules:
  - Statuses: `upcoming` (after today), `pending` (today, nothing logged yet), `in_progress` (today, some sets or an open session), `completed` (every prescribed set logged that day), `partially_completed` (an earlier day with some sets or a session but not all), `missed` (an earlier day with nothing). `excused` does not exist: a skipped day is `missed`.
  - Only elapsed workouts count: `eligible` = scheduled before today plus today's workout once completed. Today's unfinished workout and future ones never lower a rate. With nothing eligible both rates are `null`: say "nothing due yet", never 0%.
- **nutrition:** `targets` per macro with `target_sources` (`strategy` or `wger_plan`), `target_conflicts`, `wger_plan` (the active plan: `plan_id`, dates, `state`), `other_wger_plans` (future/expired/overlapping), `warnings`, `diary_status` (`logged | no_entries`), `days_logged`, `days_without_entries`, `average_per_logged_day`, `difference_from_target`.
  - Targets exist without any food diary. A strategy target wins per macro; an unset macro comes from the active wger plan (active = the date is inside `start..end`, the end date included; open-ended if no end). With several active plans the one the strategy references wins, then the one that sets a goal, then the latest start; the others are named in `warnings`.
  - Days without diary entries are missing, not 0 kcal. Averages are over logged days only; judge adherence only when enough days are logged.
- **recovery:** `days_recorded`, `average` per field (`null` if never logged), `values_recorded`, `recent_entries[]`.
- **decisions:** the latest strategy versions and plan revisions with reasons and evidence.

## fitness_save_coaching_strategy (write)

Required: `expected_version` (0 for the first save), `reason`, `idempotency_key`. Optional sections: `assessment` (see below), `goals[]`, `training_strategy`, `cardio_strategy`, `nutrition_strategy` (calories/macros and optional `wger_nutrition_plan_id`), `recovery_strategy`, `adjustment_rules[]`, `review_frequency_days`, `effective_from`, `clear_sections[]`.

Semantics: a section you omit or send `null` stays as it was; fields you pass inside an object section are merged into it; a list (`goals`, `adjustment_rules`, `limitations`, ...) is replaced as a whole; `clear_sections` removes a section entirely (and cannot be combined with setting it). Saving identical content creates no new version (`status: "unchanged"`). Output: `strategy_id`, `version`, `effective_from`, `previous_version`, `status` (`created | updated | unchanged | already_applied`), `changed_sections`. The assessment is personal data: it is stored encrypted and is never sent to wger. Never put names, emails or exact birthdates in it.

### Assessment fields

The published schema lists every nested property (no `$ref`); an unknown property is rejected with the path, the allowed names and a "did you mean" hint (`age` is not a field: use `age_years`). Every field is optional; send only what you know.

| Object | Fields |
|---|---|
| `demographics` | `age_years` (10-110, whole years), `sex` (`female` \| `male` \| `other`), `height_cm` (>50, <=260) |
| `experience` | `level` (`beginner` \| `novice` \| `intermediate` \| `advanced`), `years_training`, `currently_training` (bool), `inactive_months` (months since regular training, 0 = training now), `notes` |
| `lifestyle` | `occupation_activity` (`sedentary` \| `light` \| `moderate` \| `heavy`), `typical_sleep_hours` (0-16), `typical_daily_steps`, `stress_level` (1-5), `timezone` (IANA), `notes` |
| `preferences` | `training_location` (`commercial_gym` \| `home_gym` \| `minimal_home` \| `outdoors` \| `none`), `equipment_ids[]`, `available_weekdays[]` and `preferred_weekdays[]` (1 = Monday ... 7), `sessions_per_week_max`, `session_minutes_max`, `preferred_exercise_ids[]`, `avoided_exercise_ids[]`, `notes` |
| `body_composition` | `measured_on`, `source` (`measured` \| `estimated` \| `user_reported`), `method`, `weight_kg`, `body_fat_percent`, `lean_mass_kg`, `skeletal_muscle_mass_kg`, `sources{}` (per-value provenance), `measurement_category_ids[]`, `notes` |
| `limitations[]` | `area` (required), `severity` (`mild` \| `moderate` \| `severe`), `avoid_exercise_ids[]`, `avoid_muscle_ids[]`, `notes` |

Objects merge field by field; `limitations` and the id lists replace as a whole. Any body-composition value needs its provenance: set `source` for the reading or `sources.<field>` per value.

**Body composition is a dated baseline, not a time series.** Body weight over time is logged in wger (`fitness_log_body_weight`); circumference measurements live in wger measurement categories, which the assessment only references by id (`measurement_category_ids`). The assessment holds what wger has no place for: body fat, lean and skeletal muscle mass with where each number came from, plus the weight it was taken at. Never copy wger series into it. Scanner and formula results are `estimated`; a number the user states is `user_reported`; a scale or caliper reading you were shown is `measured`.

Example, assessment only (no goals or strategies are sent, so they are untouched):

```json
{
  "expected_version": 1,
  "reason": "Record the baseline assessment",
  "idempotency_key": "assessment-<uuid>",
  "assessment": {
    "demographics": {"age_years": 37, "sex": "male", "height_cm": 178},
    "experience": {"level": "beginner", "currently_training": false, "inactive_months": 30,
                   "notes": "Returning after more than two years sedentary."},
    "lifestyle": {"occupation_activity": "light", "typical_sleep_hours": 7.5,
                  "typical_daily_steps": 6500, "stress_level": 3, "timezone": "America/Toronto"},
    "preferences": {"training_location": "commercial_gym", "available_weekdays": [1, 3, 5, 6],
                    "preferred_weekdays": [1, 3, 5], "session_minutes_max": 60},
    "body_composition": {"measured_on": "2026-11-29", "source": "estimated",
                         "method": "smart scale", "weight_kg": 82.4, "body_fat_percent": 24.5}
  }
}
```

**An assessment-only save** creates a new immutable strategy version (previous versions are never edited), keeps goals, training, cardio, nutrition and recovery strategies, adjustment rules and the review frequency exactly as stored, uses `expected_version` for optimistic concurrency and `idempotency_key` for safe retries, and never touches a workout routine. **Plans keep the `strategy_version` they were linked to** (at creation, adoption or the last rebalance that passed one); a newer strategy version does not move them. To relink, call `fitness_rebalance_workout_plan` with `strategy_version` (a rebalance records it in the new plan revision). Because an assessment-only version changes no training content, relinking is optional.

**Read back** after every save: call `fitness_get_coaching_context` (`include: ["strategy", "profile"]`) and check `strategy.version` equals the returned `version`, the sections you sent are present with the values you meant, and the sections you did not send are unchanged. Report what was verified.

An invalid request returns `invalid_input` listing every problem as `path: reason`, e.g. `assessment.demographics.age: unexpected property (did you mean 'age_years'?); allowed: ...` or `...sex: Input should be 'female', 'male' or 'other' (got 'Male')`. Fix those paths and resend with the same `idempotency_key` (a rejected request never consumed it).

## fitness_log_checkin (write)

All optional: `day` (default today in the user's time zone; not later than tomorrow), `timezone`, `sleep_hours`, `sleep_quality`, `stress`, `soreness`, `energy` (1-5 scales), `resting_hr`, `hrv_ms`, `steps`, `sore_muscle_ids`, `notes` (encrypted), `clear_fields[]`. At least one value is needed. Logging the same day again merges (only what you pass changes), so a retry is safe and no idempotency key is needed. Output: `date`, `created`, `updated`, the stored values, `has_notes`. Ask for recovery data only when useful; never record a guess.

## fitness_create_workout_plan_batch (write)

Required: `name` (max 25 characters), `days[]` (1-14; each `name` max 20 characters, optional `weekday` 1-7 - give every day one or none -, `is_rest`, `description`, `exercises[]`), `idempotency_key`. Optional: `description`, `start_date` (default today), `end_date` (default 12 weeks, max 120 days), `strategy_id` + `strategy_version` (together; must exist), `dry_run`. Exercise: `exercise_id` (real catalog id), `order`, `sets`, `min_reps`, `max_reps`, `reps_unit` (`repetitions`, `seconds`, `minutes`, `meters`, ..., `until_failure`), `weight` + `weight_unit` (omit both for bodyweight; unit defaults to the profile's), `rir` (0.5 steps), `rest_seconds`, `notes`, `entry_type`, `superset_group` (same label on one day = one superset), `unilateral` (adds "per side"), `progression[]` (`effective_iteration` >= 2, then any of sets/min_reps/max_reps/weight/rir/rest_seconds).

Always do a `dry_run` first and show the user the result before creating. The preview returns the full normalised plan: `routine`, `schedule` (mode, cycle length, iterations, `total_workouts`), `plan[]` with each day (generated rest days included, `generated_rest_day`), `slots[]` (`superset`) and every exercise with its name, sets, rep range, unit, weight and unit, RIR, rest, `unilateral`, `superset_group`, stored `notes`, `progression` and `persisted_configs` (what is written to wger), plus `write_counts`, `planned_writes` and `validation_warnings`. It is built by the same code that writes, so the real call stores exactly this. A real call returns `routine_id`, `plan_version` (1), `day_ids`, `slot_entry_ids`, `total_workouts`, `validation_warnings`, `status` (`created | already_applied`). If anything fails the new routine is removed again; after a timeout, retry with the same key.

## fitness_rebalance_workout_plan (write)

Required: `routine_id`, `expected_plan_version` (from the context; 0 = untracked), `reason`, `idempotency_key`, plus exactly one of `changes[]`, `rollback_to_version`, or `adopt_existing=true`. Optional: `evidence[]` (`metric`, `observed`, `unit`, `period_days`, `exercise_id`, `note`), `effective_from` (today or later), `strategy_version`, `allow_partial`, `dry_run`.

- **changes:** each has `operation` and the ids it needs: `update_prescription` (`slot_entry_id`, `prescription{sets,min_reps,max_reps,weight,rir,rest_seconds}`), `update_progression` (`slot_entry_id`, `progression[]`; replaces the later steps), `substitute_exercise` (`slot_entry_id`, `exercise_id`, optional `prescription`), `add_exercise` (`day_id`, `exercise_id`, `prescription`, optional `added{...}`), `remove_exercise` (`slot_entry_id`), `reorder_exercise` (`slot_entry_id`, `position`), `update_schedule` (`day_id` and/or `schedule{day_name, day_description, is_rest, weekday, routine_end}`).
- **Future only.** A change starts at the first scheduled workout of that day on or after `effective_from` that has no logged sets; earlier weeks keep their prescription and no log is ever changed. Say which iteration/date applied (`applied_changes[].iteration`, `effective_date`).
- **History is kept.** Removing an exercise that has logged sets keeps it with 0 sets from the change on. Substituting one that has logged sets keeps the old entry for the past and adds a new entry (`applied_changes[].slot_entry_id`, with `replaces_slot_entry_id` = the old one): use the new id from then on. Without history the entry is edited in place and ids stay.
- **All or nothing.** If any change is rejected nothing is applied unless `allow_partial=true`; read `rejected_changes[]` (`index`, `code`, `message`). wger has no transactions: a failure undoes the writes made so far and says so.
- **Adopt an existing routine.** For a routine not created by these tools (`plan_version` 0): `adopt_existing=true`, `expected_plan_version=0`, no `changes`. Nothing in wger changes; the current structure and prescriptions are recorded as plan version 1 (ids and logs untouched) and linked to `strategy_version` if given. Use it before the first rebalance so there is a baseline to roll back to. Do a `dry_run` first; `adopted` shows what would be recorded. Not allowed twice.
- **rollback_to_version=K** restores version K's future prescriptions as a NEW version; history is never rewritten.
- Output: `routine_id`, `previous_version`, `new_version`, `effective_from`, `applied_changes[]`, `rejected_changes[]`, `before_after_diff[]`, `validation_warnings[]`, `adopted`, `status` (`preview | applied | adopted | rejected | unchanged | already_applied`). Always read back and confirm with `get_coaching_context` before saying a change is saved.

## If a coaching tool is missing

Use the single-record tools, inspect before writing and read back after: a call may have succeeded even if its response was lost. Never blindly repeat inserts.

- Profile: fitness_get_profile, fitness_update_user_profile. Read the unit first; do not invent a birthdate.
- Exercise: fitness_search_exercises_batch (max 10 queries per call), fitness_search_exercises, fitness_get_exercise. Resolve real catalog ids.
- Routine: fitness_list_routines, fitness_get_routine, fitness_get_workout_for_date, fitness_create_routine, fitness_add_routine_day, fitness_add_exercise_with_sets, fitness_set_slot_entry_config. Do not recreate a matching plan; never delete without approval.
- Logging: fitness_log_set, fitness_log_workout_session, fitness_list_workout_logs, fitness_list_workout_sessions. Pass `routine_id`, `slot_entry_id` and `iteration` when known; log only reported sets; correct a log with the update tool.
- Progress: fitness_get_weekly_summary, fitness_get_exercise_history, fitness_get_personal_records, fitness_get_volume_trend, fitness_compare_periods. Use the totals as given.
- Weight and measurements: fitness_get_body_weight_history, fitness_log_body_weight, fitness_list_measurement_categories, fitness_list_measurements, fitness_log_measurement.
- Nutrition: fitness_list_nutrition_plans, fitness_get_nutrition_plan, fitness_create_nutrition_plan, fitness_update_nutrition_plan, fitness_get_nutrition_summary, fitness_search_ingredients, fitness_log_ingredient, fitness_list_log_items.

Distinguish proposed, previewed, saved and verified. Stop on unresolved ambiguity or access errors. Do not fabricate tool responses or schedule recurring work unless supported and asked.
