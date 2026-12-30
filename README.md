# LLM Gateway

[![CI](https://github.com/bwinken/llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/bwinken/llm-gateway/actions/workflows/ci.yml)

[中文版](README.zh-TW.md)

One OpenAI- and Anthropic-compatible endpoint in front of your on-prem [vLLM](https://github.com/vllm-project/vllm) servers, Azure OpenAI and AWS Bedrock. Every user gets their own API key, a daily budget and a usage dashboard.

```
                                  ┌──▶ vLLM servers   (LLM, VLM, embedding, reranker, System One)
Clients ──▶ LLM Gateway ──────────┼──▶ Azure OpenAI   (per-user access)
 (OpenAI SDK, Anthropic SDK,      └──▶ AWS Bedrock    (per-user access)
  Claude Code, Roo Code, …)
```

| Dashboard: budget, usage, live model status | Admin panel: spend, accounts, limits |
|---|---|
| ![Dashboard](docs/screenshots/dashboard.png) | ![Admin panel](docs/screenshots/admin.png) |

## What it does

- **One base URL for every backend.** Clients call `/v1/*`; the model name picks vLLM, Azure or Bedrock.
- **OpenAI and Anthropic APIs.** Chat completions, Responses, Messages (works with Claude Code), embeddings and rerank, with streaming.
- **Stays up.** Health checks, automatic failover to another server of the same type, and keepalive pings for long reasoning turns.
- **Cost control.** Daily budget per user, a separate cap on cloud spend, concurrency limits, per-model pricing.
- **Access and security.** Cloud access per user, an optional IP allowlist, Guardrails: a judge model on what goes to the cloud and on what a model answers, for data loss (DLP) and for user behaviour (Conduct), and an audit log of every admin action.
- **Weekly reports by mail.** Tokens, estimated cost, latency and error rate per backend; what Guardrails' judge found and the accounts worth a look. Each report has its own day, time and recipients.
- **Helps users fix their setup.** Detects misconfigured Claude Code clients and gives each user one script that fixes their settings, on the dashboard and by mail.
- **Web UI for everyone.** Users see their budget, usage and model status. Admins manage accounts, models and prices without editing files.

## Quick start

You need Python 3.11, [uv](https://docs.astral.sh/uv/) and Docker (for the dev database).

```bash
git clone https://github.com/bwinken/llm-gateway.git && cd llm-gateway
uv sync
cp config.toml.example config.toml    # your model servers
cp .env.example .env                  # DATABASE_URL and KEYCLOAK_ISSUER_URL
bash scripts/start-pg-dev.sh start    # dev PostgreSQL in Docker
uv run alembic upgrade head           # create the schema
uv run fastapi dev app/main.py
```

Web-UI login is a Keycloak realm's: `KEYCLOAK_ISSUER_URL` in `.env` names it, and the gateway does not start without it ([docs/keycloak-setup.md](docs/keycloak-setup.md)). On Windows, set `PYTHONUTF8=1` if you see `UnicodeEncodeError`.

## Use it

Each user's API key is on their dashboard.

```python
from openai import OpenAI

client = OpenAI(base_url="https://your-gateway/v1", api_key="sk-your-api-key")
client.chat.completions.create(model="my-model", messages=[{"role": "user", "content": "Hello!"}])
```

```bash
# Claude Code
ANTHROPIC_BASE_URL=https://your-gateway ANTHROPIC_AUTH_TOKEN=sk-your-api-key claude
```

The **[Client Guide](docs/client-guide.md)** has every endpoint, Azure and Bedrock access, setup for Roo Code, Cursor and others, and the errors a client should handle.

## Endpoints

Grouped as `/docs` on a running gateway groups them (its tags). The API groups take the user's API key (`Authorization: Bearer` or `x-api-key`); `web` and `admin` are behind SSO.

### `account`

What the dashboard shows an account, as JSON. Never billed, and they answer even when the budget is spent.

Two kinds of client call the same routes with `Authorization: Bearer`: a program that is not a browser (a status line, a terminal tool, a desktop app that sets clients up), with the account's API key or the SSO access token it signed in with; and a frontend in a browser, with the person's SSO sign-in (the proxy in front trades the session cookie for the token). The answer is always about the caller's own account, and the same either way, with two exceptions only a sign-in is told: `is_admin`, and who a service account sent requests for. Nobody is given a key in full here.

| Endpoint | What it is for |
|---|---|
| `GET /v1/me` | Access (on-prem / Azure / AWS) and today's budget: limit, spent, remaining; the department, the key masked, the site's title and links |
| `GET /v1/status` | The account's models: up or down, load, price (with the prompt cache's read / write prices where set), the reasoning-effort levels a model takes, what a down one falls back to |
| `GET /v1/usage` | Usage per day, and today and this month by model |
| `GET /v1/service-accounts` | The service accounts the user owns, with this month's usage and each key masked |
| `GET /v1/settings` | The recommended client settings for this account: per variable a default and the options to pick from |
| `GET /v1/notices` | What is wrong with the account's client setup, and the settings that fix it; beside them (`model_changes`) the models being replaced for the account's tier and the renames to apply |
| `POST /v1/notices/resolved` | "I've applied the fix": clears the notices, all or by id |
| `POST /v1/events` | A setup tool reports what it installed, updated or removed, in which version, on which OS and machine |

### `v1`

The models, through one base URL: the model name picks vLLM, Azure or Bedrock. Billed and counted against the budget unless noted. Every route here also answers without the `/v1` prefix, for clients whose base URL leaves it out.

| Endpoint | What it is for |
|---|---|
| `GET /v1/models` | The models the account can use (not billed) |
| `POST /v1/chat/completions` | OpenAI chat completions, with streaming |
| `POST /v1/responses` | OpenAI Responses API |
| `POST /v1/messages` | Anthropic Messages: what Claude Code and the Anthropic SDK call |
| `POST /v1/messages/count_tokens`, `/v1/tokenize` | Count tokens without generating (not billed) |
| `POST /v1/chat/completions/render` | The prompt a chat request becomes after the model's template, for debugging (not billed) |
| `POST /v1/embeddings` | Embeddings (on-prem models) |
| `POST /v1/rerank`, `/v1/score` | Reranking and relevance scores (on-prem models) |
| `POST /v1/systemone` | System One typed decisions (on-prem models) |

### `azure`

Azure OpenAI only, for accounts with Azure access. A model name that is not an Azure one falls back to an Azure model, never to on-prem.

| Endpoint | What it is for |
|---|---|
| `GET /azure/v1/models` | The Azure models |
| `POST /azure/v1/chat/completions`, `/azure/v1/responses`, `/azure/v1/messages` | The same three APIs as under `v1` |
| `POST /azure/v1/messages/count_tokens` | Count tokens (not billed) |

### `aws`

AWS Bedrock only, for accounts with AWS access.

| Endpoint | What it is for |
|---|---|
| `GET /aws/v1/models` | The Bedrock models |
| `POST /aws/v1/chat/completions`, `/aws/v1/messages` | Chat completions and Messages (no Responses API on Bedrock) |
| `POST /aws/v1/messages/count_tokens` | Count tokens (not billed) |

### `auth`

| Endpoint | What it is for |
|---|---|
| `POST /auth/api-key` | Trade an SSO access token for the account's API key: how a terminal tool signs in. Takes the token, not an API key |

### `mcp` (beta)

| Endpoint | What it is for |
|---|---|
| `POST /mcp` | One MCP endpoint (Streamable HTTP) for MCP clients such as Claude Code. Takes a Keycloak access token issued for the gateway's own client (the token the web sign-in takes; MCP has no client of its own), not an API key, of a person who holds the gateway's `read` role (as the dashboard asks). Off unless `MCP_GATEWAY_ENABLED=true`; a client is listed three tools (find a tool, list the data sources, call a tool that was found), and behind them are the gateway's own two diagnostic tools (for testing the Keycloak set-up) and the MCP servers of other applications that are registered in `mcp_servers.toml`, each called with a token Keycloak exchanged for that application and that person. How to connect Claude Code or a web backend of your own, with examples: [Client Guide](docs/client-guide.md#connecting-to-the-mcp-gateway-beta). Set-up step by step, the flows, and the design with its phases (zh-TW): [docs/mcp-gateway/](docs/mcp-gateway/README.md) |
| `GET /.well-known/oauth-protected-resource/mcp` | Where an MCP client signs in (the Keycloak realm). No credential |

### `health`

No key needed. Only `GET /v1/version` is listed in `/docs`.

| Endpoint | What it is for |
|---|---|
| `GET /v1/version` | The API versions this gateway serves, each `stable`, `deprecated` (with its last day) or `nightly`: what a frontend or a tool released apart from the gateway asks first |
| `GET /healthz` | Liveness: the process answers |
| `GET /readyz` | Readiness: the database is reachable (what a load balancer checks) |
| `GET /metrics` | Prometheus metrics, when `METRICS_ENABLED` is set |

### `web`

The pages a user sees after signing in through SSO, and what only a signed-in person may do. The dashboard's data as JSON is the `account` group above.

| Endpoint | What it is for |
|---|---|
| `/dashboard` | Budget, usage, model status, the API key, client notices and their patch download, owned service accounts |
| `GET /dashboard/api/api-key`, `/dashboard/api/service-accounts/{id}/api-key` | A key in full (the person's own, or an owned service account's): one per call, in the audit log |
| `/setup` | The Windows installer for Claude Code (can be turned off) |

### `admin`

For accounts with the `admin` scope.

| Endpoint | What it is for |
|---|---|
| `/admin` | Accounts, limits, client rules and setup, security, reports (see [Run it as an admin](#run-it-as-an-admin)) |
| `/admin/models` | Models, prices and fallbacks |
| `/admin/api/*` | The JSON behind those pages: model config, audit log, exports |

Request and response shapes are in the **[Client Guide](docs/client-guide.md)**.

## Configure it

There are two files. Most day-to-day settings can also be changed in the admin panel.

**`config.toml`: models and prices.** A minimal model:

```toml
[models.llm."my-model"]                # llm | vlm | embedding | reranker | ...
base_url   = "http://vllm-host:8000/v1"
real_model = "Qwen/Qwen3-32B"          # the name the vLLM server uses
```

Azure and Bedrock models go in `[azure_models.*]` and `[bedrock_models.*]`; prices in `[pricing]`; what to use when a model is unknown or down in `[fallback]`. Model names must be unique across all backends. [`config.toml.example`](config.toml.example) documents every key, and **Admin → Models** edits the file for you.

**`.env`: connections and secrets.** The ones you are most likely to set (every variable is listed under [Environment variables](#environment-variables)):

| Variable | What it is for |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `KEYCLOAK_ISSUER_URL`, `KEYCLOAK_CLIENT_ID` | Web-UI login: the Keycloak realm and the gateway's sign-in client in it. Step by step in [docs/keycloak-setup.md](docs/keycloak-setup.md), with a preflight (`scripts/keycloak_preflight.py`); short reference in [deploy/README.md](deploy/README.md#sign-in-at-keycloak) |
| `AZURE_HTTP_PROXY`, `BEDROCK_HTTP_PROXY` | HTTP proxy for cloud traffic (on-prem traffic is never proxied) |
| `BEDROCK_REGION`, `BEDROCK_AWS_ACCESS_KEY_ID`, `BEDROCK_AWS_SECRET_ACCESS_KEY` | AWS settings shared by every Bedrock model |
| `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Turn on [Langfuse](https://langfuse.com) tracing (the weekly reports need it) |
| `METRICS_ENABLED` | Serve Prometheus metrics at `/metrics` |
| `EXCHANGE_*`, `COMPANY_EMAIL_DOMAIN`, `PUBLIC_BASE_URL` | Mail: to users about their client setup, and the weekly reports |
| `USAGE_LOG_RETENTION_DAYS` | Delete raw usage rows older than this (off by default; reports keep their totals) |
| `OFFBOARDING_MODE`, `OFFBOARDING_KEYCLOAK_*` | Ask Keycloak who was disabled (people who left): list them for the admin, or disable their accounts; optionally keep people's departments current. See [deploy/README.md](deploy/README.md#accounts-of-people-who-left) |

[`.env.example`](.env.example) lists every variable with its default: logging, the failed-login lockout, connection pools, job intervals and mail pacing. SSO itself (OIDC issuer, client secret) is configured for oauth2-proxy in `deploy/.env`; see [deploy/README.md](deploy/README.md).

## Run it as an admin

Open `https://your-gateway` and sign in through SSO. Accounts with the `admin` role of the gateway's Keycloak client get the admin panel:

| Tab | What you do there |
|---|---|
| **Overview** | See spend per backend, requests and active users; review usage anomalies; export monthly cost reports |
| **Users** | Set budgets and cloud caps, grant Azure or AWS access, disable accounts, create service accounts, view or regenerate keys; click a name for that account's usage, notices, key and change history |
| **Clients** | Choose which client problems to detect, how users are told, and the settings patch they get; see who is affected and what mail went out; announce a model that is being replaced (old name, new name and tier per model; shown while you have it switched on, with a script that renames it in their Claude Code settings; preview the mail, send it to all or to named accounts); set what setup tools offer users; see what those tools installed, per account, machine and OS |
| **Security** | IP allowlist, Guardrails, audit log |
| **Settings** | Default budgets, concurrency limit, what happens when the cloud cap is spent, weekly report mails, site links |
| **Models** | Add and edit models, prices and fallbacks; test a connection |

## Features and what each needs

Everything the gateway does, where it is switched on, and what it needs in `.env`. "Always on" needs nothing beyond the required settings (`DATABASE_URL` and `AUTH_*`). In the last column, a variable is required for that feature unless it says *optional*; [Environment variables](#environment-variables) below marks each one as required or optional.

**API and routing**

| Feature | Switched on by | `.env` |
|---|---|---|
| One `/v1/*` endpoint for vLLM, Azure and Bedrock; the model name picks the backend | Always on; models in `config.toml` or **Admin → Models** | – |
| OpenAI and Anthropic APIs: chat completions, Responses, Messages, embeddings, rerank / score, tokenize / count_tokens, with streaming | Always on | – |
| Azure OpenAI models | `[azure_models.*]` + **Azure access** on the user | optional `AZURE_HTTP_PROXY`, `AZURE_INSECURE` |
| AWS Bedrock models (Converse, and native Messages for Claude) | `[bedrock_models.*]` + **AWS access** on the user | `BEDROCK_REGION`, `BEDROCK_AWS_ACCESS_KEY_ID`, `BEDROCK_AWS_SECRET_ACCESS_KEY` (or per model in `config.toml`); optional `BEDROCK_HTTP_PROXY`, `BEDROCK_INSECURE` |
| Health checks, failover to another server of the same type, keepalive pings on long turns | Always on | optional pool sizes (`DOWNSTREAM_*`, `CLOUD_*`) |
| Fallback for an unknown or down model, and for a rate-limited cloud model | `[fallback]`, per-model `rate_limit_fallback` | – |
| Reasoning-effort mapping per model | Per model in **Admin → Models** | – |

**Accounts and access**

| Feature | Switched on by | `.env` |
|---|---|---|
| An API key, a dashboard and usage figures per user; SSO sign-in to the web UI | Always on | `KEYCLOAK_ISSUER_URL`, `KEYCLOAK_CLIENT_ID` |
| Sign-in for terminal tools (`POST /auth/api-key`: a Keycloak access token for the account's key) | Always on (needs its nginx location) | the same `KEYCLOAK_*` |
| A short-lived Keycloak access token in place of the API key, on the model API (API tokens: the token of the gateway's own sign-in client, no extra client; keys keep working beside it; how a program gets one is [docs/keycloak-setup.md](docs/keycloak-setup.md#11-api-tokens-optional)) | `.env` | `API_KEYCLOAK_TOKEN_ENABLED` |
| MCP gateway, beta (`POST /mcp`: one MCP endpoint, by Keycloak token; [set-up and design](docs/mcp-gateway/README.md); check the set-up with `scripts/mcp_preflight.py`, which reads only) | `.env` (needs its nginx locations) | `MCP_GATEWAY_ENABLED`, `KEYCLOAK_CLIENT_SECRET` |
| Service accounts for programs, with owners who see them on their dashboard | **Admin → Users** | – |
| Account endpoints for tools: `/v1/me`, `/v1/status`, `/v1/usage`, `/v1/service-accounts`, `/v1/notices` (and `POST /v1/notices/resolved` to report a fix), `/v1/settings` | Always on | – |
| Client setup offered to tools (`/v1/settings`) | **Admin → Clients → Client setup** | – |
| Install reports from setup tools (`POST /v1/events`): who installed which tool, skill or MCP server, in which version, on which OS | Always on; read in **Admin → Clients → Client installs** | – |
| Setup page and Windows installer for Claude Code | On by default | `SETUP_PAGE_ENABLED=false` turns it off |

**Cost and limits**

| Feature | Switched on by | `.env` |
|---|---|---|
| Daily budget per user | Always on; amounts in **Admin → Users** / **Settings** | `ENFORCE_DAILY_LIMIT=false` logs instead of refusing |
| One daily cap on cloud spend (Azure + AWS), with optional fallback to local models when it is spent | **Admin → Settings** | – |
| Concurrency limit per account (local and cloud counted apart) | **Admin → Settings**; off by default | – |
| Per-model pricing, usage reports and the monthly export | Always on | optional `USAGE_ROLLUP_INTERVAL_S` |
| Hourly usage-anomaly scan (detection only) | On by default | optional `ANOMALY_SCAN_INTERVAL_S` |
| Deleting old raw usage rows | Off by default | `USAGE_LOG_RETENTION_DAYS` |

**Security**

| Feature | Switched on by | `.env` |
|---|---|---|
| API IP allowlist (monitor or enforce) | **Admin → Security**; off by default | – |
| Guardrails: a general LLM or VLM judges what a request sends (to the cloud, and on-prem by its own standard) and what the model answers (text and tool calls), by policies written in the admin panel. Two groups, set separately and judged in one call: **DLP** (the data) and **Conduct** (the behaviour); each is monitor or block, fail open or fail closed, per scope. Images are judged when the judge is a VLM; a streamed answer is judged as it comes and cut at the first violation | **Admin → Security → Guardrails**; off by default; needs a judge model **inside the company** (it reads what it judges) | optional `GUARDRAILS_MAX_CONNECTIONS` |
| Lockout after many different invalid API keys from one address | On by default | optional `AUTH_FAIL_DISTINCT_KEYS`, `AUTH_FAIL_WINDOW_S`, `AUTH_LOCKOUT_S` |
| Audit log of every admin and dashboard change | Always on | – |
| Accounts of people who left: listed for the admin (`monitor`) or disabled (`enforce`), from Keycloak's disabled users | Off by default; needs a read-only Keycloak client | `OFFBOARDING_MODE`, `OFFBOARDING_KEYCLOAK_*` |

**Clients and mail**

| Feature | Switched on by | `.env` |
|---|---|---|
| Client checks for Claude Code (auto mode, plain http, old version, unknown or unavailable model), with a dashboard notice and one fix script per user | **Admin → Clients**; the first check is on by default | – |
| Mail to users about their client setup, paced in batches | Per check in **Admin → Clients** | `EXCHANGE_SERVER`, `EXCHANGE_USER`, `EXCHANGE_PASSWORD`, `EXCHANGE_EMAIL`, `COMPANY_EMAIL_DOMAIN`; `PUBLIC_BASE_URL` for links; optional `CLIENT_RULE_MAIL_*` |

**Observability and reports**

| Feature | Switched on by | `.env` |
|---|---|---|
| Langfuse tracing: one generation per request with usage, cost, latency, client and Guardrails verdict | The three settings | `LANGFUSE_HOST`, `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`; optional `LANGFUSE_SAMPLE_RATE`, `LANGFUSE_CAPTURE_IO` |
| **Weekly usage report** by mail: tokens by backend, estimated cost per day and over 8 weeks (local, Azure, AWS, total), p50 / p95 latency per model, error rate | **Admin → Settings → Weekly reports**: day, time and recipients; off by default | needs Langfuse tracing **and** mail (both rows above); optional `WEEKLY_REPORT_TICK_S` |
| **Weekly Guardrails report** by mail: checks, violations and refusals per scope and per group (DLP, Conduct), categories, what stood out, accounts to look at | **Admin → Settings → Weekly reports**, its own day, time and recipients; off by default | the same |
| Prometheus metrics at `/metrics` | The setting | `METRICS_ENABLED=true`; optional `METRICS_DIR` |
| Log files per worker, slow-request warnings | Always on | optional `LOG_*`, `SLOW_REQUEST_WARN_S` |

A weekly report can only be turned on while Langfuse tracing is on (the three settings present and `LANGFUSE_SAMPLE_RATE` above 0): the switch is locked otherwise, and nothing is sent. Recipients must be mailboxes of `COMPANY_EMAIL_DOMAIN`. **Preview** on the card shows a report in the browser without sending it; `uv run python scripts/weekly_report.py usage` does the same from a shell.

**Operations**

| Feature | Switched on by | `.env` |
|---|---|---|
| Periodic jobs inside the gateway (usage rollup, anomaly scan, retention, mail, weekly reports): no cron or systemd timer | Always on | the interval variables above; `0` turns one off |
| Backup (database, settings files) and restore drill | Host cron: `deploy/backup-db.sh`, `deploy/restore-drill.sh` | see [deploy/README.md](deploy/README.md) |
| Host check (instances, containers, certificate, disks, backups) | Host cron: `deploy/host-check.sh` | see [deploy/README.md](deploy/README.md#host-check) |
| Running as a container, moving to a new server | `deploy/migration/` | see [its README](deploy/migration/README.md) |

## Environment variables

Every variable the gateway reads, in three groups: the ones you must set, the ones a feature needs (set them only if you use that feature), and the optional ones with a working default. Changes take effect on restart. [`.env.example`](.env.example) has the same variables with longer notes.

### Required

The gateway does not work without these. Their built-in values are placeholders.

| Variable | What it is for |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `KEYCLOAK_ISSUER_URL` | The Keycloak realm URL, exactly as the tokens carry it in `iss`. The gateway does not start without it |
| `KEYCLOAK_CLIENT_ID` | The gateway's sign-in client in that realm (default `llm_gateway`) |

Keycloak is the only SSO provider. `SSO_PROVIDER`, `AUTH_BASE_URL`, `AUTH_CENTER_APP_ID` and `AUTH_CENTER_PUBLIC_KEY_PATH` of an earlier version are no longer read: delete them from `.env` (a `SSO_PROVIDER` that names another provider stops the start; see [deploy/README.md](deploy/README.md#sign-in-at-keycloak)).

### Required by a feature

Leave a group unset and that feature is simply off. Within a group, every variable marked **required** must be set for the feature to work.

| Feature | Variable | Required? | What it is for |
|---|---|---|---|
| **Langfuse tracing** (and the weekly reports, which read from it) | `LANGFUSE_HOST` | **required** | The Langfuse server |
| | `LANGFUSE_PUBLIC_KEY` | **required** | Project public key |
| | `LANGFUSE_SECRET_KEY` | **required** | Project secret key |
| | `LANGFUSE_SAMPLE_RATE` | optional (`1.0`) | Share of requests recorded; `0` records nothing and locks the weekly reports |
| | `LANGFUSE_CAPTURE_IO` | optional (`false`) | Also record prompts and replies. Individual-level monitoring: decide this as policy |
| **Mail** (client-setup mail to users, and the weekly reports) | `EXCHANGE_SERVER` | **required** | Exchange (EWS) server |
| | `EXCHANGE_USER` | **required** | Service account that sends |
| | `EXCHANGE_PASSWORD` | **required** | Its password |
| | `EXCHANGE_EMAIL` | **required** | Sender address |
| | `COMPANY_EMAIL_DOMAIN` | **required** | A user's mailbox is `<username>@<domain>`; the only domain mail goes to |
| | `PUBLIC_BASE_URL` | optional | Where browsers reach the gateway, for links in mail (no links without it) |
| | `CLIENT_RULE_MAIL_BATCH`, `CLIENT_RULE_MAIL_PAUSE_S`, `CLIENT_RULE_MAIL_INTERVAL_S` | optional (`20`, `2`, `600`) | Pace of client-setup mail: mails per run, seconds between them, seconds between runs (`0` = off) |
| **Weekly reports** | Langfuse tracing and Mail, above | **required** (all eight) | A report cannot be turned on, or sent, without both |
| | `WEEKLY_REPORT_TICK_S` | optional (`300`) | How often the reports are looked at, so one goes out within this many seconds of its time (`0` = off) |
| **AWS Bedrock models** | `BEDROCK_REGION` | **required**, unless each model sets `region` in `config.toml` | AWS region shared by every Bedrock model |
| | `BEDROCK_AWS_ACCESS_KEY_ID`, `BEDROCK_AWS_SECRET_ACCESS_KEY` | **required**, unless each model has its own IAM pair or API key in `config.toml` | IAM pair shared by every Bedrock model (SigV4) |
| | `BEDROCK_HTTP_PROXY` | optional | HTTP proxy for Bedrock traffic only |
| | `BEDROCK_INSECURE` | optional (`false`) | Skip TLS verification to Bedrock |
| **Azure OpenAI models** | none: endpoint and key are per model in `config.toml` | – | – |
| | `AZURE_HTTP_PROXY` | optional | HTTP proxy for Azure traffic only |
| | `AZURE_INSECURE` | optional (`false`) | Skip TLS verification to Azure (TLS-inspecting proxy) |
| **Prometheus metrics** | `METRICS_ENABLED` | **required** (`true` turns it on) | Serve metrics at `/metrics` |
| | `METRICS_DIR` | optional (`<tmp>/llm-gateway-metrics`) | Where the workers share their metric values |
| **Deleting old usage rows** | `USAGE_LOG_RETENTION_DAYS` | **required** (a number of days turns it on) | Delete raw usage rows older than this; reports keep their totals |
| **Accounts of people who left** | `OFFBOARDING_MODE` | **required** (`monitor` or `enforce` turns it on) | `monitor` lists them on the admin page; `enforce` also disables the account |
| | `OFFBOARDING_KEYCLOAK_URL` | **required** (unless `KEYCLOAK_ISSUER_URL` is set) | The realm URL to ask |
| | `OFFBOARDING_KEYCLOAK_CLIENT_ID`, `OFFBOARDING_KEYCLOAK_CLIENT_SECRET` | **required** | A client of its own with `realm-management` → `view-users` |
| | `OFFBOARDING_KEYCLOAK_CA_FILE` | optional (`KEYCLOAK_CA_FILE`) | CA bundle for a Keycloak certificate from an internal CA |
| | `OFFBOARDING_KEYCLOAK_ORG_ATTR` | optional (not set) | The user attribute holding the org code: with it, a person who changed department is updated without waiting for their next sign-in |
| | `OFFBOARDING_INTERVAL_S`, `OFFBOARDING_MAX_PER_RUN` | optional (`3600`, `20`) | Seconds between checks; above this many accounts due at once, a check changes none |
| **API tokens** | `API_KEYCLOAK_TOKEN_ENABLED` | **required** (`true` turns it on) | On the model API, take a short-lived Keycloak access token where an API key is: the token of the gateway's own sign-in client (`KEYCLOAK_CLIENT_ID`). The only setting |
| **MCP gateway (beta)** | `MCP_GATEWAY_ENABLED` | **required** (`true` turns it on) | Serve `POST /mcp` and its sign-in metadata |
| | `KEYCLOAK_CLIENT_SECRET` | **required** for token exchange | The secret of the gateway's own client (`KEYCLOAK_CLIENT_ID`, the value oauth2-proxy has as `OAUTH2_CLIENT_SECRET`); without it people can connect but no token is exchanged. MCP has no client of its own: a caller's token is one issued for the gateway's client |
| | `MCP_ALLOWED_CLIENTS` | optional (any) | The sign-in clients (`azp`) accepted, comma-separated |
| | `MCP_CLIENT_NAME` | optional (`company`) | The name the dashboard's command gives the gateway in a person's MCP client |
| | `MCP_PUBLIC_URL`, `MCP_SCOPES` | optional (from the request; none) | The endpoint's public address and the scopes named in its sign-in metadata |
| | `MCP_KEYCLOAK_TOKEN_URL`, `MCP_DIAGNOSTIC_TOOLS` | optional (beside the signing keys; `true`) | Keycloak's token endpoint; `false` removes the two diagnostic tools (the gateway's own data source) |
| | `MCP_CA_FILE` | optional (`KEYCLOAK_CA_FILE`, else the system's CAs) | The CA file for the MCP servers behind the gateway, when their certificates are an internal CA's. The servers themselves are registered in `mcp_servers.toml` in `CONFIG_DIR` (from `mcp_servers.toml.example`), not in `.env` |

### Optional

All have a working default; set one only to change the behaviour.

| Variable | Default | What it is for |
|---|---|---|
| `APP_TITLE` | `LLM Gateway` | Name shown in the web UI and in mail |
| `SETUP_PAGE_ENABLED` | `true` | `false` removes the Windows Setup page and installer |
| `ENFORCE_DAILY_LIMIT` | `true` | `false` logs over-budget requests instead of answering 429 |
| `AUTH_FAIL_DISTINCT_KEYS` | `10` | Different invalid keys from one address before it is locked out (`0` = off) |
| `AUTH_FAIL_WINDOW_S` | `600` | Window those keys are counted in |
| `AUTH_LOCKOUT_S` | `900` | How long the address is refused |
| `DOWNSTREAM_MAX_CONNECTIONS`, `DOWNSTREAM_MAX_KEEPALIVE_CONNECTIONS` | `1000`, `100` | Connection pool to the vLLM servers |
| `CLOUD_MAX_CONNECTIONS`, `CLOUD_MAX_KEEPALIVE_CONNECTIONS`, `CLOUD_KEEPALIVE_EXPIRY_S` | `200`, `100`, `30` | Connection pools to Azure and Bedrock |
| `GUARDRAILS_MAX_CONNECTIONS` | `200` | Connection pool to the server of Guardrails' judge model |
| `USAGE_ROLLUP_INTERVAL_S` | `600` | Seconds between runs of the daily usage rollup (`0` = off; reports stay correct, slower) |
| `ANOMALY_SCAN_INTERVAL_S` | `3600` | Seconds between usage-anomaly scans (`0` = off) |
| `STATUS_PROBE_INTERVAL_S` | `300` | Seconds between status checks of the outside services (Keycloak's public keys, Langfuse, the guard server, each Azure endpoint; reads only) for the lights on **Admin → Status** (`0` = off) |
| `LOG_DIR`, `LOG_LEVEL`, `LOG_ROTATION`, `LOG_RETENTION` | `./logs`, `WARNING`, `100 MB`, `14 days` | Log files (one per worker) |
| `LOG_REQUEST_BODIES` | `false` | Log raw request bodies on a downstream error. Debugging only: it writes prompts to disk |
| `SLOW_REQUEST_WARN_S` | `120` | Warn in the log about requests slower than this (`0` = off) |
| `CONFIG_DIR` | project root | Directory holding `config.toml`, `guardrails.toml` (Guardrails' settings, once an admin has saved the card), `client_settings.json` and, where MCP servers are registered behind the MCP gateway, `mcp_servers.toml`; set by the container deployment |

Not in this file: SSO itself (OIDC issuer, client secret) and the PostgreSQL container are configured in `deploy/.env` (see [deploy/README.md](deploy/README.md)); the container deployment has its own `gateway.env` (see [deploy/migration/README.md](deploy/migration/README.md)). Model servers, prices and limits live in `config.toml` or the admin panel, and Guardrails in `guardrails.toml` beside it (written by the admin panel's *Guardrails* card; [`guardrails.toml.example`](guardrails.toml.example) explains every key), not in `.env`.

## Deploy it

Production runs as a user-level systemd service behind nginx and oauth2-proxy, with PostgreSQL in Docker: see [deploy/README.md](deploy/README.md). On every upgrade, apply schema changes before restarting:

```bash
uv run alembic upgrade head
```

## Develop

```bash
uv run pytest tests/ -q     # in-memory SQLite, mocked downstreams, no config.toml needed
uv run ruff check .
```

CI runs both on every pull request, plus a dependency audit and a secret scan. [AGENTS.md](AGENTS.md) is the contributor map for people and coding agents: how to find things and the rules that hold for every file; the rules of one area are in [`.claude/rules/`](.claude/rules/), and [docs/repo-map.md](docs/repo-map.md) says where everything lives. [CLAUDE.md](CLAUDE.md) imports it for Claude Code.

## More documentation

| | |
|---|---|
| [Client Guide](docs/client-guide.md) | Connecting clients, endpoints, error handling |
| [Architecture](docs/architecture.md) | How every subsystem behaves, in detail |
| [Endpoint inventory](docs/endpoints.md) | Every route: who calls it, whether it stays (zh-TW) |
| [Deployment](deploy/README.md) | Production setup, backups, upgrades |
| [Langfuse](docs/langfuse-observability.md) | Observability design |
| [Web page assets](docs/frontend-build.md) | Rebuilding the stylesheet after a template change (zh-TW, step by step) |
| [Migrations](alembic/README.md) | Database schema changes |
| Package notes | [core](app/core/README.md) · [routers](app/routers/README.md) · [models](app/models/README.md) · [templates](app/templates/README.md) · [tests](tests/README.md) |
