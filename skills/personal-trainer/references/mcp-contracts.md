# MCP workflow and compatibility

The four planned high-level operations are preferred when actually exposed: get_coaching_context (aggregate reads), save_coaching_strategy (versioned strategy), create_workout_plan_batch (validated idempotent routine creation), rebalance_workout_plan (future-only revision). Use live schemas, not assumed contracts. Check versions, effective dates and dry-run support. Do not call a missing tool or claim its output.

Existing wger fallback tools include:
- Profile: wger_get_profile, wger_update_user_profile. Read unit first; do not invent birthdate.
- Exercise: wger_search_exercises_batch (max 10 queries per call), wger_search_exercises, wger_get_exercise. Resolve real catalog IDs.
- Routine: wger_list_routines, wger_get_routine, wger_get_workout_for_date, wger_create_routine, wger_add_routine_day, wger_add_exercise_with_sets, wger_set_slot_entry_config. Use actual IDs and iteration semantics; inspect current structure before writing. Do not recreate if a matching plan exists.
- Workout logging: wger_log_set, wger_log_workout_session, wger_list_workout_logs, wger_list_workout_sessions. Use routine_id, slot_entry_id and iteration when available; use correct reps_unit and weight_unit. Insert only actual reported sets. Correct existing log with update tool rather than reinserting.
- Progress: wger_get_weekly_summary, wger_get_exercise_history, wger_get_personal_records, wger_get_volume_trend, wger_compare_periods. Use backend aggregates as given; explain coverage.
- Weight/measurements: wger_get_body_weight_history, wger_log_body_weight, wger_list_measurement_categories, wger_list_measurements, wger_log_measurement. Check for duplicate dates and correct units.
- Nutrition: wger_list_nutrition_plans, wger_get_nutrition_plan, wger_create_nutrition_plan, wger_update_nutrition_plan, wger_get_nutrition_summary, wger_search_ingredients, wger_log_ingredient, wger_list_log_items.

Before writes, resolve existing records and user intent. For a retry after an error or tool-call limit, read back first: a call may have succeeded even if its response was lost. Never blindly repeat inserts. Use idempotency keys where supported. On confirmation_required, present the actual question and wait for explicit consent before replaying the exact arguments plus token. Do not surface confirmation tokens. Stop on unresolved ambiguity or access errors. Distinguish proposed, previewed, saved and verified changes. Keep historical workout logs and prescriptions intact. If unsupported, state the limitation and give a safe next step. Do not fabricate tool responses or schedule recurring work unless supported and explicitly requested.
