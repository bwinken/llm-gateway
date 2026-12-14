# AGENTS.md

Guidance for coding agents (Claude Code, Codex, Cursor, Copilot, ...) in this repository. `CLAUDE.md` imports this file; the rules for one area of the code are in `.claude/rules/`, listed under *Rules by area*.

OpenAI- and Anthropic-compatible reverse proxy in front of on-prem vLLM servers, Azure OpenAI and AWS Bedrock, with per-user API keys, budgets, concurrency limits and usage billing. FastAPI + httpx + SQLModel/PostgreSQL + Jinja2.

## Finding your way

- **[docs/architecture.md](docs/architecture.md) is the reference**: read the section for a subsystem before changing it. Every path and what lives there is [docs/repo-map.md](docs/repo-map.md).
- To find where something is, `uv run python scripts/search.py <words>` ranks the concepts, doc passages, rules, code and tests by your words (English or Chinese), each as `path:line` to read.
- Before changing a file you do not know, `uv run python scripts/ontology.py about <file>` prints the concepts that live there, what is easy to get wrong about each, the rule files written for it, the rule sections that name it and the tests to run.
- The rules are in two places: those under *Rules* below hold for every file; those of one area are in `.claude/rules/<area>.md`. Claude Code loads an area's file by itself when it reads a file the area's `paths` name; any other agent reads the area's file before changing one of them (`ontology.py about <file>` names it).
- When you change behavior, update that section of `docs/architecture.md` and the area's overview. When you add a rule someone could easily break, add a line under the bold section it belongs to: here when it holds for every file, else in the area's file. A new file of an area goes in that file's `paths`.

## Commands

```bash
uv sync                                    # install
uv run fastapi dev app/main.py             # run with auto-reload
uv run pytest tests/ -q                    # all tests (CI runs the same)
uv run pytest tests/test_messages.py::TestX::test_y -v   # one test
uv run ruff check . [--fix]                # lint (CI runs the same)
uv run alembic upgrade head                # apply migrations
uv run alembic revision --autogenerate -m "description"
uv add <package>                           # add a dependency (commit uv.lock too)
uv lock                                    # after raising `version` in pyproject.toml (every PR does; commit uv.lock)
uv run python scripts/ontology.py about <file|table|route|setting|name> [--full] [--rules]   # what it is about, before changing it (or --changed)
uv run python scripts/search.py <words> [--kind rule|code|...] [--json]   # the whole repo searched by your words: concept, docs, rules, code, tests
uv run python scripts/ontology.py search <words> [--lang zh]   # the concepts your own words describe, English or Chinese, best first
bash scripts/build_css.sh [--check]        # rebuild app/static/css/tailwind.css after a template's classes change (CI checks)
docker build -f deploy/migration/Dockerfile -t llm-gateway:dev .   # gateway image (deploy/migration/README.md)
```

## Layout

| Path | What lives there |
|---|---|
| `app/main.py` | The app: lifespan (database, httpx clients, background loops and jobs), middleware |
| `app/core/` | Configuration (`config.toml`), authentication (API keys, the SSO token check, Keycloak, API tokens), dependencies (`deps.py`), browser security, API versions, `/docs` text |
| `app/routers/` | The HTTP surface: the model API (`v1_api`), the account endpoints (`account_api`), `azure_api`, `aws_api`, `auth_api`, `mcp_api`, `health_api`, `web_ui`, `dashboard/`, `admin/` |
| `app/services/` | Everything else, a module per concern: the backends and their adapters, billing, the usage rollup, jobs, client rules and mail, the MCP gateway, the status tab, ... |
| `app/models/schema.py` | Every table |
| `app/templates/`, `app/static/`, `frontend/` | The pages and what they load (built and committed) |
| `alembic/versions/` | Migrations (PostgreSQL only) |
| `docs/` | The reference (`architecture.md`), every route (`endpoints.md`), the repo map, designs, the MCP gateway, the ontology |
| `scripts/` | Search and the ontology, manual runs of the jobs, the preflights, release tagging |
| `deploy/` | systemd, nginx, compose, backups; `deploy/migration/` the container image and the move to a new server |
| `tests/` | pytest on SQLite; `conftest.py` sets it up (see *Testing*) |

## Request flow

```
Client (API key) → deps.py: auth, [IP allowlist], [X-On-Behalf-Of → the named user; one without an account is looked up at Keycloak where that is on], daily limit, [concurrency slot]
   /v1/* (the model API) → v1_api.py:
                             alias in AZURE_MODELS + can_use_azure     → azure_proxy   (→ Responses API)
                             alias in BEDROCK_MODELS + can_use_bedrock → bedrock_proxy (→ Converse API)
                             otherwise, account moved by peak overflow → azure_proxy / bedrock_proxy (the model's overflow_to)
                             otherwise                                 → [guardrail] → vllm_proxy
   /azure/v1/*  → azure_api.py  → azure_proxy   (require_azure_access)
   /aws/v1/*    → aws_api.py    → bedrock_proxy (require_bedrock_access)
   every chat / responses / messages forwarder above runs inside dlp.guard: [DLP judges the input for the backend it goes to] → the forwarder → [DLP judges the answer]
   → downstream → _log_usage() → usage_logs + Langfuse (no-op unless configured)

Client (API key) → deps.py get_account_user: auth without the daily-limit check, [IP allowlist]
Browser (SSO cookie → JWT, through the proxy's /dashboard/v1/ → /v1/) → deps.py get_account_user: the web UI's token check, no allowlist
   /v1/me, /v1/status, /v1/usage, ... (account endpoints) → account_api.py → account_view → the answer; no model, never billed

Client (Keycloak access token of the gateway's sign-in client; on the model API, only where API tokens are on) → the same deps.py auth: the key lookup misses, api_token.verify (auth._decode_jwt), the `read` role, [cross-site write refused], auth._sync_user → the person's account, then the flow above as by its key

Terminal tool (AuthCenter access token) → POST /auth/api-key → its account's API key, then the flow above
Browser (SSO cookie → JWT) → /dashboard (the page → dashboard_view), its actions and downloads, /dashboard/api/* (a key in full)
Any client, before it signs in → GET /v1/version → the API versions served, each stable / deprecated / nightly
MCP client (Keycloak access token for the gateway's own client: the sign-in's token) → POST /mcp → mcp_api.get_mcp_caller: keycloak.decode_for, the gateway's `read` role, auth._sync_user → mcp_gateway.handle   (beta; a 404 unless switched on)
```

Every route also exists without the `/v1` prefix, except the account endpoints other than `/me` (`/v1/status`, `/v1/usage`, `/v1/service-accounts`, `/v1/notices`, `/v1/notices/resolved`, `/v1/settings`, `/v1/events`: no SDK calls them) and `/v1/version`. Naming split: the URL prefix is **`/aws`**, but config, flags and the backend tag all say **`bedrock`** (`[bedrock_models.*]`, `can_use_bedrock`, `backend="bedrock"`).

## Rules by area

| File | Its rule sections | Written for (Claude Code loads it with these; the full list is its `paths`) |
|---|---|---|
| [`usage-reports.md`](.claude/rules/usage-reports.md) | *Usage reports* | `app/services/usage_rollup.py`, `app/services/stats.py`, `app/services/analytics.py`, `app/services/usage_export.py` |
| [`periodic-jobs.md`](.claude/rules/periodic-jobs.md) | *Periodic jobs* | `app/services/scheduler.py`, `app/services/anomaly_scan.py`, `app/services/usage_retention.py`, `app/main.py` |
| [`routing-and-config.md`](.claude/rules/routing-and-config.md) | *Routing and config* | `app/routers/v1_api.py`, `app/routers/azure_api.py`, `app/routers/aws_api.py`, `app/core/config.py` |
| [`acting-for-a-user.md`](.claude/rules/acting-for-a-user.md) | *Acting for a user (`X-On-Behalf-Of`)* | `app/core/deps.py`, `app/services/on_behalf_lookup.py`, `app/services/stats.py`, `app/models/schema.py` |
| [`dashboard.md`](.claude/rules/dashboard.md) | *Dashboard and its API* | `app/routers/dashboard/**`, `app/routers/account_api.py`, `app/routers/web_ui.py`, `app/services/dashboard_view.py` |
| [`api-versions.md`](.claude/rules/api-versions.md) | *API versions (`GET /v1/version`)* | `app/core/api_versions.py`, `app/routers/health_api.py`, `app/main.py`, `pyproject.toml` |
| [`sign-in.md`](.claude/rules/sign-in.md) | *API tokens* | `app/core/auth.py`, `app/core/keycloak.py`, `app/core/api_token.py`, `app/core/deps.py` |
| [`mcp-gateway.md`](.claude/rules/mcp-gateway.md) | *MCP gateway (beta)* | `app/services/mcp_*.py`, `app/routers/mcp_api.py`, `app/routers/admin/mcp_panel.py`, `app/templates/admin_mcp.html` |
| [`ip-allowlist.md`](.claude/rules/ip-allowlist.md) | *IP allowlist* | `app/services/ip_allowlist.py`, `app/core/deps.py`, `app/routers/admin/security.py` |
| [`offboarding.md`](.claude/rules/offboarding.md) | *People who left or moved (offboarding)* | `app/services/offboarding.py`, `scripts/offboarding_check.py` |
| [`unused-keys.md`](.claude/rules/unused-keys.md) | *Unused API keys* | `app/services/unused_keys.py` |
| [`keycloak-preflight.md`](.claude/rules/keycloak-preflight.md) | *Keycloak preflight* | `app/services/sso_preflight.py`, `scripts/keycloak_preflight.py`, `docs/keycloak-setup.md` |
| [`status-tab.md`](.claude/rules/status-tab.md) | *Admin Status tab and the MCP panel's status* | `app/services/system_status.py`, `app/services/status_probe.py`, `app/routers/admin/overview.py`, `app/routers/admin/mcp_panel.py` |
| [`guardrail.md`](.claude/rules/guardrail.md) | *Guardrail* | `app/services/guardrail.py` |
| [`dlp.md`](.claude/rules/dlp.md) | *DLP* | `app/services/dlp.py` |
| [`peak-overflow.md`](.claude/rules/peak-overflow.md) | *Peak overflow* | `app/services/overflow.py` |
| [`client-rules.md`](.claude/rules/client-rules.md) | *Client rules and mail* | `app/services/client_*.py`, `app/services/mailer.py`, `app/routers/admin/clients.py`, `app/templates/_client_notices.html` |
| [`model-changes.md`](.claude/rules/model-changes.md) | *Model changes* | `app/services/model_changes.py`, `app/services/client_patch.py`, `app/services/client_mail.py`, `app/templates/_model_changes.html` |
| [`client-events.md`](.claude/rules/client-events.md) | *Client events* | `app/services/client_events.py` |
| [`weekly-reports.md`](.claude/rules/weekly-reports.md) | *Weekly reports* | `app/services/weekly_reports.py`, `app/services/report_*.py`, `app/services/langfuse_reader.py`, `scripts/weekly_report.py` |
| [`audit-log.md`](.claude/rules/audit-log.md) | *Audit log* | `app/services/audit.py` |
| [`admin-ui.md`](.claude/rules/admin-ui.md) | *Admin UI* | `app/routers/admin/**`, `app/templates/**`, `app/static/**`, `frontend/**` |
| [`deploy.md`](.claude/rules/deploy.md) | *Containers*, *Migration drill*, *Backups* | `deploy/**`, `alembic/**` |
| [`observability.md`](.claude/rules/observability.md) | (none: the overview of Observability, Prometheus metrics, Logging) | `app/services/observability.py`, `app/services/metrics.py`, `app/services/billing.py`, `app/services/redact.py` |

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**DB connections and request lifetime**
- API-path auth dependencies open their **own short-lived session** (`with Session(engine)`), never `Depends(get_session)`. A `yield` dependency's exit runs after the response is sent, streams included, so a request-scoped session pinned one pool connection per open stream and exhausted the QueuePool (`test_auth_session_scope.py`). The web/admin routers may keep `Depends(get_session)`.
- That same exit timing is what keeps a concurrency lease held for a whole stream. If a FastAPI upgrade ever changes it, the limit silently stops limiting (`TestLeaseSpansTheResponse`).
- Teardown that runs on client disconnect must survive anyio's repeated cancellation: detach it (`_release_stream`) or shield it (`anyio.CancelScope(shield=True)`). Otherwise connections and leases leak (`test_stream_disconnect_cleanup.py`, `TestClientDisconnect`).
- Never hold a DB connection across a stream: no advisory locks, no long transactions.
- A web/admin handler that queries the DB and never `await`s is a plain `def` (FastAPI's threadpool). An `async def` running a `usage_logs` aggregate blocks the event loop and stalls every stream on the worker (`TestReportPagesRunOffTheEventLoop`).
- Every timestamp field in `schema.py` is typed `NaiveDatetime` (columns are `timestamp without time zone` holding UTC). sqlmodel ≥ 0.0.48 maps a plain `datetime` to a timezone-aware type that rejects naive values and changes the DDL, so a plain `datetime` field breaks every insert and makes `alembic check` report drift.
- A service account (formerly "app account") is one by `users.is_service_account`, never by its name: read `user.is_service_account`, `schema.service_account_clause()` in SQL, or `schema.service_account_names(session)` where only usernames are at hand. The `app_` prefix decides nothing any more, in the admin API either: `POST /admin/users` makes a service account only when `is_service_account` says so (`schema.has_legacy_service_name` is for the dashboard's initials, never a test) (`TestServiceAccountClause`, `tests/test_service_accounts.py`).
- `delete_user` clears every row referencing `users.id` before deleting the user: `app_owners`, the legacy `users.owner_id`, `anomaly_events`, leases. It **keeps** `usage_logs` and `usage_daily` (billing / audit record; deleting one but not the other makes reports disagree) and logs the id → account mapping. Code reading usage must tolerate user ids with no account (`TestDeleteUser`, the deleted account in `test_usage_rollup.py::history`). Add any new FK there too; PostgreSQL turns a missed one into a 500 that SQLite tests miss unless `PRAGMA foreign_keys` is on (`TestDeleteUser`).

**Streams**
- Every streaming pre-flight uses `_STREAM_TIMEOUT` (time-to-headers is bounded) and checks `status_code` **before** handing the response to the pump. A cloud 4xx is a JSON body that the pump would silently drop (`test_stream_preflight_timeout.py`).
- Ping heartbeats are injected only at SSE event boundaries. OpenAI-shape streams consume the idle ticks silently.
- An Anthropic stream that ends without `finish_reason` emits `overloaded_error` (Claude Code retries it), never `message_stop`.
- Failover or rate-limit fallback may switch servers only before the client has received a byte.

**Side effects never break a request**
- Billing (`_log_usage`), Langfuse, Prometheus metrics, slow-request logging and the concurrency store are wrapped so their failure can't fail the request. The concurrency store fails **open**. The blind `except Exception` around them is intentional.
- Code two backends need goes in `billing.py` or `downstream.py`, never in one backend's proxy: `azure_proxy` and `bedrock_proxy` import nothing from `vllm_proxy`, and the two shared modules import no proxy (`tests/test_service_layering.py`).
- Every user-traffic httpx client is built with `event_hooks=UPSTREAM_EVENT_HOOKS` (phase timing); the health client is not. A new client without them silently drops `gateway_overhead_ms` / `upstream_ttfb_ms` for its backend (`test_request_timing.py`).
- `_log_usage` (`billing.py`) is the single billing and observability seam. Debug and metadata calls (`render`, `tokenize`, `count_tokens`) must never reach it.
- Prometheus labels never carry a user identity or a client-sent string: `model` goes through `metrics._model_label` (unknown → `other`). Per-user numbers belong in `usage_logs`, not in a label (`test_unknown_model_is_reported_as_other`).
- A failed request's Langfuse generation (`_log_error`) is passed the exception itself, never `str(exc)`: its type goes in the status message (`502: ReadTimeout`), and an httpx timeout stringifies to nothing, so the text alone said `502: `. With I/O capture on it carries the request's input like a successful one, and it is handed to `_submit_background`, never recorded on the event loop (`TestLogError`, `TestATimedOutRequestEndToEnd`).
- A Langfuse generation is named after the path the client called, as it arrived (`RequestMetaMiddleware` → `GenerationRecord.request_path`): never rewrite it to the route (`/chat/completions` must not become `/v1/chat/completions`, nor a `/v1/messages` request served by Azure `/azure/v1/messages`), or Langfuse can no longer show which endpoints are really used. The route that served it is `metadata.endpoint`. The path goes to Langfuse only: `usage_logs.endpoint`, `usage_daily` and the Prometheus `endpoint` label keep the route, which reports are keyed by (`TestTheEndpointThatWasCalled`).
- The agent or application a request came from is one label, `observability.classify_client` (the client's `X-Title`, a known tool, else the User-Agent's own product), sent to Langfuse as the generation's top-level `version` (the only one of the three a Metrics API query can group tokens, cost and latency by: never move it to metadata, which cannot be grouped, and never put anything else in `version`), the `client` score and the `client:` tag. It is text the client sent: it leaves only as the bounded slug that function returns, never as a Prometheus label, and nothing may route, limit or refuse by it. Don't fold unknown clients back into a bucket: one that is on no list must still show up under its own name (`TestClassifyClient`, `TestClientNameEndToEnd`).
- With I/O capture on, the captured input / output is stored once, on the generation. The trace gets a short text of each (`observability.trace_input_preview` / `trace_output_preview`: the newest user turn and the answer, cut at `TRACE_IO_PREVIEW_CHARS`), which is what the Tracing list shows. Never write the payload itself on the trace again: it was, and every prompt was in Langfuse twice (the owner's decision, 2026-12). The preview names an image or a file by its type and never copies it, and never raises (`TestTheTraceKeepsAPreview`, `test_the_content_is_stored_once`).
- The Langfuse `usage_details` always carries an explicit `total` = input + output. `input` already includes the cached tokens, so without it Langfuse sums every key and counts cache reads twice (`TestSystemOneObservability`).

**Security and logs**
- Never log raw request bodies. Use `redact.summarize_body()` (shape only); `LOG_REQUEST_BODIES=true` is a debugging escape hatch.
- CORS never sets `allow_credentials=True`: Starlette echoes any `Origin` on cookie-carrying requests, and with that header it would hand admin responses (full API keys included) to other sites. SSO-authenticated writes live under `/admin` or `/dashboard`, where `CrossSiteRequestGuard` refuses cross-site requests; a new prefix goes in `COOKIE_AUTH_PREFIXES`. The account endpoints are the one exception (they also take a key, so no prefix can say which it was) and run the same check in their sign-in; so does the model API for a request by API token, where those are on (`tests/test_browser_security.py`, `TestCrossSite`).
- API keys are issued only by `schema._generate_api_key` (256 random bits). Never reject an older-format key by its shape: auth is an exact lookup and existing keys must keep working; `is_legacy_api_key` only drives the dashboard nudge and the admin filter (`tests/test_api_key_hardening.py`).
- (Re)issue a key only through `schema.issue_api_key` (it resets `api_key_created_at` / `api_key_last_used_at`). Last use is stamped from `deps._authenticate` at most hourly per user per worker, after the auth session closed, never per request (`tests/test_key_last_use.py`).
- The failed-auth throttle counts **distinct** invalid keys per address and, once locked, refuses before the key lookup. Counting attempts instead would let one stale client lock out a whole office NAT; looking the key up while locked would let a guesser keep testing (`TestThrottle`).
- `users.is_admin` is retired as a stored permission: AuthCenter's `admin` scope is the only admin right, and it exists on the web UI only. Never read the column to grant anything. `deps._authenticate` clears the attribute on every API-key request (shared code such as `model_catalog.hidden_cloud_backends` and `client_rules.audience_of` reads `user.is_admin`, which `get_web_user` sets from the token for one request); a database-loaded account with nobody signed in goes through `client_rules.stored_audience`; the admin API 400s the field. What it used to grant has its own switches: `can_use_azure` / `can_use_bedrock`, `concurrency_waived` (`tests/test_admin_flag_retired.py`).
- Admin listings show `mask_api_key(...)`. Full keys come one at a time from `GET /admin/users/{id}/api-key`, which is logged.
- Only a service account has owners, and an owner is an existing person: an owner sees the account's API key on their dashboard, so assigning a person's account would hand that person's key to someone else, and a service account has no dashboard to see anything on. Every path that writes `app_owners` (the create form, the table's owner picker, `POST` / `PATCH /admin/users`) goes through `admin.users._owners` / `_owners_by_id` and `_service_account_or_400`, validates before it creates or deletes anything, and changes nothing when a name is refused. The checks are for owners being added: a current owner is never refused (`_current_owner_ids`), so an edit cannot drop an older assignment. An assignment ends only when an admin removes it or `delete_user` deletes either account (`TestAssignmentsLast`). The picker offers people only (`GET /admin/api/owner-search`), but the server is the guard (`TestOwners`).
- A service account's `users.org_code` is the department it is for, set by an admin (`admin.users._department`: a code at least one person has; a person's own comes from their sign-in and is refused here). An owner sees the account only while they are in it, and that is one test, `schema.in_department`: `stats.get_owned_apps_summary` (the dashboard card with the key, `/v1/service-accounts`, the owner's flow) and `POST /dashboard/app/{id}/refresh-key` all ask it, and a new path that shows or changes a service account for its owner must too. It never deletes an assignment (`app_owners` rows end only as above): the owner is told what is not shown (`stats.get_withheld_apps`, name and department only) and sees it again when their department matches. No department = no check, as before it existed. A new owner must be in the department; a current one is never refused (`TestInDepartment`, `TestAdminSetsIt`).
- The admin's warning about such owners is `stats.owners_to_review` (an owner outside the account's department, or disabled), read from `users` and `app_owners` as they are: don't store it, mail it or make a job of it, so it clears itself when the cause is gone. Its SQL twin for the table's `owner_review` filter is `admin.users._owner_review_clause`: change both together (`TestTheAdminIsTold`).
- Nobody signs in under a service account's name: `auth._sync_user` (the web UI and `POST /auth/api-key` both find accounts through it) answers 403 for one. Without the prefix a person's AuthCenter username can equal a service account's name, and a sign-in would make them that account and hand them its key. Keep the refusal where the account is found, not in one caller; a first sign-in never creates a service account (`TestNoSignIn`).
- `POST /auth/api-key` is the one route that gives a key for an SSO token the client sends itself. It validates with `auth._decode_jwt` and provisions with `auth._sync_user`, the web UI's own two functions: never give it a second validation. It returns the existing key and never issues one (that would log the user's other machines out). It lives under `/auth`, with its own nginx location and no oauth2-proxy in front, never under `/v1`. Besides it only the account endpoints accept that token (as a sign-in: what the dashboard shows, never a key); the model API does not, unless the site switched API tokens on, and gives no key either way (`test_the_token_opens_no_model_api`, `TestWiring`). The MCP gateway takes that same token, and no key (see *MCP gateway* in `.claude/rules/mcp-gateway.md`).
- That route hands out a credential to whoever holds a valid token, so it keeps all four: the failed-auth throttle (checked before the token is read, invalid tokens recorded), the disabled-account refusal (an admin is one by the token's `admin` scope, as in `get_web_user`: AuthCenter defines permissions, never the `is_admin` column here), `ip_allowlist.check`, and the audit row. It is audited through `audit._AUDITED_TOKEN_ROUTES`, only when the token named an account: it is reachable without a login, and garbage must not be able to fill the append-only `audit_log`. Don't `return` out of `AuditMiddleware`'s `finally` to skip a write: that swallows the handler's exception (`tests/test_auth_exchange.py`).
- The SSO provider is switched in one place: `auth._decode_jwt` picks AuthCenter's check or `keycloak.decode` by `SSO_PROVIDER` (`.env`, default `authcenter`), and both return the same payload (`sub`, `scopes`, `display_name`, `org_code`). Don't read a provider's own claims anywhere else, and don't give a provider a second entry point: everything after `_decode_jwt` (`get_web_user`, `_sync_user`, `POST /auth/api-key`, the audit actor) is one code path. A setting that names no known provider accepts no token; it never falls back to the other one (`TestTheSwitch`).
- With Keycloak the account is the **username** claim (`preferred_username`), never Keycloak's `sub` (a UUID): accounts, mail addresses, allowlist rules and the audit log are all usernames. Permissions are the **client's** roles (`resource_access.<client>.roles`), never realm roles or another client's: a realm-wide `admin` is another system's permission and must not open `/admin`. Which of those roles give what is the site's three lists (next rule). A token passes only as an access token (`typ: Bearer`) issued for this client (`aud` or `azp`); an ID token is signed with the same key and must stay refused (`TestToken`, `TestWhatIsRefused`).
- A Keycloak role's name is read in one place, `keycloak.access_of`, by the site's three lists in `.env` (`keycloak.role_settings`: `KEYCLOAK_ADMIN_ROLES`, default `admin`; `KEYCLOAK_USER_ROLES`, default `read`, the parent company's people; `KEYCLOAK_SUBSIDIARY_ROLES`, default none). It gives the gateway's own two scopes, `read` and `admin`, which is all anything after it knows: never compare a role's name anywhere else (the web UI, an API token, `/mcp`, the on-behalf lookup and both preflights all go through it), and never rename the scopes. Any role of a list counts, which is what makes a rename possible without locking anyone out (old and new name listed together), so keep the guards that make a mistake harmless: a list left empty is its default, never "nobody"; a role in the admin list and a list of users is **not** an admin's; one in both lists of users is a subsidiary's; names are matched as written; each such mistake is an error line at startup and a `FAIL` in the preflight, never a failed start (`TestRoleLists`).
- Parent company or subsidiary is `users.affiliation` (`parent` / `subsidiary` / empty), what `access_of` said of the person's roles, written by `auth._sync_user` at every sign-in and at an on-behalf lookup: a person with a role of each list of users is a subsidiary's, and an empty answer (an admin role only, AuthCenter) never overwrites what is known. It is a record, by the owner's decision: both are let in alike, so nothing on the request path reads it and nothing may route, limit, bill or refuse by it until the owner decides they differ; an admin reads it (the row's badge, the drawer, the `parent` / `subsidiary` / `no_affiliation` filters) and cannot set it; it is not a permission, so no *Special access* chip (`test_the_account_says_parent_company_or_subsidiary`, `test_parent_company_and_subsidiary_are_filters`).
- Keycloak's signing keys are read over HTTP (`keycloak._fetch_jwks`), so: never on the event loop (`AuditMiddleware` calls `_decode_jwt` there and must get its answer from the keys already known), at most every `_REFETCH_MIN_S` however many unknown key ids arrive (`POST /auth/api-key` needs no login), and a failed read keeps the keys already known. The token's algorithm is the one the realm publishes its key for, never one the token names (`TestSigningKeys`).
- Admin-editable site links accept only `http(s)://` or site-relative URLs.
- Downstream error lines include `user`, `model`, `endpoint` and the exception **type**. httpx timeouts stringify to an empty message.
- A client never sees a downstream exception's text (internal hosts and URLs): 502 details and mid-stream error events go through `redact.downstream_error_detail` (type only); the full text goes to the log (`TestClientSeesNoInternals`).
- Converse 400s a sampling field a model lacks instead of ignoring it, and which models do differs per family (OpenAI GPT, gpt-oss, Kimi, GLM). Don't add a per-family table: every Converse call goes through `bedrock_proxy._send_converse`, which drops the field Bedrock names (`temperature` / `topP` / `stopSequences` only), retries before the first byte and remembers it per `model_id`. The same call raises a `maxTokens` below the minimum Bedrock states (the GPT models refuse under 16, and Claude Code probes with `max_tokens: 1`) and remembers that per `model_id` too: never lower a limit, never invent one, and never hard-code a model's minimum. Reasoning effort is the one family-shaped field: flat `reasoning_effort` for gpt-oss, nested `reasoning.effort` for the GPT models (`tests/test_bedrock_unsupported_fields.py`).
- Bedrock bodies go out as `content=_encode_body(...)`, signed by `_build_headers` over those exact bytes. Passing `json=` re-serializes the body and breaks every SigV4 signature (`test_iam_credentials_sign_with_sigv4`).
- The Bedrock-native Messages path never forwards the client's `anthropic-beta` header, and drops the beta-only body fields with it (`_NATIVE_TOP_LEVEL_KEYS`): Bedrock 400s a beta it does not serve, which would fail every Claude Code request. Billed input there is `input_tokens` + cache reads + cache writes, because Anthropic's `input_tokens` excludes both (`test_bedrock_native_messages.py`).

**Lint and config**
- Ruff's rule set is deliberately narrow (`E4`, `E7`, `E9`, `F`). Don't widen it: the default set fights intentional patterns such as blind excepts and `Depends()` defaults.
- `config.toml` is gitignored. Reads fall back to `config.toml.example` (CI has no `config.toml`); `save_config` always writes `config.toml`. `client_settings.json` works the same way, with `client_settings.json.example` (which the image also carries); the conftest points `client_settings.SETTINGS_PATH` at a path that does not exist, so tests read the example and never a developer's own file. `mcp_servers.toml` (the MCP servers behind the MCP gateway) is gitignored too and has **no** fallback: its example is never read, and the conftest points `mcp_servers.SERVERS_PATH` at a path that does not exist, so a test has no server unless it registers one.
- The rules live in two places, and a rule is in one of them: `AGENTS.md` for what holds for every file (its *Rules* are the five sections above, nothing of one area), and `.claude/rules/<area>.md` for one area, whose front matter lists the `paths` Claude Code loads it for. `CLAUDE.md` imports `AGENTS.md` and adds only what is Claude Code's own: never copy a rule into it. A new area file goes in the index above (*Rules by area*) with its sections, and every glob of its `paths` must match a file; a file that moves keeps its area's `paths` matching it. `ontology.py about` and `search.py` read the rules from these files by their layout (`## Rules`, a bold line per section, a bullet per rule), so keep it (`tests/test_agent_rules.py`, `test_the_rules_that_name_it_are_found`). Claude Code's skills are `.claude/skills/<name>/SKILL.md`, shared like the area files; a skill pre-approves (`allowed-tools`) only read-only commands, one script's command each, because Claude Code applies a project skill's grant even in a folder nobody trusted (`test_a_skill_pre_approves_only_what_reads`).

## Testing

Tests use in-memory SQLite with `StaticPool` (all connections share one DB), set up in `tests/conftest.py`:

- `os.environ["DATABASE_URL"] = "sqlite://"` is set before any app import, and `OFFBOARDING_MODE`, `UNUSED_KEY_MODE`, `MCP_GATEWAY_ENABLED`, `API_KEYCLOAK_TOKEN_ENABLED`, `ON_BEHALF_LOOKUP_ENABLED` and the three `KEYCLOAK_*_ROLES` lists are emptied there too (a developer's `.env` must not turn the leaver check, the unused-key check, the MCP gateway, API tokens or the on-behalf lookup on in every test, nor rename the roles the tests' tokens carry); the lookup's tests put a fake realm behind `on_behalf_lookup._http` and call `on_behalf_lookup.reset()` around each test (it remembers per process); a test turns one on with `monkeypatch.setenv` and, for the leaver check, puts a fake realm behind `offboarding._http`. No MCP server is registered: the conftest points `mcp_servers.SERVERS_PATH` at a path that does not exist and resets `mcp_servers`' and `mcp_downstream`'s per-process memory before each test; a test that wants servers writes a registry file and puts fakes behind `mcp_downstream._http` (an `httpx.AsyncClient` on a `MockTransport`, so the gateway's own client code runs; the `behind` fixture of `tests/test_mcp_downstream.py`).
- The `_patch_all` autouse fixture patches the routing/pricing maps, every httpx client getter, every module-level `engine` (including `app.services.billing.engine`, `app.services.concurrency.engine`, `app.services.usage_rollup.engine`, `app.services.scheduler.engine`, `app.services.client_rules.engine`, `app.services.client_mail.engine` and `app.services.overflow.engine`), `is_alive`, the JWT decoder, and peak overflow's settings (off; a test turns it on by patching `app.services.overflow.get_overflow_settings`).
- The `client` fixture builds a test app with a no-op lifespan (no health loop, no lease heartbeat, no rollup or job loops) and mounts every router. Tests run the rollup and jobs explicitly (`usage_rollup.advance(db_session, now=...)`, `scheduler.run_if_due(job)`). Use it with `auth_header()` (API key) or `web_auth_header(sub=..., scopes=["admin"])` (JWT).
- Mock downstreams on `client.__httpx_mock__.post` (non-stream) or `.send` (stream; `FakeStreamResponse`, `FakeBedrockStreamResponse`).

Pitfalls:
- **Never let a test trigger a real `save_config()`.** It writes `config.toml` and `reload_config()` mutates the patched `TEST_*` dicts in place, emptying them for every later test. Wrap happy-path `PUT /admin/api/config` in `with patch("app.routers.admin.model_config.save_config"):` (pattern: `tests/test_models_endpoint.py::TestAdminConfigMetadataValidation`). `TestAzureFallback` in `test_azure_api.py` deliberately mutates `TEST_AZURE_MODELS`; keep the autouse patch pointing at the same dict.
- The shared httpx mock's `reset_mock()` does **not** clear `side_effect`, and some tests replace its methods. Use `patch.object(client.__httpx_mock__, "post", side_effect=...)` and assert on the mock you patched, never on the shared one.
- Patch a name in the module that looks it up. The billing seam's (`get_langfuse`, `record_generation`, `request_latency_ms`, `get_request_meta`, `engine`, `_submit_background`) are `app.services.billing.*`, whichever backend the request used. `capture_io_enabled` is asked by the proxy (to collect the output) and by the seam (to attach it): a test turning I/O capture on patches both.
- What `/v1/me` and the other account answers read is looked up in `app.services.account_view` (`get_concurrency_settings`, `get_concurrency_offpeak`, `get_today_usage`, ...): patch it there. The account endpoints' own names (`resolve_client_notices`, `record_client_event`) are in `app.routers.account_api`; `app.routers.v1_api` is the model API and has none of them.
- What the dashboard page shows is looked up in `app.services.dashboard_view` (`is_alive`, `get_metrics`, `get_model_routing_snapshot`, `get_display_order_snapshot`): patch it there, not in a router. A patch left on `app.routers.web_ui` would silently patch nothing.
- Import `app.routers.*` inside test functions, never at a test module's top level. `_build_test_app` imports the routers under its config patches; a collection-time import binds them to the real config and the page silently renders the wrong models.
- Walk routes with `fastapi.routing.iter_route_contexts(app.routes)` (full path, methods, dependant incl. router-level dependencies). FastAPI ≥ 0.16x keeps included routers nested, so a walk over `app.routes` finds no API routes and passes vacuously; give such a test a positive assertion (`test_every_cookie_authenticated_write_is_under_a_guarded_prefix`).
- The concurrency limit defaults to `off`. Tests that exercise it patch `app.core.deps.get_concurrency_settings`.
- SQLite ignores `FOR UPDATE`. `test_pg_concurrent_acquire_respects_limit` runs against PostgreSQL when `CONCURRENCY_TEST_PG_URL` is set; it is skipped in CI.

## Database and migrations

**[Database](docs/architecture.md#database)**: `users`, `usage_logs`, `usage_daily` + `usage_rollup_state`, `scheduled_jobs`, `app_owners`, `anomaly_events`, `concurrency_leases`, `overflow_servers` + `overflow_stays` + `overflow_budget`, `status_probes`, `ip_allow_rules`, `client_rule_settings` + `client_violations` + `client_versions` + `client_mail_log`, `model_changes` + `model_change_states`, `client_events`, `report_schedules`, `audit_log`. The hourly anomaly scan is detection only, never blocking. Usage-log retention ships off on purpose.

- Production is PostgreSQL. Migrations use PostgreSQL-only DDL, so verify them against a real PostgreSQL (a throwaway `initdb` cluster works; e.g. `/usr/lib/postgresql/16/bin` when installed), never SQLite. Check upgrade → downgrade → upgrade, then `alembic check` for model drift.
- Migrations that touch `users` start with `SET LOCAL lock_timeout = '5s'` and add columns with a constant `server_default` (metadata-only on PG ≥ 11), so they are safe under live traffic.
- Deploy order: `alembic upgrade head`, then restart.
- A migration that rewrites `usage_logs` (a column type change, anything that is not metadata-only) stalls the API for the whole rewrite: API-key auth reads the table on every request. It measures the table first and refuses above a small size unless the operator confirms (`f3a9c6d15e72`, `USAGE_LOGS_REWRITE_OK=1`), because `setup.sh` and the `migrate` container run `alembic upgrade head` on every deploy (`load-backup.sh` gives the confirmation itself: the gateway is stopped there). `usage_logs.id` is `BigInteger` with an `Integer` variant for SQLite: a plain `BigInteger` primary key is not auto-numbered there and every insert in the tests fails (`TestUsageLogId`).
- `usage_logs` is the billing and audit record. Retention cleanup is a deliberate governance decision, never an installer default.

## CI

`.github/workflows/ci.yml`: `uv sync --locked --dev` → `ruff check .` → `scripts/build_css.sh --check` (the committed stylesheet matches the templates) → `pytest tests/ -q` on Python 3.11 for pushes to `main` and every PR. On `main`, once those pass, a second job tags the commit `v<version>` from `pyproject.toml` (`scripts/tag_release.sh`). `--locked` fails a PR that edits `pyproject.toml` without re-running `uv lock`. `.github/workflows/security.yml` runs `pip-audit` on the locked runtime dependencies and gitleaks on new commits (whole history weekly). Every `--ignore-vuln` there carries its reason; add none without one, and drop it when the fix ships. Fake keys belong under `tests/` or in `*.example` files, which `.gitleaks.toml` allowlists; docs and scripts write a key as `sk-your-api-key` (its one stopword), never another made-up key: a literal after `Authorization: Bearer` in a shell script fails the scan (`curl-auth-header`). A false positive already in the history gets its fingerprint in `.gitleaksignore` with the reason.
