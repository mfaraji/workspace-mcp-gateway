> Authentication change: client access is now OAuth-only. Shared keys, forwarded
> user identity, and `wmcp_` tokens are rejected. See [OAuth client permissions](docs/client-permissions.md)
> for the current setup; legacy examples below are historical and must not be used.

# Workspace MCP Gateway

A multi-user MCP gateway for [Open WebUI](https://github.com/open-webui/open-webui).
Each Open WebUI user connects their own Google Workspace account; the gateway
exposes Streamable HTTP MCP endpoints and keeps provider integrations modular.

This is the **V1 vertical slice**: gateway skeleton, Postgres schema, Google
OAuth with encrypted token storage, and Google Calendar, Drive, and Tasks read
tools. See
[`spec.md`](./spec.md) for the full design and roadmap.

## Architecture

```
Open WebUI -> workspace-mcp-gateway
                ├─ identity/trust-boundary layer   (src/gateway/identity)
                ├─ MCP Streamable HTTP server       (src/gateway/mcp)
                ├─ tool registry + policy layer      (src/gateway/providers, policy)
                ├─ provider modules (google/calendar) (src/gateway/providers/google)
                ├─ Postgres token/audit store        (src/gateway/db)
                └─ optional Capella document store   (src/gateway/storage/capella)
```

The gateway owns all user-provider connection state. Open WebUI never receives
Google refresh tokens.

## Local development

### 1. Toolchain

- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)
- A local PostgreSQL 16 server

### 2. Postgres (local server)

Create a dedicated role and database on the host Postgres:

```sql
sudo -u postgres psql <<'SQL'
CREATE ROLE workspace_mcp LOGIN PASSWORD 'wmcp_local_dev_pw';
CREATE DATABASE workspace_mcp OWNER workspace_mcp;
GRANT ALL PRIVILEGES ON DATABASE workspace_mcp TO workspace_mcp;
SQL
```

The provided Docker setup runs only the gateway app. It expects this host
Postgres database to already exist.

### 3. Environment

```bash
cp .env.example .env
# Generate secrets:
python -c "from cryptography.fernet import Fernet; print('TOKEN_ENCRYPTION_KEY=' + Fernet.generate_key().decode())"
python -c "import secrets; print('SESSION_SECRET=' + secrets.token_urlsafe(48))"
# Fill in GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET from a Google Cloud OAuth
# client (Web application) whose redirect URI is:
#   http://localhost:8000/oauth/google/callback
```

For local testing without a reverse proxy, set `DEV_TRUST_ALL_ORIGINS=true` so
plain `X-Open-WebUI-*` identity headers are honored.

### 4. Install, migrate, run

```bash
uv sync --extra dev
uv run alembic upgrade head
uv run uvicorn gateway.app:create_app --factory --reload
```

To run the app in Docker against the host Postgres instead:

```bash
docker compose up --build
```

The compose service uses host networking so the container can reach the host
Postgres through `127.0.0.1`. The default `DATABASE_URL` is:

```text
postgresql+psycopg://workspace_mcp:wmcp_local_dev_pw@127.0.0.1:5432/workspace_mcp
```

Set `DOCKER_DATABASE_URL` in `.env` if your host Postgres uses a different port,
database, user, or password. The container runs `alembic upgrade head` before
starting Uvicorn.

To deploy on a server, run `scripts/deploy.sh` (fast-forwards `main`, rebuilds,
restarts, and waits for `/health`), or `DEPLOY_HOST=user@host DEPLOY_DIR=/path
scripts/deploy.sh` to run it over SSH.

Health checks:

```bash
curl localhost:8000/health   # liveness
curl localhost:8000/ready    # readiness (checks DB connectivity)
```

### 5. Connect a Google account

Open in a browser (with the identity header injected by a dev proxy, or with
`DEV_TRUST_ALL_ORIGINS=true` and a header-injecting browser extension):

```
http://localhost:8000/oauth/google/start
```

### 6. Call MCP tools

Open WebUI door (header identity + shared secret):

```bash
curl -sS localhost:8000/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'X-Gateway-Auth: <GATEWAY_SHARED_SECRET>' \
  -H 'X-Open-WebUI-User-Id: alice' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

`/mcp` remains the backward-compatible all-tools endpoint. Open WebUI admins can
also register product-specific tool servers on the same backend:

- `http://127.0.0.1:8000/mcp/calendar`
- `http://127.0.0.1:8000/mcp/drive`
- `http://127.0.0.1:8000/mcp/tasks`
- `http://127.0.0.1:8000/mcp/gmail`

Gmail: create a Gmail label named `agent-access` (override with `GMAIL_ACCESS_LABEL`)
and apply it to the messages the agent may see. Search/read only return labelled
messages; the agent can create, update and delete HTML/text **drafts**. It can send one of
its own drafts only with `google_gmail_send_draft`, which no client has until the user ticks
it on the access page, asks first, and sends only the exact version that was shown. Existing users must re-authorize Google (`product=gmail`) to grant the
`gmail.readonly` and `gmail.compose` scopes. These are restricted scopes: keep the
Google OAuth app in testing mode until it passes Google verification.

Drive folder sharing: by default the assistant sees every file a connected Drive
account can open. On `/connections`, **Sharing…** next to a Drive account limits it to
chosen folders (up to 25, subfolders included, shared drives allowed). Files outside
them are `not_found` to every Drive tool, new files need a `parent_id` inside them,
and the chosen folders themselves cannot be moved or trashed by a tool. Going back to
the whole Drive needs an explicit confirmation.
- `http://127.0.0.1:8000/mcp/apex`
- `http://127.0.0.1:8000/mcp/apex-wealth`
- `http://127.0.0.1:8000/mcp/apex-sandbox` and `/mcp/horizon-research` (simulated accounts and
  research for an automation client; not part of `/mcp`, see `docs/client-permissions.md`)
- `http://127.0.0.1:8000/mcp/apex-transactions` (alias of `/mcp/apex`, kept for existing clients)
- `http://127.0.0.1:8000/mcp/telegram`
- `http://127.0.0.1:8000/mcp/fitness` (`/mcp/wger` is a hidden alias of it)
- `http://127.0.0.1:8000/mcp/finance`
- `http://127.0.0.1:8000/mcp/recipes`

Calendar exposes `system_get_current_time` plus `google_calendar_*`; Drive
exposes `system_get_current_time`, `google_drive_search_files`, and
`google_drive_get_file_metadata`; Tasks exposes `system_get_current_time` plus
`google_tasks_*`; Apex exposes `system_get_current_time` plus `apex_*`
(`apex_list_workspaces`, `apex_list_clients`, `apex_list_timesheets`,
`apex_get_last_timesheet`, `apex_create_invoice`, `apex_create_timesheet`,
`apex_update_timesheet`, `apex_update_invoice_status` to send an invoice or mark it paid) against the
[Apex invoicing/timesheet REST API](../apex/docs/api/invoice-rest.openapi.yaml).
There are no Apex API keys: sign in with Clerk OAuth and pass `workspace_id` (from
`apex_list_workspaces`) on every workspace-scoped call.

Apex Invest (`/mcp/apex-wealth`) exposes `system_get_current_time` plus read-only
`apex_wealth_*` tools: `apex_wealth_list_workspaces`, `apex_wealth_list_accounts`,
`apex_wealth_get_accounts_summary` (cash and liabilities),
`apex_wealth_get_investments_summary`, `apex_wealth_get_positions`,
`apex_wealth_list_manual_holdings`, and `apex_wealth_get_net_worth_history`, against the
[Apex wealth REST API](../apex/docs/api/wealth-rest.openapi.yaml). Wealth data only
exists in PERSONAL workspaces; each of these tools takes a `workspace_id`.

Apex Finance (`/mcp/apex`) also answers questions about spending and
income in any language ("how much were my water bills this year?", "how much did we
spend on clothing?") with read-only `apex_transactions_*` tools (workspaces come from
`apex_list_workspaces`): `apex_transactions_find_categories`,
`apex_transactions_summarize`, `apex_transactions_search`,
`apex_transactions_find_merchants` and, for rental workspaces,
`apex_transactions_list_properties`, against the
[Apex transactions query REST API](../apex/docs/api/transactions-query.openapi.yaml)
(scope `apex:transactions.read`, capability `transactionInsights`). Apex does no
language parsing: the model translates the question into category ids, a period and
filters, and every answer echoes how Apex interpreted them. It serves PERSONAL,
BUSINESS (business share of each expense) and RENTAL (recorded rental allocations)
workspaces; each tool takes a `workspace_id`.

**How the gateway reaches Apex.** The Clerk access token is issued for the gateway and
is never sent to Apex. For each call the gateway mints a short-lived (120 s) JWT valid
only for Apex's MCP REST API: `sub` is the verified Clerk user, `act` names the gateway,
`scope` is limited to the tool (e.g. `apex:clients.read`), `wid` pins the workspace and
`aud` is `APEX_MCP_AUDIENCE`. It is signed with `GATEWAY_SIGNING_KEY` (EC P-256 or RSA
PEM); the public key is served at `/.well-known/apex-jwks.json`. Configure Apex with
`GATEWAY_ISSUER` (= this `BASE_URL`), `GATEWAY_JWKS_URL` and `APEX_MCP_AUDIENCE`.
Apex accepts these tokens only on its `@McpAccessible` REST routes, never for its UI or
GraphQL API.

**Which tools a user gets.** Apex decides: a tool is available only if one of the
user's Apex workspaces has the capability it needs (invoicing/clients tools need a
BUSINESS workspace; wealth tools need a PERSONAL one). Unpermitted tools are hidden from
discovery and from the consent and `/access` pages, and return `forbidden` if called.
The per-client consent still applies on top (tool granted ∩ Apex permits).

Telegram exposes `telegram_list_destinations`, `telegram_read_posts`,
`telegram_send_message`, `telegram_edit_message`, `telegram_delete_message` and
`telegram_react`. Each user connects one BotFather token on `/connections` (or
Settings → Integrations); the token is validated and encrypted without entering model
context. Channel aliases are accepted only after the gateway verifies that the
bot is a channel administrator with permission to post.

**Channels** on the Telegram row of `/connections` sets, for each channel and each
client, whether it may read, send, edit, delete and react, and whether an action runs
directly or asks you first. A new channel is read only. Edit and delete apply only to
posts sent through the gateway. Reading uses a Telegram webhook at
`BASE_URL/webhooks/telegram/…`, so `BASE_URL` must be public https, and only posts made
after the channel is added are visible; they are stored encrypted for 30 days. If the
bot's updates already go to another program, the gateway leaves that alone and reading
stays off (use a separate bot).

Private Telegram settings routes use the same trusted headers as MCP:

- `GET /api/telegram/status`
- `GET /api/telegram/channels` and `PUT /api/telegram/permissions`
- `PUT` / `DELETE /api/telegram/connection`
- `POST /api/telegram/destinations`
- `POST` / `DELETE /api/telegram/destinations/{alias}`

Fitness (`/mcp/fitness`; `/mcp/wger` still serves the same tools) exposes
`system_get_current_time` plus 92 `fitness_*` tools backed by a
[wger](https://wger.de) server (`WGER_BASE_URL`, default wger.de): workout logs and sessions,
routines, body weight and measurements, the food diary and training analytics, plus five coaching
tools (context, versioned strategy, whole-plan creation, future-only rebalancing, recovery
check-ins) that keep personal coaching data encrypted in Capella. Each user pastes
their own wger API key on `/connections`; it is validated, encrypted and never reaches the
model. Deletes ask for confirmation first. Setup and tool list: [docs/wger.md](docs/wger.md).

Private wger routes (browser session + CSRF, like Telegram's):

- `GET /api/wger/status`
- `PUT` / `DELETE /api/wger/connection`

Recipes (`/mcp/recipes`) exposes `system_get_current_time` plus `recipes_get`,
`recipes_list`, `recipes_search`, `recipes_save`, `recipes_update`,
`recipes_delete`, `recipes_add_feedback`, and `recipes_delete_feedback` (deletes require
confirmation). Recipes are stored per user in
Couchbase Capella; Capella is optional — without `CAPELLA_*` settings the gateway
starts normally and the recipe tools return `storage_not_configured`. See
[`docs/recipes-capella.md`](docs/recipes-capella.md) for Capella Free Tier setup,
RBAC, IP allowlisting, indexes, Docker configuration, connection testing, MCP
client registration, search limitations, and JSON backup/export
(`scripts/capella_admin.py`).

## Open WebUI Drive attachments

The trusted Open WebUI backend can use the private HTTP integration routes to
provide a search-first attachment selector without exposing Google credentials:

- `GET /api/drive/status`
- `GET /api/drive/files?q=&page_token=&page_size=`
- `GET /api/drive/files/{file_id}/content`

These routes require the same trusted Open WebUI identity headers and
`X-Gateway-Auth` shared secret as MCP. They search shared files and Shared
Drives, resolve shortcuts, export Google Docs/Sheets/Slides to DOCX/XLSX/PPTX,
and reject post-export downloads over 50 MB. The Open WebUI backend must set:

```text
ENABLE_WORKSPACE_MCP_GATEWAY_DRIVE=true
WORKSPACE_MCP_GATEWAY_URL=http://127.0.0.1:<gateway-port>
WORKSPACE_MCP_GATEWAY_SHARED_SECRET=<same value as GATEWAY_SHARED_SECRET>
```

The URL and secret are server-only; `/api/config` exposes only the enabled
feature boolean. A user may have one active Google account for V1. Reauthorizing
the same account extends its scopes; connecting a different account returns an
explicit conflict.

Native-client door (static bearer token, works from anywhere incl. the public proxy):

```bash
# Mint a token for a user (shown once):
python -m gateway.tokens create --user alice --name cursor-laptop
python -m gateway.tokens list --user alice
python -m gateway.tokens revoke <prefix>

curl -sS https://your-host/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'Authorization: Bearer wmcp_...' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

## OAuth for ChatGPT and headless MCP clients

Clerk OAuth is required for MCP clients (except the explicitly configured
Web Search API key on `/mcp/web`). Product mounts and `/mcp` are protected
resources; HTTPS nginx forwards
`/.well-known/oauth-protected-resource[/mcp[/<product>]]` and OAuth callbacks to
the gateway. OAuth never carries Google, Apex, or Telegram credentials to the
client. A verified Clerk issuer and subject identify the same gateway user
across ChatGPT and CLI clients. The user is created on first use. Existing Open
WebUI provider connections can be reused through an explicit account link.

1. In a Clerk tenant, enable Google sign-in, OAuth, JWT access tokens, and a
   custom `mcp:tools` scope. Advertise this scope and assign it to the OAuth
   applications. Enable CIMD for clients that support it (including ChatGPT);
   enable DCR only if a required client lacks CIMD, because DCR allows public
   unauthenticated client registration. Set the default scopes for clients that
   omit `scope` to include `mcp:tools`. Require PKCE S256 for authorization-code
   clients, and keep consent enabled.
   Register every MCP URL clients will use as a Clerk MCP server resource and
   enable the OAuth audience claim (`aud_claim_enabled`). Clerk's management
   MCP provides `configure_mcp_server`: preview with `dry_run: true`, then save
   with `dry_run: false`. Register `/mcp` and any product URLs separately because
   the gateway checks the exact resource audience. The first resource setup can
   enable the audience claim; verify it is enabled after saving. Clients with
   tokens issued before this change must complete a fresh authorization flow.
2. For optional reuse of an existing Open WebUI account, create a
   **confidential** Clerk OAuth application for account linking. Allow
   `openid profile mcp:tools` and register the exact callback
   `https://mcp.ashpazi.shop/oauth/clerk/link/callback` (replace the hostname if
   your `BASE_URL` differs). Set `CLERK_ISSUER` to the Clerk HTTPS Frontend API
   issuer and set `CLERK_LINK_CLIENT_ID` and `CLERK_LINK_CLIENT_SECRET` in the
   gateway's private `.env`. Do not put the secret in Open WebUI or a CLI.
3. Rebuild/restart the gateway after updating its dependencies and run the
   Alembic `0004_oauth_identity_links` migration. If reusing an Open WebUI
   account, enable `ENABLE_WORKSPACE_MCP_GATEWAY_OAUTH_LINKING=true` in its
   backend, rebuild the fork, and restart it. The signed-in user then goes to
   Settings → Integrations → External MCP access, clicks **Link OAuth login**,
   completes Clerk sign-in, and refreshes the status. Removing the link stops
   access to that Open WebUI user's provider connections; the Clerk identity
   can still use its own gateway account.
4. Connect a client to the configured `BASE_URL` followed by `/mcp` or a product
   path such as `/mcp/telegram`. For Apex Finance on the current deployment, use
   `https://mcp.navak.top/mcp/apex` exactly. The root-level `/apex` path returns
   HTTP 404, and OAuth discovery may fall back to the all-tools `/mcp` resource.
   Verify the app's MCP URL, protected-resource metadata, and Clerk resource
   registration all match before attempting to reconnect an existing account.
   The gateway advertises Clerk authorization-server discovery,
   `mcp:tools` tool security schemes, and a `WWW-Authenticate` challenge. The
   authorization-code flow is handled by the client and Clerk, not by Open
   WebUI. For ChatGPT, enable Developer mode and add the HTTPS MCP URL as a
   connector. Test both list and mutating tools with a Clerk test user.

For a headless CLI, create a separate **public** Clerk OAuth application with
Device Authorization Grant and `mcp:tools` enabled. It has no client secret.
The helper below prints a verification URL and user code on stderr, polls at
Clerk's advertised interval, and writes only the access token to stdout. The
user completes approval on another browser-capable device. A CLI with native
OAuth device-flow support should use Clerk's advertised
`device_authorization_endpoint` directly and manage refresh tokens in its own
secure credential store. Fully unattended jobs can continue using revocable
`wmcp_` tokens; device-code login itself always requires user approval.
The helper supports `--offline-access --json` when a CLI needs to capture a
refresh token; treat that JSON as a secret and store it with owner-only access.

```bash
umask 077
.venv/bin/python scripts/mcp_oauth_device.py \
  --issuer 'https://YOUR_CLERK_FRONTEND_API' \
  --client-id 'YOUR_PUBLIC_DEVICE_CLIENT_ID' \
  --resource 'https://mcp.ashpazi.shop/mcp/telegram' \
  > /path/to/secure-token-output
```

**Current ChatGPT status (2026-10-25):** The user confirmed tools are available
after reconnecting and `system_get_current_time` returned the time successfully.
The earlier action-discovery failure was caused by missing
Clerk MCP resource registration and a disabled audience claim. Using Clerk's
management MCP, we registered `/mcp` and all six product URLs in the development
instance at `https://robust-ibex-65.clerk.accounts.dev` and enabled
`aud_claim_enabled`. The gateway's strict audience validation remains enabled.
Provider-specific actions and CLI device-flow verification are separate checks; see
[the investigation summary](docs/oauth-status-and-issues.md).

**Release gate:** Before relying on Clerk OAuth, verify a real
authorization-code token and a real device-code token have JWT `iss` equal to
`CLERK_ISSUER`, `aud` equal to the exact MCP resource URL, and `scope` containing
`mcp:tools`. The gateway intentionally rejects client-ID-only or unbound
audiences. Clerk resource registration and the audience-claim setting must be
configured before this test. If the test fails, investigate the resource,
audience setting, and token issuance flow without weakening audience validation.
With the gateway's Clerk settings present, check a token without displaying
it:

```bash
.venv/bin/python scripts/check_oauth_token.py \
  --resource 'https://mcp.ashpazi.shop/mcp/telegram' \
  < /path/to/secure-token-output
```

## Security model

Three front doors, all resolving to the same user and provider connections:

- **Open WebUI (header identity).** `X-Open-WebUI-User-Id/Email/Name` are trusted
  **only** when the request also presents the `X-Gateway-Auth` shared secret
  (`GATEWAY_SHARED_SECRET`), compared in constant time. Open WebUI must reach the
  gateway directly (e.g. `127.0.0.1:8000`), bypassing the public proxy so its
  headers survive. The public proxy strips `X-Gateway-Auth` and `X-Open-WebUI-*`,
  so a public caller can never assert header identity.
- **Native clients (bearer token).** Cursor / Claude Desktop authenticate with a
  per-user token minted by `python -m gateway.tokens`. Only the token's SHA-256
  hash is stored; revoke via `revoke`. A token maps to a `User`, reusing any
  Google connection made through Open WebUI. Users without a Google connection get
  an actionable `/oauth/google/start?ticket=...` link in the tool error.
- **OAuth clients.** Clerk access tokens must have a valid signature, issuer,
  expiry, exact resource audience, and `mcp:tools` scope. The verified issuer
  and subject map to one gateway user across OAuth clients. An explicit link
  lets that user reuse an existing Open WebUI user's provider connections;
  email similarity never creates a link. Unlink removes only that mapping, not
  the Open WebUI user's provider connections.
- **Deployment.** Terminate TLS at the proxy (`SSL_CERT`/`SSL_KEY` in
  `scripts/setup-nginx.sh`); bind the app to `127.0.0.1` and firewall its port so
  the only public route is through the proxy.
- Tokens are encrypted at rest with Fernet (`TOKEN_ENCRYPTION_KEY`).
- Tool calls are audited to Capella (`audit` scope, one document per call, expiring
  after `AUDIT_RETENTION_DAYS`, default 30) without logging tokens, file contents,
  full event descriptions, or recipe contents.
- Capella credentials stay server-side; only `couchbases://` (TLS) is accepted,
  and recipe documents are isolated per user by key and an owner check.

## Testing

```bash
uv run pytest
```

Capella integration tests are opt-in:
`CAPELLA_INTEGRATION_TESTS=1 uv run pytest tests/test_capella_integration.py`.

## Web search tokens

`/mcp/web` ("Web Search", available to every signed-in user) serves `web_search` and
`fetch_page`. `web_search` takes `query`, `max_results` (default 5, max 10) and `depth`
(`basic` or `deep`); results look the same whichever provider answered. Providers are tried in
this order: basic search Tavily, Firecrawl, Exa, Linkup; deep search Exa, Linkup, Tavily; page
fetch Firecrawl, Tavily. Identical searches within 6 hours come from a cache and use no quota.

Each provider can hold any number of tokens. Calls rotate across a provider's working tokens;
a rate-limited, out-of-quota or invalid token is skipped and the call retries on the next token,
then the next provider. If everything fails the error names the providers and token nicknames
tried (never token values).

### Add a token

Tokens have a **nickname** (2-64 characters: lowercase letters, digits, `-`, `_`; starts with a
letter) that identifies them in logs and errors. Either:

1. **Environment.** Add `nickname=token` to the provider's variable (comma-separated) and
   restart. Remove a token by deleting its entry.

   ```
   WEB_SEARCH_TAVILY_TOKENS=main=tvly-xxxx,second=tvly-yyyy
   WEB_SEARCH_TAVILY_BACKUP_TOKENS=paid=tvly-zzzz   # only used when no regular token works
   ```

   Variables: `WEB_SEARCH_{TAVILY,FIRECRAWL,EXA,LINKUP}_TOKENS` and `..._BACKUP_TOKENS`. In
   Docker, set them in `.env` (they are passed through `docker-compose.yml`).
2. **UI (administrators).** Put your Clerk user id in `GATEWAY_ADMIN_SUBJECTS`, open
   `/connections`, and use **Manage search tokens** on the Web Search card to add, reset or
   remove a token. These tokens are encrypted in the database, serve all users, and are always
   regular priority (only env tokens can be backups). Env tokens appear in the list but can only
   be changed in the environment.

Tokens belong to one provider *account*: several keys of one account share its rate limit and
free quota, so add keys from different accounts to add capacity.

### Health and quota

| State | Meaning | Recovers |
|---|---|---|
| working | in rotation | - |
| rate-limited | provider answered 429 | after `Retry-After` (else 60 s) |
| out of quota | provider said credits are used up, or the gateway's monthly budget is spent | 1st of next month (UTC) |
| invalid | provider rejected the token | when the token value changes, or an admin presses Reset |

Usage is counted per token per UTC month and a token is skipped *before* it would exceed
`WEB_SEARCH_<PROVIDER>_MONTHLY_LIMIT` (credits for Tavily/Firecrawl, USD for Exa/Linkup;
`WEB_SEARCH_BACKUP_MONTHLY_LIMIT` for backups, 0 = no cap). Logger `gateway.web_search` records
every state change, every failover and one usage line per token per day, by nickname only.

### Connecting with an API key (no sign-in)

Web search is the same for everyone and read-only, so a client such as Open WebUI can call
`/mcp/web` with one static bearer key instead of per-user OAuth. There is no sign-in, consent or
permission page on this path. The key is accepted on `/mcp/web` only (any other mount ignores it
and requires OAuth), and it can use only `web_search` and `fetch_page`.

```bash
python -c "import secrets; print('wsk_' + secrets.token_urlsafe(32))"   # at least 32 characters
# put it in .env as WEB_SEARCH_MCP_API_KEY=..., then: docker compose up -d
```

In Open WebUI add an MCP tool server with URL `<BASE_URL>/mcp/web`, Auth **Bearer**, and the key,
and give it public access. Rotate the key by changing it in `.env` and recreating the container.
All key calls are audited as one service identity (`auth_source=api_key`). OAuth clients keep
working on the same mount; leave `WEB_SEARCH_MCP_API_KEY` empty to disable the key.

## Connections page

Sign in at `/connections` to see every connector, whether you have connected it, the linked accounts and what each shares, and its `/mcp/<slug>` URL. Rows offer Google accounts (add, default, sharing, disconnect), the Telegram bot and its channels, the wger API key and, for administrators, the web search tokens. What each client may do is set at `/access`.
