"""The list of connectors this gateway exposes.

Adding a new connector: define its provider package(s) with a
``register(registry)`` entrypoint (following the pattern in
``providers/apex`` or ``providers/google/calendar``), then add one
:class:`Connector` entry below. Mounting (``app.py``), tool filtering
(``mcp/server.py``), and connect-URL/error-code guidance (``providers/registry.py``)
all derive from this list — nothing else needs to change.
"""

from __future__ import annotations

from gateway.config import Settings
from gateway.connectors.base import AccessMode, Bundle, Connector
from gateway.providers.apex import auth as apex_auth
from gateway.providers.apex import budgets as apex_budgets
from gateway.providers.apex import business_settings as apex_business_settings
from gateway.providers.apex import corporate_tax as apex_corporate_tax
from gateway.providers.apex import events as apex_events
from gateway.providers.apex import expense_edit as apex_expense_edit
from gateway.providers.apex import expenses as apex_expenses
from gateway.providers.apex import gst_return as apex_gst_return
from gateway.providers.apex import read as apex_read
from gateway.providers.apex import receipt_uploads as apex_receipt_uploads
from gateway.providers.apex import reimbursements as apex_reimbursements
from gateway.providers.apex import research as horizon_research
from gateway.providers.apex import sandbox as apex_sandbox
from gateway.providers.apex import transaction_edit as apex_transaction_edit
from gateway.providers.apex import transactions as apex_transactions
from gateway.providers.apex import vehicle as apex_vehicle
from gateway.providers.apex import wealth as apex_wealth
from gateway.providers.apex import write as apex_write
from gateway.providers.apex.client import (
    APEX_UPSTREAM,
    APEX_WEALTH_UPSTREAM,
)
from gateway.providers.base import ToolSpec
from gateway.providers.finance import read as finance_read
from gateway.providers.google.calendar import read as google_calendar_read
from gateway.providers.google.calendar import window as google_calendar_window
from gateway.providers.google.calendar import write as google_calendar_write
from gateway.providers.google.calendar.common import CALENDAR_OAUTH
from gateway.providers.google.drive import read as google_drive_read
from gateway.providers.google.drive import write as google_drive_write
from gateway.providers.google.drive.common import DRIVE_OAUTH
from gateway.providers.google.gmail import changes as google_gmail_changes
from gateway.providers.google.gmail import manage as google_gmail_manage
from gateway.providers.google.gmail import read as google_gmail_read
from gateway.providers.google.gmail import write as google_gmail_write
from gateway.providers.google.gmail.common import GMAIL_OAUTH
from gateway.providers.google.tasks import read as google_tasks_read
from gateway.providers.google.tasks import write as google_tasks_write
from gateway.providers.google.tasks.common import TASKS_OAUTH
from gateway.providers.recipes import read as recipes_read
from gateway.providers.recipes import write as recipes_write
from gateway.providers.recipes.common import classify_storage_error
from gateway.providers.registry import ToolRegistry
from gateway.providers.telegram import read as telegram_read
from gateway.providers.telegram import write as telegram_write
from gateway.providers.telegram.client import TELEGRAM_API_KEY
from gateway.providers.websearch import read as websearch_read
from gateway.providers.wger import (
    analytics as wger_analytics,
)
from gateway.providers.wger import (
    body_weight as wger_body_weight,
)
from gateway.providers.wger import (
    coaching as wger_coaching,
)
from gateway.providers.wger import (
    equipment as wger_equipment,
)
from gateway.providers.wger import (
    exercises as wger_exercises,
)
from gateway.providers.wger import (
    measurements as wger_measurements,
)
from gateway.providers.wger import (
    nutrition as wger_nutrition,
)
from gateway.providers.wger import (
    profile as wger_profile,
)
from gateway.providers.wger import (
    routines_read as wger_routines_read,
)
from gateway.providers.wger import (
    routines_write as wger_routines_write,
)
from gateway.providers.wger import (
    workout_logs as wger_workout_logs,
)
from gateway.providers.wger import (
    workout_sessions as wger_workout_sessions,
)
from gateway.providers.wger.client import WGER_API_KEY


def _register_calendar(registry: ToolRegistry, _settings: Settings) -> None:
    google_calendar_read.register(registry)
    google_calendar_write.register(registry)
    google_calendar_window.register(registry)


def _register_drive(registry: ToolRegistry, _settings: Settings) -> None:
    google_drive_read.register(registry)
    google_drive_write.register(registry)


def _register_tasks(registry: ToolRegistry, _settings: Settings) -> None:
    google_tasks_read.register(registry)
    google_tasks_write.register(registry)


def _register_gmail(registry: ToolRegistry, _settings: Settings) -> None:
    google_gmail_read.register(registry)
    google_gmail_write.register(registry)
    google_gmail_manage.register(registry)
    google_gmail_changes.register(registry)


def _google_names(prefix: str, names: list[str], **overrides: str) -> dict[str, str]:
    """Internal ``<prefix><name>`` -> Google's bare ``<name>`` (``overrides``: internal -> bare)."""
    mapping = {f"{prefix}{n}": n for n in names}
    mapping.update({f"{prefix}{k}": v for k, v in overrides.items()})
    return mapping


# Exactly the tools Google's own MCP servers expose (names verbatim). The gateway's own
# extras (list_accounts, search_messages, widgets) stay on /mcp and the bundle only.
GOOGLE_CALENDAR_TOOLS = [
    "get_event", "list_calendars", "list_events", "search_events", "suggest_time",
    "create_event", "delete_event", "respond_to_event", "update_event",
]  # fmt: skip
GOOGLE_DRIVE_TOOLS = [
    "download_file_content", "get_file_metadata", "get_file_permissions",
    "get_shared_drive_metadata", "list_file_revisions", "list_recent_files",
    "list_shared_drives", "read_file_content", "search_files",
    "copy_file", "create_file", "request_access", "share_file", "trash_file", "update_file",
]  # fmt: skip
# Drafts only here: send_message, reply and forward are intentionally not offered, and the
# gateway's own send_draft stays on /mcp and the bundle.
GOOGLE_GMAIL_TOOLS = [
    "get_draft", "get_message", "get_thread", "list_drafts", "list_labels", "search_threads",
    "apply_sensitive_message_label", "apply_sensitive_thread_label", "create_draft",
    "create_label", "delete_draft", "delete_label", "label_message", "label_thread",
    "mark_message_spam", "mark_thread_spam", "trash_message", "trash_thread",
    "unlabel_message", "unlabel_thread", "unmark_message_spam", "unmark_thread_spam",
    "untrash_message", "untrash_thread", "update_draft", "update_label",
    "update_message_labels",
]  # fmt: skip


def _register_apex(registry: ToolRegistry, _settings: Settings) -> None:
    apex_read.register(registry)
    apex_write.register(registry)
    apex_expenses.register(registry)
    apex_receipt_uploads.register(registry)
    apex_auth.register(registry)
    apex_transactions.register(registry)
    apex_transaction_edit.register(registry)
    apex_budgets.register(registry)
    apex_events.register(registry)
    apex_expense_edit.register(registry)
    apex_vehicle.register(registry)
    apex_reimbursements.register(registry)
    apex_corporate_tax.register(registry)
    apex_gst_return.register(registry)
    apex_business_settings.register(registry)


def _register_apex_wealth(registry: ToolRegistry, _settings: Settings) -> None:
    apex_wealth.register(registry)
    apex_auth.register_wealth(registry)


def _register_apex_sandbox(registry: ToolRegistry, _settings: Settings) -> None:
    apex_sandbox.register(registry)


def _register_horizon_research(registry: ToolRegistry, _settings: Settings) -> None:
    horizon_research.register(registry)


def _register_none(_registry: ToolRegistry, _settings: Settings) -> None:
    """For alias mounts: their tools are registered by the connector they point at."""


def _register_web(registry: ToolRegistry, _settings: Settings) -> None:
    websearch_read.register(registry)


def _register_finance(registry: ToolRegistry, _settings: Settings) -> None:
    finance_read.register(registry)


def _register_recipes(registry: ToolRegistry, _settings: Settings) -> None:
    recipes_read.register(registry)
    recipes_write.register(registry)


def _register_telegram(registry: ToolRegistry, settings: Settings) -> None:
    telegram_read.register(registry)
    telegram_write.register(registry, settings)


def _register_wger(registry: ToolRegistry, _settings: Settings) -> None:
    for module in (
        wger_profile,
        wger_exercises,
        wger_equipment,
        wger_workout_logs,
        wger_workout_sessions,
        wger_body_weight,
        wger_measurements,
        wger_nutrition,
        wger_routines_read,
        wger_routines_write,
        wger_analytics,
        wger_coaching,
    ):
        module.register(registry)


def _google_classify_error(exc: Exception) -> str | None:
    try:
        from googleapiclient.errors import HttpError
    except ImportError:
        return None
    if not isinstance(exc, HttpError):
        return None
    status = getattr(exc.resp, "status", None)
    return {
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        429: "rate_limited",
    }.get(int(status) if status else 0, "provider_error")


CONNECTORS: list[Connector] = [
    Connector(
        slug="calendar",
        tool_prefix="google_calendar_",
        display_name="Google Calendar",
        upstream_provider="google",
        register=_register_calendar,
        upstream=CALENDAR_OAUTH,
        error_classifier=_google_classify_error,
        google_names=_google_names("google_calendar_", GOOGLE_CALENDAR_TOOLS),
    ),
    Connector(
        slug="drive",
        tool_prefix="google_drive_",
        display_name="Google Drive",
        upstream_provider="google",
        register=_register_drive,
        upstream=DRIVE_OAUTH,
        error_classifier=_google_classify_error,
        google_names=_google_names("google_drive_", GOOGLE_DRIVE_TOOLS),
    ),
    Connector(
        slug="tasks",
        tool_prefix="google_tasks_",
        display_name="Google Tasks",
        upstream_provider="google",
        register=_register_tasks,
        upstream=TASKS_OAUTH,
        error_classifier=_google_classify_error,
    ),
    Connector(
        slug="gmail",
        tool_prefix="google_gmail_",
        display_name="Gmail",
        upstream_provider="google",
        register=_register_gmail,
        upstream=GMAIL_OAUTH,
        error_classifier=_google_classify_error,
        # download_attachment is the one override: Google's own Gmail MCP server calls it
        # download_gmail_attachment (added with the Google-compatible mounts, 57e8968), so it
        # is Google's name, not ours; it just differs from our internal name.
        google_names=_google_names(
            "google_gmail_", GOOGLE_GMAIL_TOOLS, download_attachment="download_gmail_attachment"
        ),
    ),
    Connector(
        slug="apex",
        tool_prefix="apex_",
        display_name="Apex Finance",
        upstream_provider="apex",
        register=_register_apex,
        upstream=APEX_UPSTREAM,
        exclude_prefixes=("apex_wealth_",),
    ),
    Connector(
        slug="apex-wealth",
        tool_prefix="apex_wealth_",
        display_name="Apex Invest",
        upstream_provider="apex_wealth",
        register=_register_apex_wealth,
        upstream=APEX_WEALTH_UPSTREAM,
    ),
    Connector(
        # For an automation client (Dana) on simulated accounts. Not part of `/mcp`.
        slug="apex-sandbox",
        tool_prefix="aim_",
        display_name="Apex Sandbox",
        upstream_provider="apex_sandbox",
        register=_register_apex_sandbox,
        upstream=apex_sandbox.APEX_SANDBOX_UPSTREAM,
        own_mount_only=True,
    ),
    Connector(
        slug="horizon-research",
        tool_prefix="horizon_",
        display_name="Horizon Research",
        upstream_provider="horizon_research",
        register=_register_horizon_research,
        upstream=horizon_research.HORIZON_RESEARCH_UPSTREAM,
        own_mount_only=True,
    ),
    Connector(
        # Spending questions used to be their own mount. They are part of Apex Finance now
        # (`/mcp/apex`); this URL keeps serving the same tools for clients already using it.
        slug="apex-transactions",
        tool_prefix="apex_transactions_",
        display_name="Apex Finance (spending alias)",
        upstream_provider="apex",
        register=_register_none,
        hidden=True,
        alias_of="apex",
    ),
    Connector(
        slug="telegram",
        tool_prefix="telegram_",
        display_name="Telegram",
        upstream_provider="telegram",
        register=_register_telegram,
        upstream=TELEGRAM_API_KEY,
    ),
    Connector(
        slug="fitness",
        tool_prefix="fitness_",
        display_name="Fitness",
        upstream_provider="wger",
        register=_register_wger,
        upstream=WGER_API_KEY,
        error_classifier=classify_storage_error,
    ),
    Connector(
        # The fitness connector used to be mounted at `/mcp/wger` with `wger_*` tool names.
        # This URL keeps serving the same tools for clients that registered it.
        slug="wger",
        tool_prefix="fitness_",
        display_name="Fitness (wger alias)",
        upstream_provider="wger",
        register=_register_none,
        hidden=True,
        alias_of="fitness",
    ),
    Connector(
        slug="finance",
        tool_prefix="finance_",
        display_name="Market",
        upstream_provider="finance",
        register=_register_finance,
        access_mode=AccessMode.AUTHENTICATED_SHARED,
    ),
    Connector(
        # Universal web search. Exposes the bare names ``web_search`` / ``fetch_page`` on its
        # own mount; ``/mcp`` keeps ``web_search`` / ``web_fetch_page``.
        slug="web",
        tool_prefix="web_",
        display_name="Web Search",
        upstream_provider="web",
        register=_register_web,
        access_mode=AccessMode.AUTHENTICATED_SHARED,
        google_names={"web_search": "web_search", "web_fetch_page": "fetch_page"},
    ),
    Connector(
        slug="recipes",
        tool_prefix="recipes_",
        display_name="Recipes",
        upstream_provider="recipes",
        register=_register_recipes,
        error_classifier=classify_storage_error,
    ),
]


def by_slug(slug: str) -> Connector | None:
    """Return the connector mounted at ``/mcp/<slug>``, or ``None``."""
    return next((c for c in CONNECTORS if c.slug == slug), None)


def by_spec(spec: ToolSpec) -> Connector | None:
    """Return the connector that owns a tool spec, by name-prefix match, or ``None``."""
    return next((c for c in CONNECTORS if not c.hidden and c.matches(spec)), None)


# Overarching endpoints that combine the tools of several connectors. The per-connector
# endpoints stay as they are; these are optional conveniences.
BUNDLES: list[Bundle] = [
    Bundle(slug="google", display_name="Google Workspace", upstream_provider="google"),
]

if {b.slug for b in BUNDLES} & {c.slug for c in CONNECTORS}:  # pragma: no cover
    raise ValueError("a bundle slug collides with a connector slug")


def bundle_by_slug(slug: str) -> Bundle | None:
    """Return the bundle mounted at ``/mcp/<slug>``, or ``None``."""
    return next((b for b in BUNDLES if b.slug == slug), None)


def bundle_members(bundle: Bundle) -> list[Connector]:
    """The connectors a bundle serves, in registry order."""
    return [c for c in CONNECTORS if c.upstream_provider == bundle.upstream_provider]


def connector_slugs_for(slug: str) -> set[str] | None:
    """Connector slugs served at ``/mcp/<slug>``: itself, or a bundle's members.

    ``None`` means no endpoint exists at that slug.
    """
    connector = by_slug(slug)
    if connector is not None:
        return {connector.alias_of or slug}
    bundle = bundle_by_slug(slug)
    if bundle is not None:
        return {c.slug for c in bundle_members(bundle)}
    return None
