# Changelog

## 1.5.0

- Made illustrated, mobile-friendly exercise-by-exercise workout cards the default for dated workout requests.
- Added exercise graphics, muscle/equipment labels, form cues and YouTube tutorial guidance with URL verification and search-page fallbacks; explicitly forbid invented video links or timestamps.
- Clarified treatment of dates outside a routine, trial loads, rest days, image availability, injury caveats and read-only workout presentation.
- Added `references/workout-presentation.md` and linked it from the entrypoint.

## 1.4.0

- Assessment contract documented in full: every field and enum, a valid assessment-only example,
  `body_composition` baseline with measured/estimated/user_reported provenance (weight and
  circumferences stay in wger), partial-update semantics, plans keeping their linked strategy
  version, and the read-back check after every save.
- Validation errors now name the path, the allowed properties and a "did you mean" hint.

## 1.3.0

- Contracts rewritten from the deployed tools (`references/mcp-contracts.md`): inputs, outputs,
  omitted/null/empty semantics, idempotency, versions, dry runs and errors for all five coaching tools.
- Adoption: an existing routine is brought under version control with `fitness_rebalance_workout_plan`
  `adopt_existing=true` (no tool added; nothing in wger changes).
- Adherence: explicit workout statuses (`upcoming`, `pending`, `in_progress`, `completed`,
  `partially_completed`, `missed`); rates use elapsed workouts only and are `null` when nothing is due.
- Nutrition: targets come from the strategy and the active wger plan even without a food diary; days
  without entries are missing, not zero.
- Plan preview (`dry_run`) returns the complete normalised plan; substituting an exercise with logged
  history keeps the old slot entry and adds a new one.
- Time zone (`timezone`, or `assessment.lifestyle.timezone`) decides "today"; check-ins follow it.

## 1.2.0

- Gateway tools were renamed `wger_*` -> `fitness_*` (mount `/mcp/fitness`): updated the fallback tool list.
- The four high-level tools now exist on the server: documented their contracts (`expected_version`,
  `expected_plan_version`, required `idempotency_key`, `dry_run`, rollback) and added `log_checkin`.

## 1.1.0

- Imported from `fitness-skill-update.zip` (plugin version 1.1.0). Plugin manifests
  (`plugin.json`, `.codex-plugin/`, `.app.json`) were not imported; only the skill.
