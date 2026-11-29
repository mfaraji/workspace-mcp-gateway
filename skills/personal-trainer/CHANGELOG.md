# Changelog

## 1.2.0

- Gateway tools were renamed `wger_*` -> `fitness_*` (mount `/mcp/fitness`): updated the fallback tool list.
- The four high-level tools now exist on the server: documented their contracts (`expected_version`,
  `expected_plan_version`, required `idempotency_key`, `dry_run`, rollback) and added `log_checkin`.

## 1.1.0

- Imported from `fitness-skill-update.zip` (plugin version 1.1.0). Plugin manifests
  (`plugin.json`, `.codex-plugin/`, `.app.json`) were not imported; only the skill.
