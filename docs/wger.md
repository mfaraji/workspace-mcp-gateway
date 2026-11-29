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

## Tools (87)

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

All names carry the `fitness_` prefix (they were `wger_*` before migration 0013, which also
rewrites stored grants and per-tool tier overrides). A recipe is a meal in wger, so there are no separate recipe
tools. Open Food Facts barcode lookups are not included.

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
  blood pressure, calories, dates, names, notes and search text are never written.

## Provenance

wger's own MCP server (`wger-project/mcp-server`) is AGPL-3.0. This connector is an independent
implementation written against wger's public REST API and OpenAPI schema
(`{WGER_BASE_URL}/api/v2/schema`); its tool list was used only as a feature checklist and none
of its code or text was copied.

## Code map

`src/gateway/providers/wger/`: `client.py` (HTTP, per-user key, error mapping), `common.py`
(units, dates, patch bodies, tool registration helper), `service.py` (connect/disconnect), one
module per tool group, `analytics.py`. Routes: `src/gateway/api/wger.py`. Tests: `tests/test_wger_*.py`
run against a scripted server (`tests/wger_fakes.py`), no network.
