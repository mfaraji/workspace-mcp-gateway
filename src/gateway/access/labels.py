"""What the permission screens call each tool, in the user's words.

The model's descriptions are long and technical; a person deciding what a client may do needs
one short line. Every personal tool has one (``tests/test_tool_labels.py``): add a line here
with each new tool.
"""

from __future__ import annotations

import re

# Prefix of the internal name -> {rest of the name: what it does}.
_SUMMARIES: dict[str, dict[str, str]] = {
    "google_calendar_": {
        "list_accounts": "See which Google accounts are connected.",
        "list_calendars": "See your calendars.",
        "list_events": "See events in a date range.",
        "search_events": "Find events by their words.",
        "suggest_time": "Find times when people are free.",
        "get_event": "Open one event.",
        "list_window": "See everything in the coming days.",
        "create_event": "Add an event.",
        "update_event": "Change an event.",
        "respond_to_event": "Accept or decline an invitation. The organizer is told.",
        "delete_event": "Delete an event.",
    },
    "google_drive_": {
        "list_accounts": "See which Google accounts are connected.",
        "search_files": "Find files you share.",
        "get_file_metadata": "See a file's details.",
        "list_recent_files": "See recently used files.",
        "get_file_permissions": "See who can open a file.",
        "get_shared_drive_metadata": "See a shared drive's details.",
        "list_shared_drives": "See your shared drives.",
        "list_file_revisions": "See a file's version history.",
        "read_file_content": "Read the text of a file.",
        "download_file_content": "Fetch a file for another tool to use.",
        "create_file": "Create a file or folder.",
        "copy_file": "Copy a file.",
        "update_file": "Rename, move or change a file.",
        "trash_file": "Move a file to the trash.",
        "share_file": "Share a file with a person or group.",
        "request_access": "Ask a file's owner for access.",
    },
    "google_tasks_": {
        "list_accounts": "See which Google accounts are connected.",
        "list_tasklists": "See your task lists.",
        "list_tasks": "See your tasks.",
        "create_task": "Add a task.",
        "update_task": "Change a task.",
        "complete_task": "Tick a task off.",
        "delete_task": "Delete a task.",
    },
    "google_gmail_": {
        "list_accounts": "See which Google accounts are connected.",
        "search_messages": "Find messages in the mail you share.",
        "search_threads": "Find conversations in the mail you share.",
        "get_draft": "Open a draft an assistant wrote.",
        "list_labels": "See your label names.",
        "get_message": "Open one shared message.",
        "get_thread": "Open the shared messages of a conversation.",
        "download_attachment": "Fetch one attachment, up to 10 MB, for another tool to use.",
        "list_drafts": "See drafts written by assistants.",
        "list_changes": "Notice new shared mail since the last look.",
        "create_draft": "Write a draft. Nothing is sent.",
        "update_draft": "Edit a draft an assistant wrote. Nothing is sent.",
        "delete_draft": "Delete a draft an assistant wrote.",
        "send_draft": "Send a draft you have been shown.",
        "create_label": "Add a new label.",
        "update_label": "Rename a label or change when it shows.",
        "delete_label": "Delete a label and take it off all mail.",
        "label_message": "Add labels to a shared message.",
        "unlabel_message": "Take labels off a shared message.",
        "update_message_labels": "Add and remove labels in one step.",
        "label_thread": "Add labels to a shared conversation.",
        "unlabel_thread": "Take labels off a shared conversation.",
        "trash_message": "Move a shared message to the trash.",
        "untrash_message": "Bring a message back from the trash.",
        "trash_thread": "Move a shared conversation to the trash.",
        "untrash_thread": "Bring a conversation back from the trash.",
        "mark_message_spam": "Report a shared message as spam.",
        "unmark_message_spam": "Move a message out of spam.",
        "mark_thread_spam": "Report a shared conversation as spam.",
        "unmark_thread_spam": "Move a conversation out of spam.",
        "apply_sensitive_message_label": "Mark a message as sensitive.",
        "apply_sensitive_thread_label": "Mark a conversation as sensitive.",
    },
    "apex_wealth_": {
        "list_accounts": "See your investment and bank accounts.",
        "get_accounts_summary": "See totals across accounts.",
        "get_investments_summary": "See how investments are doing.",
        "get_positions": "See what you hold.",
        "list_manual_holdings": "See holdings you entered by hand.",
        "get_net_worth_history": "See net worth over time.",
        "list_workspaces": "See your personal workspaces.",
    },
    "aim_": {
        "accounts": "See your simulated accounts.",
        "reviews": "See the morning and afternoon reviews.",
        "context": "See a simulated account's cash, holdings and limits.",
        "opportunities": "See the ideas of a review.",
        "journal": "See earlier decisions and results.",
        "decide": "Write a decision in the journal.",
        "preview": "Check a simulated order before it is placed.",
        "submit": "Place, cancel or protect simulated orders.",
        "status": "See what became of a request or order.",
        "finish": "Close a review.",
        "performance": "See how a simulated account is doing.",
        "report": "Save a written performance report.",
    },
    "horizon_": {
        "catalog": "See which research data exists.",
        "query": "Read research data for a review.",
    },
    "apex_": {
        "list_clients": "See your clients and their rates.",
        "list_timesheets": "See timesheets.",
        "get_last_timesheet": "Open the latest timesheet.",
        "revenue_summary": "See business revenue totals.",
        "create_invoice": "Create an invoice.",
        "create_timesheet": "File a timesheet.",
        "update_invoice_status": "Mark an invoice sent or paid.",
        "update_timesheet": "Change a timesheet.",
        "list_expense_categories": "See expense categories.",
        "create_expense": "Record an expense for your review.",
        "upload_expense_receipt": "Attach a receipt to an expense.",
        "create_receipt_upload": "Start sending a large receipt.",
        "complete_receipt_upload": "Finish sending a large receipt.",
        "list_workspaces": "See your Apex workspaces.",
        "transactions_find_categories": "Look up spending categories.",
        "transactions_list_properties": "See your rental properties.",
        "transactions_find_merchants": "Look up merchants.",
        "transactions_summarize": "Total your spending.",
        "transactions_search": "Find transactions.",
        "transactions_list_accounts": "See account names, without numbers or balances.",
        "transactions_create": "Add a transaction for your review.",
        "transactions_update": "Change a transaction.",
        "budgets_summarize": "See this month's budget.",
        "budgets_annual": "See the budget year so far.",
        "budgets_recommend": "Suggest budget envelopes. Nothing is saved.",
        "budgets_save_envelope": "Create or change a budget envelope.",
        "budgets_remove_envelope": "Remove a budget envelope.",
        "list_events": "See overdue invoices and overspent budgets.",
        "update_expense": "Change an expense or its receipt.",
        "list_review_inbox": "See expenses waiting for your review.",
        "list_unbooked_expenses": "See expenses not booked yet.",
        "vehicle_list_trips": "See business vehicle trips.",
        "vehicle_monthly": "See monthly vehicle totals.",
        "vehicle_log_trip": "Log a trip.",
        "vehicle_update_trip": "Change a trip.",
        "vehicle_delete_trip": "Delete a trip.",
        "reimbursements_list": "See reimbursements.",
        "reimbursements_get": "Open one reimbursement.",
        "tax_list_years": "See corporate tax years.",
        "tax_get_year": "Open one tax year.",
        "tax_get_line_detail": "See the records behind a tax line.",
        "tax_preview_draft": "Preview a tax draft. Nothing is saved.",
        "tax_import_return": "Import a filed corporate return.",
        "tax_create_import_upload": "Start sending a large return.",
        "tax_complete_import_upload": "Finish sending a large return.",
        "list_category_gifi": "See how categories map to tax lines.",
        "set_category_gifi": "Change which tax line a category uses.",
        "tax_update_year": "Correct figures in a tax year.",
        "tax_generate_draft": "Prepare a corporate tax draft. Nothing is filed.",
        "tax_export_pdf": "Export a tax year as a PDF.",
        "gst_list_periods": "See GST/HST periods.",
        "gst_get_period": "Open one GST/HST period.",
        "gst_import_return": "Import a filed GST/HST return.",
        "gst_update_period": "Correct a GST/HST period.",
        "gst_generate_draft": "Prepare a GST/HST draft. Nothing is filed.",
        "gst_export_pdf": "Export a GST/HST period as a PDF.",
        "get_business_settings": "See business settings, without account numbers.",
    },
    "fitness_": {
        "get_profile": "See your fitness profile.",
        "search_exercises": "Find exercises.",
        "search_exercises_batch": "Find several exercises at once.",
        "get_exercise": "Open one exercise.",
        "search_exercises_by_filter": "Find exercises by muscle or equipment.",
        "list_exercise_categories": "See exercise categories.",
        "list_muscles": "See muscle names.",
        "search_ingredients": "Find foods.",
        "get_ingredient": "Open one food.",
        "search_ingredient_by_barcode": "Find a food by its barcode.",
        "list_equipment": "See your equipment.",
        "get_equipment": "Open one piece of equipment.",
        "log_set": "Log a set.",
        "list_workout_logs": "See logged sets.",
        "get_workout_log": "Open one logged set.",
        "update_workout_log": "Change a logged set.",
        "delete_workout_log": "Delete a logged set.",
        "list_workout_sessions": "See workout sessions.",
        "get_workout_session": "Open one workout session.",
        "log_workout_session": "Log a workout session.",
        "update_workout_session": "Change a workout session.",
        "delete_workout_session": "Delete a workout session.",
        "log_body_weight": "Log your body weight.",
        "get_body_weight_history": "See your body weight over time.",
        "update_body_weight_entry": "Change a weight entry.",
        "delete_body_weight_entry": "Delete a weight entry.",
        "list_measurement_categories": "See what you measure.",
        "create_measurement_category": "Add something to measure.",
        "get_measurement_category": "Open one measurement type.",
        "update_measurement_category": "Change a measurement type.",
        "delete_measurement_category": "Delete a measurement type.",
        "list_measurements": "See measurements.",
        "log_measurement": "Log a measurement.",
        "summarize_measurements": "Summarize measurements.",
        "get_measurement": "Open one measurement.",
        "update_measurement": "Change a measurement.",
        "delete_measurement": "Delete a measurement.",
        "log_blood_pressure": "Log blood pressure.",
        "get_blood_pressure_history": "See blood pressure over time.",
        "list_nutrition_plans": "See nutrition plans.",
        "get_nutrition_plan": "Open one nutrition plan.",
        "create_nutrition_plan": "Create a nutrition plan.",
        "update_nutrition_plan": "Change a nutrition plan.",
        "delete_nutrition_plan": "Delete a nutrition plan.",
        "create_meal": "Add a meal to a plan.",
        "get_meal": "Open one meal.",
        "add_meal_ingredient": "Add a food to a meal.",
        "list_ingredient_units": "See food units.",
        "log_ingredient": "Log something you ate.",
        "list_log_items": "See your food log.",
        "update_log_item": "Change a food log entry.",
        "delete_log_item": "Delete a food log entry.",
        "calculate_daily_calories": "Work out daily calories.",
        "update_user_profile": "Change your fitness profile.",
        "get_nutrition_summary": "See what you ate, totalled.",
        "list_routines": "See your routines.",
        "list_templates": "See your routine templates.",
        "list_public_templates": "See public routine templates.",
        "get_routine": "Open one routine.",
        "get_workout_for_date": "See the workout for a day.",
        "list_routine_days": "See a routine's days.",
        "get_routine_day": "Open one routine day.",
        "list_slots": "See the exercise slots of a day.",
        "list_slot_entries": "See the exercises in a slot.",
        "get_slot_entry": "Open one exercise entry.",
        "list_slot_entry_configs": "See sets, reps and weights.",
        "create_routine": "Create a routine.",
        "update_routine": "Change a routine.",
        "delete_routine": "Delete a routine.",
        "add_routine_day": "Add a day to a routine.",
        "update_routine_day": "Change a routine day.",
        "delete_routine_day": "Delete a routine day.",
        "add_slot_to_day": "Add an exercise slot to a day.",
        "update_slot": "Change an exercise slot.",
        "delete_slot": "Delete an exercise slot.",
        "attach_exercise_to_slot": "Put an exercise in a slot.",
        "update_slot_entry": "Change an exercise entry.",
        "delete_slot_entry": "Delete an exercise entry.",
        "set_slot_entry_config": "Set sets, reps or weight.",
        "update_slot_entry_config": "Change sets, reps or weight.",
        "delete_slot_entry_config": "Remove a set, rep or weight rule.",
        "add_exercise_with_sets": "Add an exercise with its sets.",
        "get_weekly_summary": "See the week's training.",
        "get_exercise_history": "See your history with an exercise.",
        "get_personal_records": "See personal records.",
        "get_volume_trend": "See training volume over time.",
        "compare_periods": "Compare two stretches of training.",
        "get_coaching_context": "Gather what a coach needs to know.",
        "save_coaching_strategy": "Save your coaching strategy.",
        "log_checkin": "Log a check-in.",
        "create_workout_plan_batch": "Build a whole workout plan.",
        "rebalance_workout_plan": "Adjust the rest of a plan.",
    },
    "telegram_": {
        "list_destinations": "See the channels it may use.",
        "read_posts": "Read posts in channels it may read.",
        "send_message": "Post to a channel.",
        "edit_message": "Edit a post it sent.",
        "delete_message": "Delete a post it sent.",
        "react": "React to a post.",
    },
    "recipes_": {
        "get": "Open one recipe.",
        "list": "See your recipes.",
        "search": "Find recipes.",
        "save": "Save a new recipe.",
        "update": "Change a recipe.",
        "add_feedback": "Rate or note a recipe.",
        "delete_feedback": "Delete a note on a recipe.",
        "delete": "Delete a recipe.",
    },
}
# Connector slug -> what allowing each group means, for the approval screen.
_ABOUT: dict[str, dict[str, str]] = {
    "gmail": {
        "read": "Search and open the mail you share, and see drafts and labels.",
        "change": "Write drafts, add labels, report spam. It asks you before the risky ones.",
        "delete": "Delete drafts and labels, and move mail to the trash.",
    },
    "calendar": {
        "read": "See your calendars and events, and find free times.",
        "change": "Add and change events, and answer invitations.",
        "delete": "Delete events.",
    },
    "drive": {
        "read": "Find and read the files you share.",
        "change": "Create, change and share files.",
        "delete": "Move files to the trash.",
    },
    "tasks": {
        "read": "See your task lists and tasks.",
        "change": "Add, change and tick off tasks.",
        "delete": "Delete tasks.",
    },
    "apex": {
        "read": "See your books, spending, budgets and tax figures.",
        "change": "Record expenses and invoices, and change your books.",
        "delete": "Delete trips and remove budget envelopes.",
    },
    "apex-wealth": {"read": "See your accounts, holdings and net worth."},
    "apex-sandbox": {
        "read": "See your simulated accounts, reviews and results.",
        "change": "Decide and place simulated orders. No real money or account is touched.",
    },
    "horizon-research": {"read": "Read market and research data."},
    "fitness": {
        "read": "See your training, measurements and food log.",
        "change": "Log workouts, weight and food, and change routines.",
        "delete": "Delete entries, routines and plans.",
    },
    "recipes": {
        "read": "See and search your recipes.",
        "change": "Save and change recipes.",
        "delete": "Delete recipes and notes.",
    },
    "telegram": {
        "read": "See your channels and read posts. Posting is set for each channel.",
    },
}
_FALLBACK = {"read": "Look things up.", "change": "Add and change things.", "delete": "Delete."}


def about(slug: str) -> dict[str, str]:
    return {**_FALLBACK, **_ABOUT.get(slug, {})}


# Longest prefix first, so "apex_wealth_" wins over "apex_".
_PREFIXES = sorted(
    [*_SUMMARIES, "finance_", "web_"], key=len, reverse=True
)
_DELETES = re.compile(r"(^|_)(delete|trash|remove)(_|$)")


def _prefix(name: str) -> str:
    return next((p for p in _PREFIXES if name.startswith(p)), "")


def summary(name: str) -> str | None:
    for prefix in sorted(_SUMMARIES, key=len, reverse=True):
        if name.startswith(prefix):
            text = _SUMMARIES[prefix].get(name[len(prefix) :])
            if text:
                return text
    return None


def title(name: str) -> str:
    rest = name[len(_prefix(name)) :] or name
    words = rest.replace("_", " ")
    return words[:1].upper() + words[1:]


def bucket(name: str, risk: str) -> str:
    """The group a tool is shown in: ``read``, ``change`` or ``delete``."""
    if risk == "read":
        return "read"
    return "delete" if _DELETES.search(name) else "change"


def describe(name: str, risk: str) -> dict[str, str]:
    return {"title": title(name), "summary": summary(name) or "", "bucket": bucket(name, risk)}
