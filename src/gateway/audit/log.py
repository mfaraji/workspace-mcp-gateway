"""Audit logging for tool invocations.

Every tool call writes exactly one audit document (success or failure) to Capella
via the registry wrapper. Each document carries an expiry (``AUDIT_RETENTION_DAYS``,
30 by default), so retention is enforced by the database rather than a cleanup job.
Input summaries are built from a per-tool whitelist so that secrets, file contents,
free-text queries, and full event descriptions are never persisted.

Writes are best-effort and happen on a background thread: an audit failure (or an
unconfigured/unreachable Capella) must never fail or slow down the tool call itself.
"""

from __future__ import annotations

import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import timedelta

from gateway.config import get_settings
from gateway.storage.capella.client import get_client
from gateway.storage.capella.models import utc_now_iso
from gateway.storage.capella.repository import OwnedDocumentRepository

log = logging.getLogger(__name__)

DOC_TYPE = "audit"
SCHEMA_VERSION = 1

# Fields safe to record per tool. Anything not listed is dropped from the summary.
_SAFE_FIELDS: dict[str, set[str]] = {
    "system_get_current_time": {"time_zone"},
    # Apex wealth tools are read-only; balances live in responses, never inputs.
    # Apex tools: the workspace id is safe to record; minted tokens, headers and the
    # Clerk subject are never inputs and are never recorded.
    "apex_list_workspaces": set(),
    "apex_wealth_list_workspaces": set(),
    "apex_create_invoice": {"workspace_id"},
    "apex_create_timesheet": {"workspace_id"},
    "apex_update_invoice_status": {"workspace_id", "invoice_id", "status", "paid_date"},
    "apex_update_timesheet": {"workspace_id"},
    "apex_list_clients": {"workspace_id"},
    # Expenses: ids/enums only — never merchant, amount, notes or file contents.
    "apex_list_expense_categories": {"kind"},
    "apex_create_expense": {"category_id", "workspace_id"},
    "apex_upload_expense_receipt": {"expense_id", "workspace_id"},
    "apex_create_receipt_upload": {"expense_id", "workspace_id"},
    "apex_complete_receipt_upload": {"upload_id"},
    "apex_list_timesheets": {"workspace_id"},
    # Enums and ids only: no dates or amounts (see the spending tools).
    "apex_revenue_summary": {"workspace_id", "period", "currency", "basis", "client_id"},
    "apex_get_last_timesheet": {"workspace_id"},
    "apex_wealth_list_accounts": {"workspace_id"},
    "apex_wealth_get_accounts_summary": {"workspace_id"},
    "apex_wealth_get_investments_summary": {"workspace_id"},
    "apex_wealth_get_positions": {"workspace_id", "account_id", "as_of_date"},
    "apex_wealth_list_manual_holdings": {"workspace_id", "account_id"},
    "apex_wealth_get_net_worth_history": {"workspace_id", "months"},
    # Apex transaction questions: ids, presets and enums only. Merchant/payee text, search
    # text, tags, amounts, dates and the paging cursor are never recorded (`query` is
    # recorded as presence only, below).
    "apex_transactions_find_categories": {"workspace_id"},
    "apex_transactions_list_properties": {"workspace_id"},
    "apex_transactions_find_merchants": {
        "workspace_id",
        "period",
        "direction",
        "category_ids",
        "property_ids",
        "limit",
    },
    "apex_transactions_summarize": {
        "workspace_id",
        "period",
        "direction",
        "category_ids",
        "exclude_category_ids",
        "include_subcategories",
        "account_ids",
        "property_ids",
        "t776_lines",
        "treatments",
        "group_by",
        "compare",
        "limit",
    },
    # Transaction edits: ids, enums and flags only; never merchant, description, tags,
    # amounts, dates or percentages.
    "apex_transactions_list_accounts": {"workspace_id"},
    "apex_transactions_create": {
        "workspace_id",
        "account_id",
        "category_id",
        "property_id",
        "payment_type",
        "is_pending",
        "exclude_from_budget",
    },
    "apex_update_expense": {"workspace_id", "expense_id", "transaction_id", "only_if_missing"},
    "apex_list_unbooked_expenses": {"workspace_id"},
    "apex_list_review_inbox": set(),
    "apex_transactions_update": {
        "workspace_id",
        "transaction_id",
        "category_id",
        "property_id",
        "payment_type",
        "review_status",
        "is_pending",
        "exclude_from_budget",
        "apply_to_merchant",
    },
    # Budgets: the month is a period, not a transaction date.
    "apex_budgets_summarize": {"workspace_id", "month", "budget_line_id", "months"},
    "apex_budgets_annual": {"workspace_id", "year"},
    "apex_list_events": set(),
    "apex_budgets_recommend": {"workspace_id", "lookback_months", "selected"},
    "apex_budgets_save_envelope": {
        "workspace_id",
        "budget_line_id",
        "kind",
        "group",
        "category_ids",
        "rollover_enabled",
        "rollover_resets_annually",
        "effective_month",
        "merge_budget_line_ids",
        "discard_merged_balances",
    },
    "apex_budgets_remove_envelope": {"workspace_id", "budget_line_id", "effective_month"},
    # Vehicle trips: ids, months and the flag only (never purpose, km or dates).
    "apex_reimbursements_list": {"workspace_id"},
    "apex_reimbursements_get": {"workspace_id", "reimbursement_id"},
    "apex_vehicle_list_trips": {"workspace_id", "year", "month"},
    "apex_vehicle_monthly": {"workspace_id", "year"},
    "apex_vehicle_log_trip": {"workspace_id", "is_business"},
    "apex_vehicle_update_trip": {"workspace_id", "trip_id", "is_business"},
    "apex_vehicle_delete_trip": {"workspace_id", "trip_id"},
    # Corporate tax: workspace, year and flags only (never amounts, GIFI figures, notes or files).
    # Business settings: the workspace only (the response holds no identifiers either).
    "apex_get_business_settings": {"workspace_id"},
    "apex_tax_list_years": {"workspace_id"},
    "apex_tax_get_year": {"workspace_id", "year", "compare_with_bookkeeping"},
    "apex_tax_get_line_detail": {"workspace_id", "year", "code"},
    # Category mapping: ids and the line code only (never names, amounts or expenses).
    "apex_list_category_gifi": {"workspace_id"},
    "apex_set_category_gifi": {"workspace_id", "category_id", "gifi_code"},
    "apex_tax_preview_draft": {"workspace_id", "year", "fiscal_year_start", "fiscal_year_end"},
    "apex_tax_import_return": {
        "workspace_id",
        "year",
        "replace",
        "fiscal_year_start",
        "fiscal_year_end",
    },
    "apex_tax_update_year": {"workspace_id", "year", "fiscal_year_start", "fiscal_year_end"},
    "apex_tax_generate_draft": {"workspace_id", "year", "fiscal_year_start", "fiscal_year_end"},
    "apex_tax_create_import_upload": {"workspace_id"},
    "apex_tax_complete_import_upload": {
        "upload_id",
        "year",
        "replace",
        "fiscal_year_start",
        "fiscal_year_end",
    },
    "apex_tax_export_pdf": {"workspace_id", "year"},
    # GST/HST returns: workspace, period dates and the replace flag only (no figures or files).
    "apex_gst_list_periods": {"workspace_id"},
    "apex_gst_get_period": {"workspace_id", "period_end"},
    "apex_gst_import_return": {"workspace_id", "period_end", "replace"},
    "apex_gst_update_period": {"workspace_id", "period_end"},
    "apex_gst_generate_draft": {"workspace_id", "period_start", "period_end"},
    "apex_gst_export_pdf": {"workspace_id", "period_end"},
    "apex_transactions_search": {
        "workspace_id",
        "period",
        "direction",
        "category_ids",
        "account_ids",
        "property_ids",
        "t776_lines",
        "treatments",
        "sort",
        "limit",
        "receipt_status",
        "review_status",
    },
    # Sandbox contract: ids, keys and codes only. Never a decision's text, an intent, an amount, a
    # narrative or a research filter.
    "aim_accounts": set(),
    "aim_reviews": {"account_id", "local_date", "slot"},
    "aim_context": {"account_id", "review_id"},
    "aim_opportunities": {"account_id", "review_id"},
    "aim_journal": {"account_id", "review_id"},
    "aim_decide": {"account_id", "review_id", "key"},
    "aim_preview": {"account_id", "review_id", "decision_id"},
    "aim_submit": {"account_id", "review_id", "decision_id", "preview_id", "key"},
    "aim_status": {"account_id", "key", "order_id"},
    "aim_finish": {"account_id", "review_id", "key", "status", "reason_codes"},
    "aim_performance": {"account_id", "period", "end_date"},
    "aim_report": {"account_id", "snapshot_id", "key"},
    "horizon_catalog": set(),
    "horizon_query": {"review_id", "dataset_id"},
    "google_calendar_list_calendars": {"account"},
    "google_calendar_list_accounts": set(),
    "google_drive_list_accounts": set(),
    "google_tasks_list_accounts": set(),
    "google_gmail_list_accounts": set(),
    "google_calendar_list_events": {
        "calendar_id",
        "max_results",
        "order_by",
        "single_events",
        "account",
    },
    "google_calendar_list_window": {"days", "account"},
    "google_calendar_get_event": {"calendar_id", "event_id", "account"},
    # Search text, attendee emails and RSVP comments are free text: never recorded.
    "google_calendar_search_events": {
        "calendar_id",
        "max_results",
        "order_by",
        "single_events",
        "account",
    },
    "google_calendar_suggest_time": {
        "duration_minutes",
        "time_min",
        "time_max",
        "time_zone",
        "max_suggestions",
        "account",
    },
    "google_calendar_respond_to_event": {
        "calendar_id",
        "event_id",
        "response",
        "send_updates",
        "account",
    },
    # Mutating calendar tools: record identifiers/times, never summary/description.
    "google_calendar_create_event": {"calendar_id", "start", "end", "time_zone", "account"},
    "google_calendar_update_event": {
        "calendar_id",
        "event_id",
        "start",
        "end",
        "time_zone",
        "account",
    },
    "google_calendar_delete_event": {"calendar_id", "event_id", "account"},
    "google_drive_search_files": {"page_size", "account"},
    "google_drive_get_file_metadata": {"file_id", "account"},
    # Drive: ids and enums only — never file names, content, search text, emails or messages.
    "google_drive_list_recent_files": {"page_size", "account"},
    "google_drive_get_file_permissions": {"file_id", "account"},
    "google_drive_get_shared_drive_metadata": {"drive_id", "account"},
    "google_drive_list_shared_drives": {"page_size", "account"},
    "google_drive_list_file_revisions": {"file_id", "page_size", "account"},
    "google_drive_read_file_content": {"file_id", "account"},
    "google_drive_download_file_content": {"file_id", "account"},
    "google_drive_create_file": {"parent_id", "mime_type", "account"},
    "google_drive_copy_file": {"file_id", "parent_id", "account"},
    "google_drive_update_file": {"file_id", "parent_id", "account"},
    "google_drive_trash_file": {"file_id", "account"},
    "google_drive_share_file": {"file_id", "role", "type", "account"},
    "google_drive_request_access": {"file_id", "account"},
    "google_drive_api_search_files": set(),
    "google_drive_api_download_file": {"file_id"},
    "google_tasks_list_tasklists": {"max_results", "account"},
    "google_tasks_list_tasks": {
        "tasklist_id",
        "max_results",
        "show_assigned",
        "show_completed",
        "show_deleted",
        "show_hidden",
        "account",
    },
    # Mutating task tools: record identifiers/dates, never title/notes.
    "google_tasks_create_task": {"tasklist_id", "due", "parent", "previous", "account"},
    "google_tasks_update_task": {"tasklist_id", "task_id", "due", "status", "account"},
    "google_tasks_complete_task": {"tasklist_id", "task_id", "account"},
    "google_tasks_delete_task": {"tasklist_id", "task_id", "account"},
    # Gmail: ids/paging only — never queries, addresses, subjects or bodies.
    "google_gmail_search_messages": {"max_results", "account"},
    "google_gmail_list_changes": {"lookback_days", "account"},
    "google_gmail_get_message": {"message_id", "account"},
    "google_gmail_get_thread": {"thread_id", "account"},
    "google_gmail_search_threads": {"max_results", "account"},
    "google_gmail_get_draft": {"draft_id", "account"},
    "google_gmail_list_labels": {"account"},
    "google_gmail_create_label": {"account"},
    "google_gmail_update_label": {"label_id", "account"},
    "google_gmail_delete_label": {"label_id", "account"},
    "google_gmail_label_message": {"message_id", "label_ids", "account"},
    "google_gmail_unlabel_message": {"message_id", "label_ids", "account"},
    "google_gmail_update_message_labels": {
        "message_id",
        "add_label_ids",
        "remove_label_ids",
        "account",
    },
    "google_gmail_label_thread": {"thread_id", "label_ids", "account"},
    "google_gmail_unlabel_thread": {"thread_id", "label_ids", "account"},
    "google_gmail_trash_message": {"message_id", "account"},
    "google_gmail_untrash_message": {"message_id", "account"},
    "google_gmail_trash_thread": {"thread_id", "account"},
    "google_gmail_untrash_thread": {"thread_id", "account"},
    "google_gmail_mark_message_spam": {"message_id", "account"},
    "google_gmail_unmark_message_spam": {"message_id", "account"},
    "google_gmail_mark_thread_spam": {"thread_id", "account"},
    "google_gmail_unmark_thread_spam": {"thread_id", "account"},
    "google_gmail_apply_sensitive_message_label": {"message_id", "account"},
    "google_gmail_apply_sensitive_thread_label": {"thread_id", "account"},
    "google_gmail_download_attachment": {"message_id", "attachment_id", "part_id", "account"},
    "google_gmail_list_drafts": {"account"},
    "google_gmail_create_draft": {"reply_to_message_id", "account"},
    "google_gmail_update_draft": {"draft_id", "account"},
    "google_gmail_delete_draft": {"draft_id", "account"},
    "google_gmail_send_draft": {"draft_id", "account"},
    "finance_get_current_rate": {"from_currency", "to"},
    "finance_get_rate_change": {"from_currency", "to", "window"},
    "finance_get_rate_history": {"from_currency", "to", "view", "limit"},
    "finance_list_currencies": set(),
    # Web search: depth and result count only; the query and URL are never recorded.
    "web_search": {"max_results", "depth"},
    "web_fetch_page": set(),
    # Recipe tools: ids and paging only — never titles, ingredients,
    # instructions, notes, tags, or search text (query is recorded as <set>).
    "recipes_get": {"recipe_id"},
    "recipes_list": {"limit", "offset", "category"},
    "recipes_search": {"limit", "offset"},
    "recipes_save": {"language"},
    "recipes_update": {"recipe_id"},
    "recipes_delete": {"recipe_id"},
    # Feedback: id and rating only — never the comment.
    "recipes_add_feedback": {"recipe_id", "rating"},
    "recipes_delete_feedback": {"recipe_id", "feedback_id"},
    "telegram_list_destinations": set(),
    "telegram_send_message": {"destination", "parse_mode", "disable_notification"},
    "telegram_read_posts": {"destination", "limit", "before_message_id"},
    "telegram_edit_message": {"destination", "message_id", "parse_mode"},
    "telegram_delete_message": {"destination", "message_id"},
    "telegram_react": {"destination", "message_id", "emoji"},
    # wger fitness tools: ids, enums, units and counts only. Weights, reps, measurements,
    # blood pressure, calories, body data, dates, names, notes and search text are never
    # recorded (query / barcode are noted as presence only or dropped).
    "fitness_get_profile": set(),
    "fitness_search_exercises": {"language", "limit"},
    "fitness_search_exercises_batch": {"language", "limit_per_query"},
    "fitness_get_exercise": {"exercise_id"},
    "fitness_search_exercises_by_filter": {
        "equipment_id",
        "muscle_id",
        "category_id",
        "language",
        "limit",
    },
    "fitness_list_exercise_categories": {"limit"},
    "fitness_list_muscles": {"limit"},
    "fitness_search_ingredients": {"language", "limit"},
    "fitness_get_ingredient": {"ingredient_id"},
    "fitness_search_ingredient_by_barcode": {"limit"},
    "fitness_list_equipment": {"limit"},
    "fitness_get_equipment": {"equipment_id"},
    "fitness_log_set": {
        "exercise_id",
        "weight_unit",
        "reps_unit",
        "routine_id",
        "slot_entry_id",
        "iteration",
        "session_id",
    },
    "fitness_list_workout_logs": {"exercise_id", "limit"},
    "fitness_get_workout_log": {"log_id"},
    "fitness_update_workout_log": {
        "log_id",
        "exercise_id",
        "weight_unit",
        "reps_unit",
        "routine_id",
        "slot_entry_id",
        "iteration",
        "session_id",
    },
    "fitness_delete_workout_log": {"log_id"},
    "fitness_list_workout_sessions": {"routine_id", "limit"},
    "fitness_get_workout_session": {"session_id"},
    "fitness_log_workout_session": {"routine_id", "day_id"},
    "fitness_update_workout_session": {"session_id", "routine_id", "day_id"},
    "fitness_delete_workout_session": {"session_id"},
    "fitness_log_body_weight": set(),
    "fitness_get_body_weight_history": {"limit"},
    "fitness_update_body_weight_entry": {"entry_id"},
    "fitness_delete_body_weight_entry": {"entry_id"},
    "fitness_list_measurement_categories": {"metric_type", "limit"},
    "fitness_create_measurement_category": {"metric_type"},
    "fitness_get_measurement_category": {"category_id"},
    "fitness_update_measurement_category": {"category_id"},
    "fitness_delete_measurement_category": {"category_id"},
    "fitness_list_measurements": {"category_id", "limit"},
    "fitness_log_measurement": {"category_id"},
    "fitness_summarize_measurements": {"category_id"},
    "fitness_get_measurement": {"measurement_id"},
    "fitness_update_measurement": {"measurement_id"},
    "fitness_delete_measurement": {"measurement_id"},
    "fitness_log_blood_pressure": set(),
    "fitness_get_blood_pressure_history": {"limit"},
    "fitness_list_nutrition_plans": {"limit"},
    "fitness_get_nutrition_plan": {"plan_id"},
    "fitness_create_nutrition_plan": {"only_logging"},
    "fitness_update_nutrition_plan": {"plan_id", "only_logging"},
    "fitness_delete_nutrition_plan": {"plan_id"},
    "fitness_create_meal": {"plan_id"},
    "fitness_get_meal": {"meal_id"},
    "fitness_add_meal_ingredient": {"meal_id", "ingredient_id", "weight_unit_id"},
    "fitness_list_ingredient_units": {"ingredient_id"},
    "fitness_log_ingredient": {"plan_id", "ingredient_id", "weight_unit_id", "meal_id"},
    "fitness_list_log_items": {"plan_id", "limit"},
    "fitness_update_log_item": {"log_item_id", "weight_unit_id", "meal_id"},
    "fitness_delete_log_item": {"log_item_id"},
    "fitness_calculate_daily_calories": {"activity_level", "goal"},
    "fitness_update_user_profile": set(),
    "fitness_get_nutrition_summary": {"plan_id"},
    "fitness_list_routines": {"limit"},
    "fitness_list_templates": {"limit"},
    "fitness_list_public_templates": {"limit"},
    "fitness_get_routine": {"routine_id"},
    "fitness_get_workout_for_date": {"routine_id"},
    "fitness_list_routine_days": {"routine_id"},
    "fitness_get_routine_day": {"day_id"},
    "fitness_list_slots": {"day_id"},
    "fitness_list_slot_entries": {"slot_id"},
    "fitness_get_slot_entry": {"slot_entry_id"},
    "fitness_list_slot_entry_configs": {"slot_entry_id", "kind"},
    "fitness_create_routine": {"fit_in_week", "is_template"},
    "fitness_update_routine": {"routine_id", "fit_in_week", "is_template", "is_public"},
    "fitness_delete_routine": {"routine_id"},
    "fitness_add_routine_day": {"routine_id", "is_rest", "need_logs_to_advance"},
    "fitness_update_routine_day": {"day_id", "is_rest", "need_logs_to_advance", "order"},
    "fitness_delete_routine_day": {"day_id"},
    "fitness_add_slot_to_day": {"day_id"},
    "fitness_update_slot": {"slot_id", "order"},
    "fitness_delete_slot": {"slot_id"},
    "fitness_attach_exercise_to_slot": {
        "slot_id",
        "exercise_id",
        "entry_type",
        "reps_unit",
        "weight_unit",
    },
    "fitness_update_slot_entry": {
        "slot_entry_id",
        "exercise_id",
        "entry_type",
        "reps_unit",
        "weight_unit",
        "order",
    },
    "fitness_delete_slot_entry": {"slot_entry_id"},
    "fitness_set_slot_entry_config": {
        "slot_entry_id",
        "kind",
        "maximum",
        "iteration",
        "operation",
        "step",
        "repeat",
    },
    "fitness_update_slot_entry_config": {
        "config_id",
        "kind",
        "maximum",
        "iteration",
        "operation",
        "step",
        "repeat",
    },
    "fitness_delete_slot_entry_config": {"config_id", "kind", "maximum"},
    "fitness_add_exercise_with_sets": {"day_id", "exercise_id", "sets", "weight_unit", "reps_unit"},
    "fitness_get_weekly_summary": {"days"},
    "fitness_get_exercise_history": {"exercise_id", "days", "limit"},
    "fitness_get_personal_records": {"exercise_id", "days"},
    "fitness_get_volume_trend": {"days", "bucket", "metrics"},
    "fitness_compare_periods": {"window_days", "gap_days", "metrics"},
    # Coaching: ids, versions, flags and section names only. The assessment, goals, notes,
    # check-in values, reasons, evidence and every prescription stay out of the audit log (the
    # reasons and evidence live in the user's own Capella plan revisions).
    "fitness_get_coaching_context": {"lookback_days", "include"},
    "fitness_save_coaching_strategy": {"expected_version", "review_frequency_days"},
    "fitness_log_checkin": set(),
    "fitness_create_workout_plan_batch": {"strategy_id", "strategy_version", "dry_run"},
    "fitness_rebalance_workout_plan": {
        "routine_id",
        "expected_plan_version",
        "strategy_version",
        "dry_run",
        "rollback_to_version",
        "allow_partial",
    },
}


def summarize_input(tool_name: str, args: dict) -> str:
    """Build a redacted, human-readable summary of tool input.

    Only whitelisted scalar fields are included. For time-range style inputs we
    record presence, not the values. Each field gets exactly one disposition: a field
    in the tool's whitelist is recorded by value (and never also as ``<set>``); a
    presence-only field is recorded as ``<set>``; anything else is dropped.
    """
    allowed = _SAFE_FIELDS.get(tool_name, set())
    parts: list[str] = []
    for key in sorted(allowed):
        if key in args and args[key] is not None:
            parts.append(f"{key}={args[key]!r}")

    # Record presence (not values) of time-range / query inputs.
    for key in ("time_min", "time_max", "query", "due_min", "due_max", "updated_min"):
        if key not in allowed and args.get(key):
            parts.append(f"{key}=<set>")

    return ", ".join(parts)


@dataclass
class AuditRecord:
    """One tool call's outcome. Holds only redacted, non-secret fields."""

    user_id: uuid.UUID
    provider: str
    tool_name: str
    result_status: str  # ok | needs_confirmation | error
    request_id: str | None = None
    input_summary: str = ""
    error_code: str | None = None
    auth_source: str | None = None
    # Effective tier for mutating tools ("low" / "medium"); None for read tools.
    risk_tier: str | None = None
    duration_ms: int | None = None
    oauth_client_id: str | None = None
    chat_id: str | None = None


_executor: ThreadPoolExecutor | None = None
_warned_unconfigured = False


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audit")
    return _executor


def build_document(record: AuditRecord, doc_id: uuid.UUID) -> dict:
    """The stored document: owner-scoped, versioned, no secrets."""
    body = {k: v for k, v in asdict(record).items() if k != "user_id" and v is not None}
    return {
        "id": str(doc_id),
        "owner_user_id": str(record.user_id),
        "schema_version": SCHEMA_VERSION,
        "type": DOC_TYPE,
        "created_at": utc_now_iso(),
        **body,
    }


def _write(record: AuditRecord) -> None:
    settings = get_settings()
    repo = OwnedDocumentRepository(
        get_client(settings),
        scope=settings.capella_audit_scope,
        collection=settings.capella_audit_collection,
        doc_type=DOC_TYPE,
    )
    doc_id = uuid.uuid4()
    repo.insert(
        record.user_id,
        doc_id,
        build_document(record, doc_id),
        expiry=timedelta(days=settings.audit_retention_days),
    )


def _safe_write(record: AuditRecord) -> None:
    try:
        _write(record)
    except Exception as exc:  # audit must never raise into a tool call
        log.warning("audit write failed (%s)", type(exc).__name__)


def record_audit(record: AuditRecord) -> None:
    """Queue one audit document for Capella; never raises, never blocks the caller."""
    global _warned_unconfigured
    if not get_settings().capella_configured:
        if not _warned_unconfigured:
            _warned_unconfigured = True
            log.warning("Capella is not configured: tool-call audit is disabled")
        return
    try:
        _get_executor().submit(_safe_write, record)
    except RuntimeError:  # executor already shut down
        pass


def flush_audit() -> None:
    """Wait for queued audit writes (shutdown and tests)."""
    if _executor is not None:
        _executor.submit(lambda: None).result()


def shutdown_audit() -> None:
    """Drain queued writes and stop the worker; call before closing the Capella client."""
    global _executor
    executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=True)
