# AGENTS.md

Guidance for coding agents working in this repository. Humans may read it too.

## What this is

`workspace-mcp-gateway` is a multi-user MCP gateway for Open WebUI. Each Open
WebUI user authorizes their own Google Workspace account; the gateway stores
encrypted per-user tokens server-side and exposes one Streamable HTTP MCP
endpoint. Provider integrations are modular so new providers can be added without
reworking the core.

The authoritative product/scope document is [`spec.md`](./spec.md) — read it
before making design decisions. It defines V1 milestones and acceptance criteria.

## Interactive widgets (MCP Apps)

Tools may render widgets in clients that support MCP Apps. Widgets live in `src/gateway/mcp/ui/` and are
served as `ui://` resources gated by the caller's tool grants; see `docs/mcp-apps.md` before adding one.
Widget actions go through the normal tool pipeline, so never add a widget-only write path.
Widgets are off unless `MCP_APPS_ENABLED=true`; when off no endpoint advertises `_meta.ui` or `ui://` resources.

## Product MCP endpoint convention

Keep one backend gateway process, but expose product-specific MCP mounts so Open
WebUI admins can register separate tool servers and users can select products
with Open WebUI's native tool-server UI:

- `/mcp` remains the backward-compatible "all enabled tools" endpoint.
- `/mcp/calendar` registers `system_get_current_time` plus exactly Google's Calendar MCP
  tool set under Google's bare names (`get_event`, `list_calendars`, `list_events`,
  `search_events`, `suggest_time`, `create_event`, `update_event`, `delete_event`,
  `respond_to_event`; see `Connector.google_names`) and its five prompts
  (`schedule_meeting`, `quick_meeting_today`, `recurring_1on1`, `team_meeting_scheduler`,
  `analyze_availability`, in `mcp/calendar_prompts.py`). The bare names are an alias layer:
  grants, tiers and audit still use the internal `google_calendar_*` names, and `/mcp` and
  the `/mcp/google` bundle keep the prefixed names, `google_calendar_list_accounts` and
  widgets. `respond_to_event` notifies the organizer, so it defaults to MEDIUM.
- `/mcp/drive` registers `system_get_current_time` plus exactly Google's Drive MCP tool set
  under Google's bare names (`search_files`, `read_file_content`, `share_file`, ...); the
  internal specs stay `google_drive_*` for grants, tiers and audit (`Connector.google_names`),
  and `/mcp` keeps the prefixed names. Reads use the read-only scopes; the write tools
  (create/copy/update/trash/share/request_access) need the full `drive` scope and return
  `reauth_required` until the user reconnects. `share_file` only grants reader/commenter/
  writer to a named user or group (no link/domain sharing, no ownership transfer);
  `trash_file` is recoverable and nothing is permanently deleted. `download_file_content`
  and `create_file(file_ref=...)` move files through `staged_files` handles, never the model.
  Each Drive account can be limited to chosen folders (`connection_metadata["drive_sharing"]`,
  `providers/google/drive/sharing.py`; default is the whole Drive), set only from the browser
  `/connections` page (`oauth/drive_sharing.py`, session + CSRF; going back to the whole Drive
  needs `confirm`), never by a model-visible tool. `drive/scope.py` enforces it in every tool:
  single files by walking `parents` to a chosen folder, listings by querying the chosen folder
  tree (capped at 500 folders, cached 60s per connection) in parent chunks with the gateway's
  own `s1.` page token. Anything outside, including a shortcut whose target is outside, is
  `not_found`; writes need the file and any destination folder inside, `create_file` then
  needs a `parent_id`, and the chosen folders themselves cannot be moved or trashed. The
  private `/api/drive` attachment routes (the user's own Open WebUI picker) are not limited.
- `/mcp/tasks` registers `system_get_current_time` plus `google_tasks_*` when
  Tasks provider modules exist; until then it intentionally exposes only system
  tools.
- `/mcp/gmail` registers `system_get_current_time` plus `google_gmail_*`. Reads and
  searches are scoped per connected Gmail account to what the user shares: by
  default only messages with the `GMAIL_ACCESS_LABEL` label (`agent-access`), or chosen
  labels, or all mail (`connection_metadata["gmail_sharing"]`, set only from the browser
  `/connections` page via session + CSRF, "all mail" needs explicit confirmation, never by a
  model-visible tool; unshared = `not_found`). Writes are drafts (HTML supported);
  update/delete/send only touch drafts recorded in `gmail_agent_drafts`.
  `google_gmail_send_draft` is the only tool that sends: MEDIUM, in no grant until the user
  ticks it, on `/mcp` and `/mcp/google` only. It takes the `fingerprint` that
  `get_draft`/`create_draft`/`update_draft` return and answers `sent`, `changed`, `not_sent`, `gone`
  or `unknown` (may have been sent; never retried). `google_gmail_download_attachment` (label-scoped like
  reads, max 10 MB) never returns bytes: it stores the file encrypted in `staged_files`
  (15 min, single use, owner-only) and returns a `file_ref` for other tools.
  Google parity (`providers/google/gmail/manage.py`): labels (create/update/delete,
  label/unlabel message and thread, `update_message_labels`), trash/untrash, spam/unspam and
  `apply_sensitive_*_label` (applies `GMAIL_SENSITIVE_LABEL`, default `Sensitive`; our reading
  of Google's tool). Every write checks the message is shared (unshared = `not_found`); thread
  tools act on the shared messages of a thread one by one; the sharing label(s) can never be
  added, removed, renamed or deleted by a tool, and SPAM/TRASH/DRAFT/SENT cannot be set via
  label tools. These need `gmail.modify` (or `gmail.labels` for label CRUD): connections that
  predate it keep reading/drafting and get `reauth_required` only on these tools. No
  send_message/reply/forward. The own `/mcp/gmail` mount exposes exactly Google's tool names (bare, no
  widgets; see `Connector.google_names`); `/mcp` and `/mcp/google` keep `google_gmail_*`.
- Two tools say what changed, for a client that watches (Dana), on `/mcp` and `/mcp/google` only:
  `google_gmail_list_changes` (`gmail/changes.py`: opaque cursor = history id + fingerprint of the
  sharing setting; `reset: true` when Google no longer has the history or sharing changed; headers
  and snippet, never a body; unshared mail appears neither as new nor as removed) and
  `google_calendar_list_window` (`calendar/window.py`: every event of the coming days, cancelled
  ones too, no sync token). Nobody's grant is changed: each person adds them on `/access`.
  `google_gmail_get_message` returns `invite`, the iCalendar text of an invitation (max 64 KB).
- `ToolSpec.read_only_hint` advertises MCP's `readOnlyHint`; clients such as Dana then run the tool
  without asking the user. Marked: the web tools, the clock, and the Gmail, Calendar and Apex
  read tools.
  Marking another service is the owner's decision; `tests/test_tool_discovery.py` pins the list.
- Tests read no `.env` and refuse a database whose name lacks "test": set `TEST_DATABASE_URL`
  (`tests/safe_database.py`). Without it the database tests are skipped.
- `/mcp/fitness` registers `system_get_current_time` plus 92 `fitness_*` tools for a wger fitness
  server (`/mcp/wger` is a hidden alias that serves the same tools; the tools were `wger_*` before
  migration 0013, which renames stored grants and tier overrides) (`WGER_BASE_URL`;
  `docs/wger.md`). Each user pastes their own wger API key on
  `/connections`; it goes through the private `/api/wger` routes (session + CSRF), is stored with
  `ApiKeyStrategy`/`store_api_key` and is sent as `Authorization: Token`, never through a
  model-visible tool or into a log, error or audit record. The tools are a clean
  reimplementation against wger's REST API (wger's own MCP server is AGPL-3.0: do not copy
  its code or docstrings). Reads run directly, every `fitness_delete_*` is MEDIUM with a preview,
  other writes are LOW. The audit whitelist records ids, enums and units only: never weights,
  reps, measurements, blood pressure, calories, dates, names, notes or search text. Analytics
  (`analytics.py`) are computed in the gateway; keep totals out of the model.
  Five coaching tools (`providers/wger/coaching/`: `get_coaching_context`,
  `save_coaching_strategy`, `create_workout_plan_batch`, `rebalance_workout_plan`, `log_checkin`)
  keep what wger cannot in Capella (scope `CAPELLA_FITNESS_SCOPE`, collection
  `CAPELLA_FITNESS_COLLECTION`, key access only): the **assessment is personal data and is
  Fernet-encrypted, never sent to wger**; strategy versions and plan revisions are insert-only
  (inserting N+1 is the commit point, `expected_version` / `expected_plan_version` is the optimistic
  lock); every write takes a required `idempotency_key` (`coach_idem`, replays also recognised by the
  stored request fingerprint). wger has no transactions, so writes are compensated: a failed plan
  build deletes the new routine, a rebalance keeps an undo journal on the plan head (a dead writer's
  journal is replayed once its lease expires). Rebalance changes are future-only (written at the
  first unlogged iteration of the day) and never write logs; keep it that way. An exercise with logged
  sets is retired (0 sets) or, when substituted, replaced by a new slot entry, never edited under its
  logs. `adopt_existing` records an untouched routine as plan version 1 with no wger write. Optional
  fields accept omitted or `null` (null never erases; only `clear_sections`/`clear_fields` do);
  `ToolRegistry._build_callable` must keep optional/`default_factory` params optional in MCPServer's
  own argument model (`tests/test_wger_coaching_contract.py`). "Today" is the user's calendar date
  (`timezone` input, else `assessment.lifestyle.timezone`, else UTC). These tools are LOW
  with a `preview` for when a user raises the tier; their audit whitelist is ids/versions/flags only
  (reasons, evidence, assessment and prescriptions live only in the user's Capella documents). All
  aggregates in the context are computed in the gateway and missing data is `null`, never `0`.
- `/mcp/telegram` registers `system_get_current_time` plus `telegram_list_destinations`,
  `telegram_read_posts`, `telegram_send_message`, `telegram_edit_message`,
  `telegram_delete_message` and `telegram_react`. Bot credentials are configured through the
  private HTTP API, never through a model-visible tool. **What a client may do is set per channel
  and per client** (`telegram_channel_permissions`, `providers/telegram/permissions.py`): read
  on/off, and send/edit/delete/react each `off` | `direct` | `ask`. Without a row a client that
  holds the read tools may read and nothing else. Permissions are set only from the Channels
  screen on `/connections` (`/api/telegram/channels` and `/api/telegram/permissions`, browser
  session + CSRF), which keeps the client grant in step (`sync_grant`); handlers call `require()`
  and `ToolSpec.tier_resolver` picks LOW or MEDIUM from the channel's mode, so `/api/tool-risk`
  refuses these tools. Edit and delete work only on posts sent through the gateway.
  The Bot API has no history: posts are collected by webhook
  (`providers/telegram/inbound.py`, `POST /webhooks/telegram/{connection_id}`, secret header;
  needs a public https `BASE_URL`), stored Fernet-encrypted in `telegram_posts` for 30 days, and
  only from the moment the channel is added. A webhook another program set is never replaced
  (`connection_metadata["reading"] = "in_use"`) or removed; ours is recognised by the connection id
  in its path and re-registered when `BASE_URL` or `SESSION_SECRET` changes. An alias is never
  moved to another channel (409). The same text from one client to one channel within 10 minutes is
  one publication (`write.REPEAT_WINDOW`). `httpx` stays at WARNING: its INFO lines contain the bot
  token. Post text is never logged or audited.
- Apex is two products. **Apex Finance** (`/mcp/apex`) is the personal finance app:
  bookkeeping (`apex_*`: invoices, timesheets, expenses) and spending questions
  (`apex_transactions_*`). **Apex Invest** (`/mcp/apex-wealth`) is wealth and investments.
  `/mcp/apex-wealth` registers `system_get_current_time` and read-only `apex_wealth_*`
  tools (wealth data only exists in PERSONAL workspaces); `/mcp/apex` excludes these via
  `Connector.exclude_prefixes`. `/mcp/apex-transactions` is a hidden alias of `/mcp/apex`
  (`Connector.hidden`/`alias_of`) kept for existing clients; it owns no tools and is not
  listed on the access or connections pages. Workspaces are listed by
  `apex_list_workspaces` for every Apex Finance tool.
- **Apex Sandbox** (`/mcp/apex-sandbox`, `providers/apex/sandbox.py`) and **Horizon Research**
  (`/mcp/horizon-research`, `providers/apex/research.py`) serve an automation client on simulated
  accounts. Both are `Connector.own_mount_only`: never on `/mcp`, its consent page or its setup link
  (tests hold this), so nobody's existing grant or default changes. Apex owns the contract
  (`apex/docs/project-plan/ai-investment/contracts/v1`); `tests/fixtures/aim_requests.json` is a copy of
  its `requests.json` and a test compares our input models with it. Answers pass through whole,
  refusals included (`contract_answer`), and `ToolSpec.result_error` puts the refusal code in the
  audit. Ids that go into a path are pattern-checked. Scopes `apex:sandbox.read|trade`, capability
  `sandboxInvesting`; writes are LOW because only simulated accounts exist behind them. For
  `horizon_query` the gateway asks Apex for the review's cutoff and signs it into a second token
  (`aud` `horizon-research-api`, claims `review_id` and `cutoff`) for `HORIZON_RESEARCH_BASE_URL`.
  Audit: ids, keys and codes only, never a decision's text, an intent, an amount or a filter.
- The spending tools (`apex_transactions_*`, `providers/apex/transactions.py`):
  `find_categories`, `summarize`, `search`, `find_merchants` and rental-only
  `list_properties`. They wrap Apex's transactions query REST API (scope
  `apex:transactions.read`; capability `transactionInsights`, `rentalBooks` for
  properties). Apex does no natural-language parsing, so the tool descriptions carry the
  workflow (find the category id in English first, then summarize, then search for the
  rows) and every answer should state `interpretation.period` and mention `leftOut`.
  Never compute totals in the model or the gateway: Apex returns them (spending positive,
  net of refunds, CAD; BUSINESS is the business share, RENTAL is allocated slices with
  capital and personal use kept out). The audit log records ids, presets and enums only,
  never payee/search text, tags, amounts or dates. `/mcp/apex-wealth` excludes these tools.
- Transaction edits (`providers/apex/transaction_edit.py`): `apex_transactions_list_accounts`
  (the workspace's own accounts: id, name, bank, subtype, currency; never numbers or balances),
  `apex_transactions_create` and `apex_transactions_update`, over Apex's
  `GET /api/transactions/accounts`, `POST /api/transactions/agent` and `PATCH /api/transactions/{id}`
  (scope `apex:transactions.write`, capability `transactionInsights`). Create and update stay two
  tools, never an upsert: transactions have no natural key, so a wrong id must fail as
  `not_found`, not become a duplicate. Create books into the review inbox (source AGENT, needs
  review) and is LOW; Apex's 409 for the same account/day/amount/merchant is `duplicate`. Update
  changes only the fields given and is MEDIUM (`apply_to_merchant` recategorises the whole
  merchant and saves a rule). Apex copies an explicit field list into its normal create/update,
  so receipts, leases and `allowDuplicate` never come this way. Audit: ids, enums and flags only.
- Expense edits (`apex_update_expense`, `providers/apex/expense_edit.py`) wrap Apex's multipart
  `PATCH /api/expenses` (scope `apex:expenses.write`, capability `transactionInsights`, so it works
  in every workspace kind). Exactly one of `expense_id` or `transaction_id` (a search row's id, or a
  rental row's `transactionId`/allocation id, approved or not); Apex resolves it, requires it to be
  in the token's workspace (own account, tag, link or rental allocation; else `not_found`) and
  applies the patch and receipt in one write (a stored file is deleted again if the write fails).
  The patch is an allowlist (`extra="forbid"` here, unknown keys refused by Apex too); null clears
  only description/notes/category_id; a booked transaction's date and currency are fixed and its
  amount keeps its sign. A linked business/rental expense's category, share and GST go to that
  workspace's link, not the transaction. Review/approval status never changes and nothing is
  created. The receipt is never scanned; a different file replaces the old one (one receipt per
  transaction), the same file is `already_attached`; `only_if_missing` never overwrites (a different
  receipt already there = `kept_existing`, nothing stored; with a patch too the call is refused).
  MEDIUM. Audit: ids and the flag only. `apex_transactions_search` rows carry `receiptStatus`
  (attached/missing) and `receipt_status` filters on it, for batch checks.
  `apex_list_unbooked_expenses` (READ, `GET /api/expense-inbox/unbooked`, user-level
  `apex:expenses.read`, optional `workspace_id`) lists review-inbox expenses with no transaction
  yet, the only ones search cannot see.
  `apex_list_review_inbox` (READ, `GET /api/expense-inbox/review`, user-level, no workspace) is the
  whole Inbox page: booked (with `transactionId`/`workspaceId`) and unbooked items across all
  workspaces. The inbox belongs to the user, so answer inbox questions with it first.
- Budgets (`providers/apex/budgets.py`, capability `budgets`, PERSONAL workspaces) are envelopes
  (Apex budget lines) grouped FIXED / FLEXIBLE / SINKING (presentation only; never changes which
  envelope counts a transaction). `apex_budgets_summarize` (READ, `GET /api/budgets/summary?month=`,
  scope `apex:budgets.read`) returns totals with the monthly allocation (`totalAllocated`) kept apart
  from rollover (`totalRollover`), group totals, each envelope (limit, planned, actual, remaining,
  status, categories, `categoryBreakdown`, `rollover`), unbudgeted categories, the uncategorized
  count and `planning` (null income unless salary deposits are regular); with `budget_line_id` it
  returns that envelope month by month (`GET /api/budgets/lines/{id}/history`).
  `apex_budgets_annual` (READ, `GET /api/budgets/annual?year=`, scope `apex:budgets.read`) is the
  calendar-year report of budget performance: the budgeted envelopes only. Family Support is tracked
  spending (`familySupport`, status `TRACKED`), left out of the allocation, actual and variance but
  inside `totalSpendingToDate`; never call it an overspend. Months with no budget are not compared
  (`spendingBeforeBudget`). `annualAllocation` is the sum of each month's own allocation
  (effective-dated, never the current amount x 12, never rollover), `allocationToDate` / `actualToDate`
  / `variance` cover the months reported (the month in progress counts in full, shown apart in
  `inProgressMonth`, with `completedVariance` without it; compare actual with `allocationToDate`,
  never with the full year), month by month with `cumulativeVariance`, groups
  (`FAMILY_SUPPORT` is shown apart from `FIXED`, presentation only), envelopes with opening and
  ending balances read from the rollover ledger (never summed across months), `parentRollups` and
  `priorYear`. Apex computes every amount; the audit records the workspace and year only.
  `apex_budgets_recommend` (READ, `GET /api/budgets/recommendations`) proposes envelopes (with current
  and proposed rollover policy and merge balance previews) and saves nothing; `selected` sizes
  Everything Else for the proposals the user picked. A merge is one `apex_budgets_save_envelope` call
  with `merge_budget_line_ids` (atomic in Apex; the merged balances move into the kept envelope,
  refused when it does not roll over unless `discard_merged_balances`), never save + remove. `apex_budgets_save_envelope` (`PUT /api/budgets/lines`) and
  `apex_budgets_remove_envelope` (`DELETE /api/budgets/lines/{id}`) need `apex:budgets.write`, are
  MEDIUM and apply from `effective_month` (default this month): earlier months keep their
  configuration. Apex confines both to the token's workspace and computes every amount. Audit: ids,
  enums, flags and months only (never names, descriptions or amounts).
- Events (`apex_list_events`, `providers/apex/events.py`, no arguments, READ, says `readOnlyHint`):
  overdue client invoices (`GET /api/invoices/overdue`, scope `apex:invoicing.read`) and overspent
  envelopes of every workspace, for a client that looks regularly. `ToolSpec.extra_meta` advertises
  `_meta["dana/events"]` (the kinds of event and how often to look); Dana's `docs/dana/events.md` is the
  contract, and any other provider may offer such a tool. Ids stay the same for the same event.
- Vehicle trips (`apex_vehicle_*`, `providers/apex/vehicle.py`, capability `mileage`, BUSINESS
  workspaces) wrap Apex's `/api/vehicle/trips` and `/api/vehicle/months` (scopes
  `apex:mileage.read|write`): list trips, monthly summary, log (LOW), update and delete (MEDIUM).
  Apex keeps one reimbursable "Vehicle - <Month>" expense per month in step with the trips at the
  CRA tiered rate: an unpaid one is updated in place; once reimbursed (has a reimbursement item) it
  is never changed, extra km are filed as a new expense for the difference, and a month that drops
  below what was paid reports `overpaidAmount` (nothing is credited or deleted). Apex computes every
  amount. Audit: ids, months and the business flag only, never purpose, km or dates.
- Corporate tax (`apex_tax_*`, `providers/apex/corporate_tax.py`, capability `corporateTaxYears`,
  incorporated BUSINESS workspaces) wraps Apex's `/api/corporate-tax` REST API (scopes
  `apex:tax.read|write`): `list_years`, `get_year`, `import_return` (a filed T2 return or year-end
  statements as a `file_ref` or inline base64; Apex reads the GIFI lines, Schedule 8 and
  carry-forwards, links the year to the prior one and returns tie-out checks; an existing
  imported/manual year needs `replace=true`, a finalized one is never replaced; LOW),
  `update_year` (MEDIUM; corrections by GIFI code, Schedule 8, carry-forwards), `generate_draft`
  (LOW; accrual revenue from issued invoices, expenses by GIFI code net of ITCs, CCA continuing
  from last year's closing UCC, Schedule 1, an Ontario CCPC tax estimate and a checklist of what
  needs a person; replaces only an earlier GENERATED draft) and `export_pdf` (READ; the PDF is
  staged as a `file_ref`, never returned to the model). Apex does the reading, the accounting and
  every number; nothing is filed with the CRA and FINALIZED stays an app-only action. The audit
  whitelist is workspace, year and the `replace` flag only: never GIFI amounts, notes or files.
  Computed vs claimed: every GIFI line carries `computed_amount` (bookkeeping in the year's exact
  dates, never stored, null when there is no bookkeeping, never 0), `claimed_amount` (stored; `amount`
  is the same figure), `variance`, `source` (COMPUTED/MANUAL/IMPORTED), `override_reason` and
  `expense_count`. `apex_tax_update_year` lines take `claimed_amount` (or `amount`), `override_reason`
  (Apex requires it on a prepared year when the claim differs) and `reset_to_computed`; a claim is
  never replaced when bookkeeping changes, and a year recorded as filed externally or assessed is
  refused (amendments are started in the Apex app, never by a tool). `apex_tax_get_line_detail`
  (READ) lists the records behind one computed amount; `apex_tax_preview_draft` (READ) shows what
  generating would store, line by line. `apex_tax_get_year` takes `compare_with_bookkeeping`, left
  unset so Apex decides: a draft or manual year being prepared always carries computed amounts, a
  filed return is shown as reported (missing bookkeeping for a filed year is a coverage note, not
  an error); true/false force it. Expense categories map to GIFI lines per workspace
  (`apex_list_category_gifi` READ, `apex_set_category_gifi` MEDIUM with a preview; a null code goes
  back to Apex's built-in mapping; only expense lines or capital cost lines such as 1774 are
  accepted, and a capital category such as Capital Equipment is a Schedule 8 addition and balance
  sheet cost, never an expense). Changing a mapping rewrites no stored year: the draft keeps its
  claimed amounts until `apex_tax_generate_draft` refreshes it. `apex_list_expense_categories` adds
  `gifi` (code, description, explicit) to business categories: Apex's built-in line, not a
  workspace's own choice. The tax assumptions (CCPC, province, business limit, prior-year AAII/taxable capital,
  income class overrides, capital contributions, shareholder loan, GST/HST payable) are
  `tax_attributes`; Apex never assumes silently. Audit adds only `compare_with_bookkeeping` and the
  line `code`.
- GST/HST returns (`apex_gst_*`, `providers/apex/gst_return.py`, capability `gstReturns`, incorporated
  BUSINESS workspaces) wrap Apex's `/api/gst-returns` REST API (scopes `apex:gst.read|write`): `list_periods`,
  `get_period`, `import_return` (a filed GST34 return or notice of assessment; LOW), `update_period` (MEDIUM;
  GST34 lines 101-115, instalments, notes, payment date), `generate_draft` (LOW; invoices and ITCs for the
  period, regular or quick method, zero-rated foreign invoices; replaces only an earlier GENERATED draft) and
  `export_pdf` (READ; staged `file_ref`). Same DRAFT/FINALIZED and IMPORTED/GENERATED/MANUAL model as the T2
  tools; FINALIZED is set only by an Apex GraphQL mutation, never a tool, and a finalized period is never
  replaced. Figures only: no business number or account number is stored, returned or audited (the audit
  whitelist is workspace, period dates and `replace`). A paid period with a balance owing is synced into
  Apex's `GstRemittance`. Apex does every calculation and tie-out; every description says the output is
  working papers, nothing is sent to the CRA and a person files the return.
- T2 fiscal years (`apex_tax_*`) are dated by the workspace's fiscal year end as month + day (year labelled
  by the calendar year it ends in; `fiscal_year_start/end` on update, generate_draft and import override
  it, and a mismatch is flagged, never changed silently). GIFI total/subtotal lines are stored as reported
  figures and used only as tie-out checks, never summed. `apex_tax_update_year` creates a MANUAL year when
  none exists; a generated draft edited by hand becomes MANUAL and is never regenerated over. Large returns
  use `apex_tax_create_import_upload` -> signed `PUT /uploads/<id>` -> `apex_tax_complete_import_upload`
  (same `receipt_uploads` table, `expense_id = "tax-import"`; each completion tool refuses the other's rows).
- `apex_get_business_settings` (`providers/apex/business_settings.py`, READ, capability `businessSettings`,
  BUSINESS and RENTAL; Personal is refused) wraps `GET /api/business-settings` (scope `apex:settings.read`):
  names, kind, fiscal year end and current range, GST/HST registration, frequency, method and current
  period, home-office %. Unset fields are null. Apex never selects the business number, GST/HST, payroll
  or other CRA program account numbers or bank details, so they cannot be returned.
- Business revenue (`apex_revenue_summary`, `providers/apex/read.py`) wraps Apex's
  `GET /api/invoices/revenue` (scope `apex:invoicing.read`, capability `invoicing`): every
  client of the workspace unless `client_id` is given, invoice subtotals before GST/HST,
  `basis` paid (by payment date, Apex's revenue rule) or invoiced (sent+paid by issue date).
  `currency` is CAD by default (USD invoices converted at the Bank of Canada rate on each
  invoice's date), USD (everything converted to USD) or `separate` (each currency totalled
  natively, no conversion). Apex does the conversion and totals; never the model or gateway.
  Revenue is not in the transaction ledger, and timesheets only cover timesheet-billed clients.
- Apex has no keys, no stored credentials and no default workspace. The user's Clerk
  token is audience-bound to the gateway and is **never forwarded** (MCP token
  passthrough is forbidden). For each call `gateway.providers.apex.client.apex_credentials`
  validates `workspace_id` against the user's workspaces and mints a short-lived,
  Apex-only JWT with `gateway.oauth.downstream.mint_apex_token` (`sub` = verified Clerk
  subject, `act` = this gateway, `scope` = the tool's scope, `wid` = the workspace,
  `aud` = `APEX_MCP_AUDIENCE`), signed with `GATEWAY_SIGNING_KEY`; Apex verifies it
  against `/.well-known/apex-jwks.json`. Never log or audit minted tokens (only `jti`,
  scopes, `workspace_id`).
- Expense tools (`providers/apex/expenses.py`): `apex_list_expense_categories` is user-level
  (`apex_user_credentials`, scopes `apex:expenses.read|write`). `apex_create_expense` and
  `apex_upload_expense_receipt` **require `workspace_id`** (from `apex_list_workspaces`),
  validated with `apex_credentials(capability="receiptReview")`; it is sent to Apex
  (`workspaceId` in the body / `?workspaceId=` on the receipt upload) so the AI scan categorizes against that workspace. Apex books the expense right
  away as a NEEDS_REVIEW transaction in that workspace (counted as valid, highlighted in
  expense lists, also shown in the user's Apex inbox; rental workspaces link it to their
  default property; `also_workspace_ids` links it to further workspaces, e.g. rental +
  business) once amount and date are known (given or AI-scanned from the receipt). Optional
  `business_share_percent` (default 100) and `gst_percent` (GST/HST included in the amount,
  default 13, 0 = none) are sent as `businessSharePercent`/`gstPercent` and saved on business
  workspaces (native or linked). Rejecting
  in the inbox moves it to the Apex trash. LOW tier because the review is the human gate. Receipts are sent inline in the tool
  call: `base64Content` + `contentMimeType` (a `data:` prefix, line breaks, URL-safe alphabet
  and missing padding are tolerated) or a `file_ref`/`receipt_file_ref` from the Gmail
  download, either when creating the expense or via `apex_upload_expense_receipt` to attach to
  an existing one. Files over ~100 KB use the two-step same-origin flow
  (`apex_create_receipt_upload` -> signed single-use `PUT /uploads/<id>` -> `apex_complete_receipt_upload`;
  `providers/apex/receipt_uploads.py`, `api/uploads.py`, `docs/apex-receipt-upload.md`; bytes are held
  encrypted in `receipt_uploads`, never on another host). A `sha256:<hex>:<path>` file reference
  the client app did not fill in gets a clear `invalid_input` (no expense is booked).
  Apex refuses duplicate expenses with 409 `duplicate_expense`, surfaced as error code
  `duplicate` (Apex's message names the existing item): the same `externalRef` (a repeated
  call), the same receipt file (the gateway sends `fileSha256` on create), or the same amount,
  UTC day and matching merchant as an open inbox draft or a non-trashed transaction. A
  receipt-only create is checked again after the scan (`discardIfDuplicate=true` on the
  upload deletes the fresh draft), so a duplicate is never created.
- Every workspace-scoped Apex tool takes a required `workspace_id` (from
  `apex_list_workspaces` / `apex_wealth_list_workspaces`). A tool is *permitted* when
  one of the caller's Apex workspaces has its `ToolSpec.required_capability`
  (`ApexUpstream.permits`, workspaces cached ~60s per Clerk subject). Permission is
  checked at discovery (`tools/list`, widgets), on the consent and `/access` pages
  (`policy.permitted_catalog`) and at call time (`policy.enforce` -> `forbidden`), always
  intersected with the client grant. Apex re-checks membership and capability itself.
- `/mcp/finance` (shown as "Market") registers `system_get_current_time` plus `finance_*` read-only
  exchange-rate tools (public API, no per-user credentials; default quote IRR).
- `/mcp/web` (shown as "Web Search", `AccessMode.AUTHENTICATED_SHARED`, READ-only) registers
  `system_get_current_time` plus `web_search` and `web_fetch_page`; its own mount exposes them as
  `web_search` and `fetch_page` (`Connector.google_names`). `providers/websearch/` runs a pool of
  tokens per provider (Tavily, Firecrawl, Exa, Linkup): `router.py` owns provider order and
  failover, `pool.py` token health (working / rate_limited / out_of_quota / invalid), monthly
  usage and round-robin, `adapters/` one httpx adapter per provider that maps results to one shape
  and classifies HTTP errors into `TokenFailure` (try the next token) or `ProviderFailure`.
  Tokens come from `WEB_SEARCH_<PROVIDER>[_BACKUP]_TOKENS` (`nickname=token,...`) or, for
  administrators (`GATEWAY_ADMIN_SUBJECTS`, Clerk subjects), from the encrypted `web_search_tokens`
  table via the private `/api/web-search` routes on `/connections`. Identify tokens by nickname in
  logs and errors, never by value; the audit whitelist records `depth`/`max_results` only. Searches
  are cached in memory for 6 hours (never persisted). Docker only passes the env vars listed in
  `docker-compose.yml`, so add any new setting there too. See the README ("Web search tokens").
  `/mcp/web` also accepts one optional static bearer key (`WEB_SEARCH_MCP_API_KEY`, >= 32 chars) so
  Open WebUI can use it without per-user OAuth or a consent page: `identity/api_key.py` honors it
  only when the mount resource is exactly `/mcp/web` (constant-time compare, never logged), it maps
  to the fixed identity `service:web-search-key` (`source="api_key"`), and
  `access.policy.tool_allowed` lets that identity use only `system_get_current_time` and tools of
  the `web` connector. Do not extend the key to any other mount or connector.
- `/mcp/recipes` registers `system_get_current_time` plus `recipes_*` tools
  (get/list/search/save/update/delete plus add/delete feedback) backed by Couchbase Capella. Capella is
  optional: without `CAPELLA_*` settings the tools return
  `storage_not_configured` and nothing else is affected. See
  `docs/recipes-capella.md`.

Mount every MCP app behind `IdentityMiddleware`, requiring verified Clerk OAuth
with resource audience and client identifier. Legacy headers and static tokens are rejected (the one exception is the optional `/mcp/web` key below). Do not create separate
backend services for Calendar/Drive/Tasks just to support product selection.

## Layout

```
src/gateway/
  app.py            ASGI app factory (create_app)
  config.py         Settings (pydantic-settings, reads .env); get_settings() cached
  db/               engine + session_scope, ORM models, Base
  crypto/           Fernet token encryption (get_cipher)
  identity/         AuthenticatedUser, header-based identity resolution
  mcp/              MCPServer build + IdentityMiddleware / current-user ContextVar
  oauth/            Google OAuth flow (scopes, Flow, signed state) + routes
  policy/           confirmation-token policy seam (confirm.check)
  audit/            Capella audit writer (30-day expiry) + input redaction (summarize_input)
  providers/        provider-agnostic ToolSpec/registry + provider modules
    google/
      client.py         authorized Google API service builders
      connections.py    connection/token persistence + refresh
      calendar/         read.py (read tools), write.py (mutating tools), common.py
    recipes/          Capella-backed recipe book (models, read, write, common)
    websearch/        web search pool: adapters/, pool, router, cache, store, admin, report
    wger/             wger fitness tools: client.py (HTTP + per-user key), common.py, service.py,
                      metrics.py (shared log totals), coaching/ (Capella-backed coaching tools)
                      (kept as one provider; tools are mounted as the `fitness` connector)
                      (connect/disconnect), one module per tool group, analytics.py
  storage/capella/  lazy shared Capella client, OwnedDocumentRepository, storage errors
  access/           client grants, `/access` permissions page, `/connections` status page
migrations/         Alembic migrations
tests/              pytest suite (some DB-backed, auto-skip without Postgres)
skills/             versioned agent skills (docs only; not in the Docker image, see skills/README.md)
scripts/            local dev helpers; capella_admin.py (check/indexes/export, operator-only)
```

## Setup & common commands

Dev tooling runs in the host virtualenv (`.venv`), **not** in the Docker image —
the image is the lean runtime (`uv sync --no-dev`, no tests, no pytest/ruff).

```bash
uv sync --extra dev                      # install deps into .venv (dev tools are an extra)
cp .env.example .env                     # then fill in real values
# provision the local Postgres role + db (credentials per .env):
sudo -u postgres psql -c "CREATE ROLE workspace_mcp LOGIN PASSWORD 'wmcp_local_dev_pw';" \
                      -c "CREATE DATABASE workspace_mcp OWNER workspace_mcp;"
.venv/bin/alembic upgrade head           # apply migrations
.venv/bin/python -m pytest -q            # run tests
.venv/bin/ruff check src tests           # lint (must be clean)
```

DB-backed tests skip automatically when Postgres is unreachable, so the unit
suite still runs anywhere.
**The test database is the live development database** (the running gateway shares it). A DB-backed
test must never commit: run it in a session that is always rolled back (see
`tests/test_fitness_rename_migration.py`), and use `itest-` users. A committed migration test once
renamed a connected client's real grants back to `wger_*`, which hid every Fitness tool from that
client. Authorization is logged as `authz.discovery` / `authz.denied` lines on `gateway.access`
(client id, policy source and version, registered/authorized/filtered counts, denial reason; never
tokens or user data); grants are read per request, so there is no permission cache to invalidate. The host venv and the Docker container share the same
local Postgres (host `127.0.0.1:5432`, container `host.docker.internal:5432`).

Run the server locally: `uv run uvicorn gateway.app:create_app --factory --reload`.

## Architecture conventions

- **Every tool is a `ToolSpec`** (`providers/base.py`) registered via a provider
  module's `register(registry)` entrypoint, wired through a `Connector` entry in
  `connectors/registry.py`. Mounting, tool filtering and error classification
  derive from that list.
- **One uniform pipeline** (`providers/registry.py`) wraps every call:
  resolve identity → validate input → policy/confirm → execute handler →
  queue audit. This is the single chokepoint for identity enforcement and audit.
- **Risk levels.** `RiskLevel.READ` executes directly. `RiskLevel.MUTATING` tools
  have a tier (`RiskTier`): `LOW` executes directly, `MEDIUM` asks the user in chat.
  `ToolSpec.default_tier` is MEDIUM unless `requires_confirmation=False`; each user may
  override it per tool (`user_tool_settings`, set on `/access`, applies to every
  OAuth client; `access.policy.effective_tier`). A MEDIUM call returns
  `confirmation_required` with a `question`, `instructions` and a signed
  `confirmation_token` (`CONFIRMATION_TOKEN_TTL_SECONDS`, 600): the model must ask the
  user, and only after an explicit yes re-invoke with that token. Every mutating tool
  therefore accepts `confirmation_token`. Provide a `preview_builder` on the spec for a
  human-readable question. Outward-facing actions (sending email, etc.) must default to
  MEDIUM.
- **Audit must never leak secrets.** `audit/log.py` summarizes input from a
  per-tool whitelist of safe scalar fields; free-text (queries, summaries,
  descriptions) and tokens are dropped. Add a `_SAFE_FIELDS` entry for each new
  tool — default is "record nothing".
- **One audit document per call**, including failures, written to Capella (scope
  `CAPELLA_AUDIT_SCOPE`, collection `CAPELLA_AUDIT_COLLECTION`) with a per-document
  expiry of `AUDIT_RETENTION_DAYS` (30). Records are queued after the call's outcome is
  known and written best-effort on a background thread (`audit.log.record_audit`): an
  audit failure or an unconfigured Capella never fails a tool call (Capella unset =
  audit is disabled with one warning). There is no Postgres audit table.
- **Tokens are encrypted at rest** (Fernet) and refreshed under a row lock.
  Open WebUI never receives Google tokens.
- **Document storage (Capella).** Storage-backed providers use
  `storage/capella.OwnedDocumentRepository` — never the SDK directly. It builds
  owner-scoped keys (`user::<uuid>::<type>::<uuid>`), verifies ownership on
  read (mismatch = `not_found`), injects `d.owner_user_id = $owner` into every
  SQL++ query, and binds all values as named parameters. The owner is always
  `CallContext.user_id`; never accept it from tool input. Never expose raw
  SQL++, backup, or admin operations as tools. Add one scope per domain in the
  shared bucket and document any index in `scripts/capella/`. Storage errors
  carry stable codes; never return SDK exceptions or connection details.
- **Tool naming** is provider-prefixed: `google_calendar_list_events`, etc. The full rules
  (verbs, mounts, compatibility) are in `spec.md` §Tool Naming. Bare-name mounts
  (`Connector.google_names`) are an alias layer only: write descriptions and field help with
  internal names and the mount rewrites them (`providers.registry.resolve_names`). Never name a
  tool from another connector in model-visible text; say what to pass ("a file_ref from an email
  attachment download"). The one exception is `ToolSpec.related_tools`: a sentence naming another
  tool that is appended only on mounts that serve that tool. `tests/test_tool_discovery.py` fails when a mount's text names a tool
  that is not on it. Two tools may not share an exposed name on one mount, and an alias for an
  unregistered tool fails construction.
- **Discovery schema.** `tools/list` advertises the provider input model's JSON schema
  (`providers.registry.published_schema`): field descriptions, limits, enums and defaults, plus
  `confirmation_token` on mutating tools. Put guidance in `Field(description=...)` and limits in
  the model. Validation still happens only in the pipeline (`invalid_input`, audited), never in
  MCPServer.
- **Minimal OAuth scopes.** Only request scopes for tools actually registered in
  `build_mcp()` (incremental authorization). Product-specific OAuth starts use
  the relevant product scopes only. When you wire up a new provider module, union
  its scopes into `DEFAULT_SCOPES` and enable it in `OAUTH_ENABLED_PRODUCTS` in
  `oauth/google.py` at the same time — not before.

## Web pages

`/connections`, `/access` and the consent page are plain HTML/CSS/JS in `src/gateway/access/`
(`page.css`, `ui.js`, one script per page; fonts in `access/fonts/`, served from
`/access/fonts/`). Light only. Their CSP has no inline styles or scripts, so style with classes,
and put server data on the page with `textContent` (`el()` in `ui.js`), never as HTML.
Permission screens show each tool's title, one-line summary and Read/Change/Delete group from
`access/labels.py`; the long model description is not shown.

## Adding a tool (checklist)

1. Define a pydantic input model and a handler `(model, ctx, session) -> result`.
2. Build the authorized client via `providers/google/client.py`.
3. Register a `ToolSpec` with the right `RiskLevel` (+ `preview_builder` if mutating).
4. Add a `_SAFE_FIELDS` whitelist entry in `audit/log.py` and a one-line summary in
   `access/labels.py` (`tests/test_tool_labels.py` fails without it).
5. If it needs a new Google scope, add it to `oauth/google.py` and `DEFAULT_SCOPES`.
6. Wire the module's `register()` into a `Connector` in `connectors/registry.py`.
7. Add tests; run pytest + ruff.

## House rules

- Match the surrounding style: module docstrings, type hints, `from __future__
  import annotations`, ruff line length 100.
- Keep ruff clean and tests green before considering work done.
- Never log or persist raw tokens, file contents, or free-text event fields.
- Use Conventional Commits (`feat:`, `fix:`, `chore:`, `test:`, `docs:`, ...).
- Commit changes directly to `main` (no feature branch or pull request) unless the user says
  otherwise for that task.

## OAuth client permissions

Client grants are owner-scoped and OAuth-client-scoped explicit tool allowlists.
Every connector keeps its own `/mcp/<slug>` mount; `/mcp` remains compatible.
Filter discovery and enforce grants in the uniform pipeline before confirmation.
Only the interactive browser session may manage grants (with CSRF protection).
New tools are denied until selected. Never reintroduce key/header authentication, except the single
narrow exception for the shared web-search mount (`WEB_SEARCH_MCP_API_KEY`, `identity/api_key.py`).

## Connector access modes

`Connector.access_mode` defaults to `AccessMode.PERSONAL`: keep explicit tool grants
for user-owned data, including Recipes. Market (`/mcp/finance`) explicitly uses
`AccessMode.AUTHENTICATED_SHARED` for generic read-only data available to all signed-in
OAuth users. Never infer shared access from absent upstream credentials. Shared
connectors must contain only READ tools; MCP construction validates this invariant.

## MCP SDK

The gateway runs on `mcp` 2.x (`MCPServer`, formerly `FastMCP`; pinned `>=2,<3`). Things that differ from
1.x and that the code relies on: `ToolError` in `providers/registry.py` subclasses the SDK's, because any
other exception reaches the model only as `Error executing tool <name>`; stateless HTTP, the mount path and
transport security are arguments of `streamable_http_app()` (set by `GatewayMCPServer`); resource URIs are
plain strings; the OAuth `securitySchemes` hint is published in each tool's `_meta`, since 2.x drops unknown
top-level tool fields. The schema helper reaches `_tool_manager` (no public hook for a hand-built schema).
