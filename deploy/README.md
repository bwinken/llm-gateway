# LLM Gateway Deployment Guide

[中文版](README.zh-TW.md)

## Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) package manager
- Docker (PostgreSQL + oauth2-proxy)
- rsync, openssl (checked by `setup.sh`)
- Nginx (the example writes HTTP/2 as `listen 443 ssl http2;`, which every version takes; nginx ≥ 1.25.1 warns that it is deprecated and serves all the same. `http2 on;` is that version's own directive: an older nginx, Ubuntu 24.04's 1.24 for one, fails `nginx -t` on it with `unknown directive "http2"`)
- sudo, for lingering and the nginx install
- A Keycloak realm with the gateway's sign-in client ([docs/keycloak-setup.md](../docs/keycloak-setup.md))

## Architecture

```
API client           → Nginx (:80)   → Gateway (the model API as on :443, for a base URL that is still http://; in the clear)
Browser              → Nginx (:80)   → 308 to https:// (method and body kept); /healthz, /readyz served on HTTP
Browser / API client → Nginx (:443, TLS)
               ├─ /oauth2/*            → oauth2-proxy (:4180)  ← handles login/logout
               ├─ /v1/*, = /me         → Gateway               ← API key auth (unified dispatch: vLLM / Azure / Bedrock)
               ├─ /azure/*             → Gateway               ← API key auth (Azure OpenAI backend)
               ├─ /aws/*               → Gateway               ← API key auth (AWS Bedrock backend)
               ├─ /auth/*              → Gateway               ← Keycloak token in, API key out (terminal tools)
               ├─ = /mcp, /.well-known/oauth-protected-resource → Gateway ← MCP gateway (beta, off by default): Keycloak token; a 401, never a redirect
               ├─ /healthz, /readyz    → Gateway               ← no auth (probes)
               ├─ /static/             → files on disk
               └─ /*                   → auth_request → oauth2-proxy validation
                                       → Gateway               ← JWT header auth
```

The Web UI is served over HTTPS only; the model API over both. The example nginx config (`deploy/llm-gateway-example.nginx.conf`) puts every location in the `:443` server. The `:80` server passes the model API to the gateway as well (`/v1/`, `/azure/`, `/aws/`, the routes without the `/v1` prefix, `/me`: chat, messages, responses, embeddings, rerank, score, tokenize alike), for the clients whose base URL is still `http://`, and redirects everything else with **308**, which keeps the method and body (a 301 makes many clients turn a POST into a GET). The API is not redirected because some clients drop the `Authorization` header, or do not follow a redirect of a POST. What it costs: over `http://` the API key and the content cross the network in the clear, so those requests have an access log of their own (`/var/log/nginx/llm-gateway-http-api.log`) and the admin's *Clients* tab lists the accounts (`CC002`); when that log stays empty, delete the block and the API is redirected like the rest. What carries a sign-in's token is never on `:80`: the pages, `/oauth2/`, `/auth/`, `/mcp`. The API locations (`/v1/`, `/azure/`, `/aws/`, `= /me`, and the model API's routes without the `/v1` prefix: `/models`, `/chat/completions`, `/messages`, ...) bypass oauth2-proxy and forward the client's `Authorization: Bearer <api_key>` header as is. `/docs` and its `/openapi.json` bypass it too, so the API reference opens without a sign-in. So does `/auth/`, where a terminal tool posts its Keycloak access token to get the account's API key (`POST /auth/api-key`); an nginx config from before this location existed needs the `location /auth/` block added from the example, or those requests land on the browser sign-in. The login cookie is `Secure` (`OAUTH2_PROXY_COOKIE_SECURE`, default `true` in `docker-compose.yml`), so it is never sent over plain HTTP. It lasts 168 hours (7 days, oauth2-proxy's own default), after which the browser signs in again; `OAUTH2_COOKIE_EXPIRE` in `deploy/.env` changes that (e.g. `24h`) and must stay longer than `OAUTH2_COOKIE_REFRESH`, or oauth2-proxy does not start. A session the SSO ends sooner still ends then.

A frontend of its own for the dashboard (not the page the gateway renders, which needs nothing more) reads the account endpoints (`/v1/me`, `/v1/usage`, ...) from the browser. A browser has the session cookie and no token, so that takes one more location, `location /dashboard/v1/`: it checks the session with oauth2-proxy, puts the access token in `Authorization` and forwards to the gateway's `/v1/` (`/dashboard/v1/me` arrives as `/v1/me`). It is in the example config, commented out; leave `location /v1/` as it is, since that is where API keys come in and their `Authorization` header must arrive untouched.

- **Gateway**: four instances of one user-level systemd unit (Python/FastAPI, `127.0.0.1:8050` to `:8053`, one process each; nginx distributes between them and a deployment restarts one at a time, see *Restarting without an interruption*). Its periodic jobs (usage rollup, anomaly scan, optional usage-log retention) run inside it: no timers
- **PostgreSQL + oauth2-proxy**: Docker Compose (`deploy/docker-compose.yml`, both bound to `127.0.0.1`)
- **Nginx**: system service, reverse proxy + auth_request

---

## First Deployment

```bash
git clone https://github.com/bwinken/llm-gateway.git
cd llm-gateway
cp deploy/llm-gateway-example.nginx.conf deploy/llm-gateway.nginx.conf   # your site copy (gitignored); see Nginx Configuration
bash deploy/setup.sh
```

The script interactively guides you through all setup steps. It starts with **pre-flight checks** (uv, docker, rsync, openssl, a running Docker daemon; `http_proxy` is picked up if set), then:

1. **rsync code** to `~/opt/llm-gateway` (config, keys, `.env` files and pgdata are excluded)
2. **`deploy/.env`**: prompts for the PostgreSQL user/password/DB/port, the OIDC issuer URL (the Keycloak realm URL), OAuth2 client ID/secret and domain (the callback becomes `https://<domain>/oauth2/callback`; allow it on the Keycloak client); generates the cookie secret
3. **docker compose up**: starts PostgreSQL + oauth2-proxy and waits for PostgreSQL (checkpoint: you may stop here)
4. **uv sync** `--frozen --no-dev`: installs Python dependencies
5. **App config**: copies `config.toml.example` → `config.toml` and `.env.example` → `.env`, filling in `DATABASE_URL`, `KEYCLOAK_ISSUER_URL` (from `OIDC_ISSUER_URL`) and `KEYCLOAK_CLIENT_ID` (from `OAUTH2_CLIENT_ID`) from `deploy/.env`
6. **alembic upgrade head**: if the migration fails, the script stops **without** restarting the gateway, so the old version keeps serving (checkpoint)
7. **systemd**: installs `llm-gateway@.service` and (re)starts its four instances one at a time (`rolling-restart.sh`; a single `llm-gateway.service` of an older install is replaced), disables and removes the scan / cleanup timers an older install left behind (the gateway runs those jobs now), enables lingering (checkpoint)
8. **Nginx**: renders `deploy/llm-gateway.nginx.conf` into `/etc/nginx/sites-available/llm-gateway`, then `nginx -t` and reload (skipped if nginx is not installed, or if that site copy is missing or empty)

It ends with a **deployment summary**: service status and remaining tasks.

> Existing `deploy/.env`, `config.toml`, `guardrails.toml` and `.env` are kept as they are, never overwritten, so re-running the script after stopping at a checkpoint is safe.

If you need a proxy:

```bash
export http_proxy=http://proxy.example.com:8080
bash deploy/setup.sh
```

## Updating Code

```bash
cd /path/to/llm-gateway   # original clone directory
git pull
bash deploy/backup-db.sh  # back up the database first (online, see Database Backup)
bash deploy/setup.sh      # keeps existing config; updates code + deps, migrates, restarts
```

Quick update (when no new dependencies):

```bash
git pull
rsync -a --exclude='.git' --exclude='.venv' --exclude='__pycache__' \
    --exclude='config.toml' --exclude='guardrails.toml' --exclude='.env' --exclude='keys/' --exclude='.cache/' \
    ./ ~/opt/llm-gateway/
(cd ~/opt/llm-gateway && uv run alembic upgrade head)   # always migrate before restarting
bash deploy/rolling-restart.sh                          # one instance at a time
```

> Nothing to build: the pages' stylesheet, Chart.js and fonts are committed under `app/static/` and copied with the rest. Only someone who changed a template rebuilds the stylesheet, before committing ([docs/frontend-build.md](../docs/frontend-build.md)). `setup.sh` also asks in Step 1 whether to rebuild it (default no).
>
> `config.toml`, `guardrails.toml`, `.env`, `keys/`, and `deploy/.env` are never overwritten. If a systemd unit or timer under `deploy/` changed, run `setup.sh` instead, which reinstalls them.
>
> **Before the restart, `setup.sh` lists the preflights.** After the migration it runs `scripts/preflight_all.py --before-restart`: for Keycloak sign-in, the MCP gateway and the AD detector, whether the module is on, whether its preflight passed, and the lines that failed. It reads only, and a module that is off is not run (Keycloak sign-in is always on: it is the gateway's only sign-in). When nothing failed the script goes on as before. When a module in use failed (or the check did not finish) it asks whether to go on, and the default is no: the gateway is then not restarted, the code and the schema are already updated, and running `setup.sh` again after the fix picks up there. `SKIP_PREFLIGHT=1 bash deploy/setup.sh` leaves the list out. The quick update above does not run it: `(cd ~/opt/llm-gateway && uv run python scripts/preflight_all.py --before-restart)` before the restart is the same list.

### Restarting without an interruption

The gateway runs as four instances of one unit, `llm-gateway@8050` to `llm-gateway@8053` (`deploy/llm-gateway@.service`; the instance name is the port), and nginx's `upstream llm_gateway` sends requests to all of them. `deploy/rolling-restart.sh`, which Step 8 of `setup.sh` calls, restarts them one at a time:

1. The instance being restarted stops accepting connections. nginx cannot connect and sends that request to another instance, which the client does not see. The requests it already holds (streams) run to their end, for at most the unit's `TimeoutStopSec` (300 s); what is still running then is cut.
2. The script waits until the new process answers `/readyz` on its own port, and only then restarts the next one.
3. A new process that is not ready within `GATEWAY_READY_TIMEOUT` (120 s) is stopped, so nginx sends it nothing, and the script ends with an error (`setup.sh` with it). The instance not yet reached was not touched and keeps serving on the version it had.

Use the script for every restart (a changed `.env`, a `config.toml` edited by hand): `systemctl --user restart 'llm-gateway@*'` restarts them all at once, which is an interruption.

Measured with two gateways behind nginx (the example's own `upstream` and `/v1/` blocks) under load, restarted by the script: 1905 short requests, all 200, the slowest 0.05 s; 29 streams of 8 s each, all whole; 20 s for both instances. With the second instance unable to come up: the script stopped with an error and all 1509 requests were answered by the other one.

**Moving an existing host to it (once):**

1. In your own `deploy/llm-gateway.nginx.conf`, add the `upstream llm_gateway { ... }` block of the example above the first `server`, and change every `proxy_pass http://127.0.0.1:8050` to `proxy_pass http://llm_gateway` (the ones with a path too: `http://llm_gateway/v1/`).
2. Make the same change in the installed `/etc/nginx/sites-available/llm-gateway`, then `sudo nginx -t && sudo systemctl reload nginx`. With only the old unit running this already works: a request that tries another port first is refused and passed on until it reaches `:8050`.
3. `bash deploy/setup.sh`. Step 7 starts `llm-gateway@8051`, `@8052` and `@8053`, stops and removes the old `llm-gateway.service`, then starts `llm-gateway@8050`; Step 8 installs the nginx file again.

This one time is not without an interruption: the old unit ran two workers, and while they finish nginx still takes its port for alive (measured: 8 of about 1000 requests answered 502, during the seconds the old workers needed). Do it at a quiet hour. Skipping step 2 works too, with an interruption like every restart until now, and Step 9 installs the nginx file afterwards. `rolling-restart.sh` says so whenever the installed nginx site does not name every instance's port.

**A host already on two instances** (installed when the example had two): add the `:8052` and `:8053` lines to `upstream llm_gateway` in your `deploy/llm-gateway.nginx.conf` and in the installed site, `sudo nginx -t && sudo systemctl reload nginx` (until they run, a request that tries one of them is refused and passed on), then `bash deploy/setup.sh`: Step 8 restarts `@8050` and `@8051` and starts the two new ones. To stay on two instead, give `GATEWAY_PORTS="8050 8051"` on every run and keep the two lines.

**To know:**

- Four processes: four instances of one process each (the single unit before them ran as many workers as its `--workers` said, two as installed). While one restarts, the other three serve. An instance stays one process: with more workers uvicorn's parent keeps the port open while they finish, and requests sent there fail. For more or fewer processes change the instances, in two places that must agree: the `server` lines of nginx's `upstream`, and `GATEWAY_PORTS` on **every** run of `setup.sh` and of the script (`GATEWAY_PORTS="8050 8051"` for two). The script restarts the ports it is given and nothing else: an instance nginx sends to and the script was not told of goes on serving the previous version. Each process has its own database pool (up to 35 connections), so four take up to 140 of the 200 `docker-compose.yml` gives PostgreSQL: raise `max_connections` before going far beyond four.
- Until the last instance is restarted, the previous version serves on the migrated schema. It already did between the migration and the restart; now it does for as long as the streams of the instances before it need. A migration has to leave the previous version working: add first, remove one release later.
- During a restart nginx's error log has a `connect() failed (111: Connection refused) while connecting to upstream` line for every request it passed on. Keep `max_fails=0` on every server and no `keepalive` in the block: the comment in the example says what each costs.
- A setting of this host in the unit (a proxy's `Environment=` lines) goes in a drop-in, `systemctl --user edit llm-gateway@.service`: `setup.sh` overwrites the unit file itself.
- `/metrics` is each instance's own: Prometheus scrapes every one of them (see *Prometheus Metrics*).

## Service Management

```bash
# Gateway (systemd): four instances, llm-gateway@8050 to llm-gateway@8053
systemctl --user status 'llm-gateway@*'     # Check status
bash deploy/rolling-restart.sh              # Restart, one at a time (no interruption)
journalctl --user -u 'llm-gateway@*' -f     # View service output (app logs: ~/opt/llm-gateway/logs/)

# PostgreSQL + oauth2-proxy (Docker Compose)
docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml logs -f
docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml restart
docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml down
```

## Running the gateway in a container, moving to a new server

Everything for that lives in [`deploy/migration/`](migration/README.md), with its own README: the gateway image and its compose file, the steps for moving to a new server, and a drill that rehearses the move. Nothing there is used by a systemd deployment: `deploy/docker-compose.yml` is unchanged, and the gateway container is defined in a separate file that only `deploy/migration/compose.sh` loads.

## Scheduled Jobs and Scripts

The gateway runs its periodic jobs itself; there are no systemd timers or cron entries to install. Every worker runs the loops, and the database makes sure each job runs once per interval across all workers and hosts (a claim in `scheduled_jobs`, or an advisory lock for the rollup). A job that fails is logged (`Scheduled job ... failed`, `Usage rollup failed`) and retried next interval; it never affects requests.

| Job | Schedule | What it does | Default | Setting (`.env`) |
|---|---|---|---|---|
| Usage rollup | every 10 min | Sums closed Asia/Taipei days of `usage_logs` into `usage_daily`, which the admin page, dashboard and exports read. Backfills on first start after the migration. | on | `USAGE_ROLLUP_INTERVAL_S` (`0` = off) |
| Anomaly scan | hourly | Flags unusual usage into `anomaly_events` for the admin panel. Detection only, never blocks anyone. | on | `ANOMALY_SCAN_INTERVAL_S` (`0` = off) |
| Client-rule mail | every 10 min | Sends client-rule mail in batches (20 a run, 2 s apart by default): accounts an admin queued, then those due by a rule's automatic mail and its weekly / monthly reminder. Does nothing while mail is not configured. | on | `CLIENT_RULE_MAIL_INTERVAL_S` (`0` = off), `CLIENT_RULE_MAIL_BATCH`, `CLIENT_RULE_MAIL_PAUSE_S` |
| People who left or moved | hourly | Asks Keycloak which users are disabled and lists them for the admin (`monitor`) or disables their accounts (`enforce`); with `OFFBOARDING_KEYCLOAK_ORG_ATTR`, also updates the department of a person who moved. See [Accounts of people who left](#accounts-of-people-who-left) | **off** | `OFFBOARDING_MODE`, `OFFBOARDING_KEYCLOAK_*`, `OFFBOARDING_INTERVAL_S` |
| Status check | every 5 min | Asks each outside service that is configured whether it is there, with one read each: Keycloak's public signing keys (no credential, no sign-in), Langfuse, the guard server, each Azure endpoint's model list. Nothing is written and no model is called; the answers are the lights on **Admin → Status**. | on | `STATUS_PROBE_INTERVAL_S` (`0` = off) |
| Usage-log retention | daily | **Deletes** `usage_logs` rows older than N days, whole days only, and never a day not yet in `usage_daily` (reports keep it) | **off** | `USAGE_LOG_RETENTION_DAYS` (unset = keep forever) |

`usage_logs` is the billing and audit record, and PostgreSQL holds years of it comfortably, so retention ships off on purpose: deleting it is a governance decision. Deleting a user keeps their usage rows too. `scheduled_jobs` shows each job's last start, finish and outcome. The scripts run the same code by hand and are dry runs without `--execute`:

```bash
cd ~/opt/llm-gateway
uv run python scripts/rollup_usage_daily.py              # rollup watermark and pending days
uv run python scripts/cleanup_usage_logs.py              # retention preview: cutoff and row count
uv run python scripts/cleanup_usage_logs.py --days 180   # custom retention
uv run python scripts/scan_anomalies.py                  # print findings only
uv run python scripts/offboarding_check.py               # who Keycloak reports as disabled; --apply runs it now
uv run python scripts/keycloak_preflight.py              # everything sign-in at Keycloak depends on; reads only
```

`scripts/rollup_usage_daily.py --recompute FROM TO --execute` re-rolls days after a data correction. See [docs/architecture.md](../docs/architecture.md#daily-usage-rollup-appservicesusage_rolluppy).

Upgrading an install that still has the old `llm-gateway-scan` / `llm-gateway-cleanup` timers: re-running `setup.sh` removes them, or by hand:

```bash
systemctl --user disable --now llm-gateway-scan.timer llm-gateway-cleanup.timer
```

Another script, run by hand from `~/opt/llm-gateway`: `scripts/azure_latency_probe.py` (splits Azure latency into phases, direct vs. through the gateway; `--help`).

## Widening usage_logs.id

Migration `f3a9c6d15e72` changes `usage_logs.id` from a 32-bit to a 64-bit number. Every request adds one row and a number is never reused, so the old id ended at 2,147,483,647 requests, whatever retention has deleted since; past that the gateway keeps serving but records no usage. How far along a database is:

```bash
docker exec llm-gateway-pg psql -U <PG_USER> -d <PG_DB> -c "SELECT last_value FROM usage_logs_id_seq"
```

Unlike the other migrations this one **rewrites the table** under an exclusive lock, and the API stalls until it is done (API-key auth reads `usage_logs` for the daily limit). Up to 1 GB of table and indexes that is a moment and `alembic upgrade head` just does it. Above that the migration stops, changing nothing, and `setup.sh` leaves the old version serving. Then:

1. Check free disk: the rewrite needs room for a second copy of the table and its indexes (`SELECT pg_size_pretty(pg_total_relation_size('usage_logs'))`).
2. If usage-log retention is planned too, turn it on first and let its first run finish (unless the id is close to its end). There is less to rewrite afterwards, and the rewrite is what gives the deleted rows' disk space back to the operating system.
3. In a maintenance window, stop the gateway and run the migration with the confirmation:

```bash
systemctl --user stop 'llm-gateway@*'
(cd ~/opt/llm-gateway && USAGE_LOGS_REWRITE_OK=1 uv run alembic upgrade head)
systemctl --user start llm-gateway@8050 llm-gateway@8051 llm-gateway@8052 llm-gateway@8053
```

With the gateway in a container: `bash deploy/migration/compose.sh stop gateway`, then `USAGE_LOGS_REWRITE_OK=1 bash deploy/migration/compose.sh up -d` (the `migrate` service takes the confirmation from the shell and runs before the gateway starts). `load-backup.sh` gives the confirmation itself: when it migrates, the gateway is stopped and the data has just been restored, so a move to a new server widens the id on the way, taking that much longer.

How long depends on the disk. As a measure, a throwaway PostgreSQL 16 rewrote 5 million rows (1.1 GB with indexes) in about 13 seconds. Interrupting it rolls everything back. Don't run it alongside a backup: `pg_dump` holds a lock on the table and the migration gives up after 5 seconds of waiting.

## Health Probes

Two unauthenticated endpoints, served by the Gateway itself:

| Path | Meaning | Codes |
|---|---|---|
| `/healthz` | Liveness — the process is up and the event loop is turning. Does no I/O. | always `200` |
| `/readyz` | Readiness — the database answers `SELECT 1`. Also reports the vLLM health-cache counts for humans to read. | `200` / `503` |

```bash
curl -s localhost:8050/healthz
# {"status":"ok","app":"LLM Gateway"}

curl -s localhost:8050/readyz
# {"status":"ok","database":"ok","downstreams":{"alive":3,"total":4}}
```

`/readyz` deliberately does **not** fail when downstream vLLM servers are down. The health cache is per-worker and empty for the first ~30 s after boot (a fresh worker would report itself unready), and a fleet-wide downstream outage would otherwise pull every Gateway instance out of the load balancer at once — turning a degraded service (Azure/Bedrock still route, clients still get a real error) into a total outage.

The example nginx config exposes both paths without `auth_request`, so an external monitor can poll them; probes local to the host should hit an instance directly (`127.0.0.1:8050` to `127.0.0.1:8053`) and skip nginx entirely. Through nginx the answer is whichever instance took the request, so it says the gateway answers, not that every instance does.

## Prometheus Metrics (optional)

Off until `METRICS_ENABLED=true` is set in `.env`, then on after a restart (`bash deploy/rolling-restart.sh`): `GET /metrics` serves request counts, tokens, spend, latency / TTFT, 429 rejections, in-flight requests and on-prem server health. Each instance serves its own numbers (summed over its workers, where a container runs more than one). Optional `METRICS_DIR` (default `<tmp>/llm-gateway-metrics`) holds the per-process files.

Scrape every instance on the host, not through nginx (the example config returns 404 for `/metrics`, and through nginx a scrape would land on one instance or the other). A total is `sum by (...)` in the query; a counter of one instance starts from zero when that instance restarts, which `rate()` handles:

```yaml
scrape_configs:
  - job_name: llm-gateway
    static_configs:
      - targets: ["127.0.0.1:8050", "127.0.0.1:8051", "127.0.0.1:8052", "127.0.0.1:8053"]   # a container host has :8050 only
```

## Log Privacy

Two settings decide whether user prompts reach durable storage:

| Setting | Default | Effect when on |
|---|---|---|
| `LANGFUSE_CAPTURE_IO` | off | Prompt/response content is sent to Langfuse per request |
| `LOG_REQUEST_BODIES` | off | An Azure/Bedrock 4xx/5xx logs the raw request body under `LOG_DIR` |

With both off, a failed request logs the **shape** of the body — fields present, message roles, content-block types, string lengths — which is what diagnoses a downstream 400, without the prose. Turn `LOG_REQUEST_BODIES` on to chase a specific bug and turn it back off; anything it writes stays for `LOG_RETENTION` (14 days by default) and is readable by anyone with host access.

## Security Settings

- **Audit log.** Every admin / dashboard change, every full API key shown and every export is a row in `audit_log` (admin *Security* → *Audit Log*, CSV download). It is append-only: PostgreSQL triggers refuse UPDATE, DELETE and TRUNCATE, so removing entries means a DBA dropping the trigger on purpose. Each entry is also logged as `Audit | {...}` (usernames, addresses, submitted fields; secrets redacted).
- **Failed-auth throttle.** `AUTH_FAIL_DISTINCT_KEYS` / `AUTH_FAIL_WINDOW_S` / `AUTH_LOCKOUT_S` (default 10 distinct invalid keys in 600 s → 429 for 900 s). It keys on the client address, so uvicorn must trust nginx's forwarded headers; loopback is never locked, which is what you would see if it didn't.
- **Dependency and secret scanning** run in GitHub Actions (`.github/workflows/security.yml`). For Dependabot to open security-fix PRs, turn on *Dependabot security updates* in the repository's Settings → Code security.

<a id="switching-sso-to-keycloak"></a>

## Sign-in at Keycloak

**Step by step, from the first click in Keycloak's console: [docs/keycloak-setup.md](../docs/keycloak-setup.md).** `uv run python scripts/keycloak_preflight.py` checks everything sign-in depends on without changing anything: whether this host trusts Keycloak's certificate (and which CA is missing when it does not), the realm's issuer and signing keys, the accounts that would not be found again, the client's roles and redirect URI, and one real person's token (`--token`). This section is the short reference.

Keycloak is the gateway's only SSO provider: the web UI's access token is a Keycloak access token of the gateway's sign-in client, and the gateway does not start without `KEYCLOAK_ISSUER_URL`. Sign-in has two halves that name the same realm and the same client, oauth2-proxy (`deploy/.env`) and the gateway (`.env`); while they differ the web UI answers 401. API clients (who use an API key) are not touched by any of it.

> **Coming from a version that signed in through AuthCenter?** That token check is gone. Set up the realm and the `KEYCLOAK_*` settings (steps 1 and 3), run the preflight, point oauth2-proxy at the realm (step 2), delete `SSO_PROVIDER`, `AUTH_BASE_URL`, `AUTH_CENTER_APP_ID` and `AUTH_CENTER_PUBLIC_KEY_PATH` from `.env`, then apply both (step 4). A `SSO_PROVIDER` that still names another provider stops the gateway from starting (unset or `keycloak` is fine); the three `AUTH_*` are only a warning line at startup, and `keys/public.pem` is no longer read. Accounts, API keys, limits and usage stay: an account is found again by its username.

**1. In Keycloak (realm admin)**

| What | Setting |
|---|---|
| Client | OpenID Connect, *Client authentication* on, *Standard flow*; valid redirect URI `https://<domain>/oauth2/callback`. Its ID is `KEYCLOAK_CLIENT_ID` / `OAUTH2_CLIENT_ID` |
| Permissions | Two **client roles** on that client: `read` (may use the web UI and sign in from a terminal tool) and `admin` (the admin pages). To give everyone `read`, add it to the realm's default roles. Realm roles are not read. Other names, several names while a role is renamed, and a role of its own for a subsidiary's people are three lists in `.env` (`KEYCLOAK_ADMIN_ROLES`, `KEYCLOAK_USER_ROLES`, `KEYCLOAK_SUBSIDIARY_ROLES`): [docs/keycloak-setup.md](../docs/keycloak-setup.md#other-role-names-a-subsidiarys-people-and-renaming-a-role) |
| Usernames | A person's Keycloak username must equal their gateway username: that is how their account is found. Keycloak lowercases usernames, so check first: `SELECT username FROM users WHERE username <> lower(username) AND NOT is_service_account;`. A name that differs signs in to a new, empty account. `uv run python scripts/offboarding_check.py --everyone` lists the accounts with no Keycloak user of the same name (see [Accounts of people who left](#before-switching-sign-in-to-keycloak)) |
| Who may choose a username | Nobody but the directory: keep *User registration* and *Edit username* off (*Realm settings* → *Login*). Whoever can take a username gets that account, API key included |
| Org code (optional) | A *User Attribute* mapper on the client's dedicated scope: token claim `org_code`, added to the access token. IP allowlist rules by org code need it |
| Access token lifespan | Note it (*Realm settings* → *Tokens*, default 5 min): step 2 needs a shorter refresh |

**2. oauth2-proxy (`deploy/.env`)**

```bash
OIDC_ISSUER_URL=https://keycloak.company.com/realms/company
OAUTH2_CLIENT_ID=llm_gateway
OAUTH2_CLIENT_SECRET=<the client's secret>
# Shorter than the access token lifespan, or the web UI turns 401 once the
# first token expires. (Not set = 1h, oauth2-proxy's default.)
OAUTH2_COOKIE_REFRESH=4m
# Logout ends the Keycloak session too, not only the gateway's cookie
# (write {id_token} as it is: oauth2-proxy fills it in). Step by step, and how
# to check it: "Logout that ends the Keycloak session" below.
OAUTH2_PROXY_BACKEND_LOGOUT_URL=https://keycloak.company.com/realms/company/protocol/openid-connect/logout?id_token_hint={id_token}
```

**3. Gateway (`.env`)**

```bash
KEYCLOAK_ISSUER_URL=https://keycloak.company.com/realms/company   # the same realm URL (required)
KEYCLOAK_CLIENT_ID=llm_gateway
# KEYCLOAK_CA_FILE=/etc/ssl/company-ca.pem     # Keycloak certificate from an internal CA
# KEYCLOAK_JWKS_URL=...                        # Keycloak reached at another address than the issuer's
```

The gateway reads the realm's signing keys from Keycloak itself (`<issuer>/protocol/openid-connect/certs`), so its host must reach Keycloak; there is no key file to copy. It refuses to start without `KEYCLOAK_ISSUER_URL`.

**4. Apply both**

```bash
docker compose -f deploy/docker-compose.yml up -d    # container hosts: bash deploy/migration/compose.sh up -d
bash deploy/rolling-restart.sh
```

Everyone signs in again. Then check: the dashboard opens under your existing account (same API key), `/admin` opens for an account with the `admin` client role and answers 403 for one without it.

- **Every page answers 500** right after oauth2-proxy is pointed at the realm, and the nginx error log says `auth request unexpected status: 502`: oauth2-proxy is not running. `docker logs llm-gateway-oauth2-proxy --tail 20` says why. `x509: certificate signed by unknown authority`: Keycloak's certificate is from an internal CA, and the container sees only the public CAs, not this host's trust store. Set `OAUTH2_PROXY_PROVIDER_CA_FILES=<absolute path of the CA's PEM on this host>` in `deploy/.env` (readable by others; the compose file mounts it into the container) and run `docker compose up -d` again. `issuer did not match`: `OIDC_ISSUER_URL` is not letter for letter the realm's own. `no such host`: the container cannot resolve Keycloak's name (`extra_hosts` in the compose file).
- **Signing in at Keycloak works, then a 502 (or being asked to sign in again)**, and the nginx error log says `upstream sent too big header`: Keycloak's session is larger than one cookie (oauth2-proxy logs *Multiple cookies are required*), and nginx's default buffers cannot hold oauth2-proxy's answer, so the cookie never reaches the browser. Add `proxy_buffer_size 16k; proxy_buffers 8 16k; proxy_busy_buffers_size 32k;` to **both** `location /oauth2/` and `location = /oauth2/auth` of the site (the example file has them), then `nginx -t` and reload. With only the first, sign-in works and every page after it is a 500.
- **`400 Request Header Or Cookie Too Large`** after signing in: the browser sends those cookies back in one `Cookie` header, over nginx's 8k default. Add `large_client_header_buffers 4 32k;` to the site's `server` block (the example file has it).
- **Logout does nothing** (the next page is signed in again without a password): Keycloak's session is still there. See [Logout that ends the Keycloak session](#logout-that-ends-the-keycloak-session). A cookie under the old name after `OAUTH2_COOKIE_NAME` was changed is not read by oauth2-proxy and signs nobody in.
- **401 on every page after a few minutes**: `OAUTH2_COOKIE_REFRESH` is not shorter than the access token lifespan.
- **401 right away**: the gateway log says why (`JWT issuer mismatch`: `KEYCLOAK_ISSUER_URL` is not the token's `iss`; `Keycloak signing keys not read`: the gateway cannot reach Keycloak or does not trust its certificate; `JWT audience mismatch`: `KEYCLOAK_CLIENT_ID` is not the client oauth2-proxy uses).
- **403 `Insufficient scope`**: the account lacks the client role `read` (or, where `KEYCLOAK_USER_ROLES` / `KEYCLOAK_SUBSIDIARY_ROLES` name others, every role of those lists).
- **Terminal tools** (`POST /auth/api-key`) send a Keycloak access token. A tool with its own (public) client needs an *Audience* mapper adding the gateway's client to `aud`, and the gateway client's roles in its tokens.

### Logout that ends the Keycloak session

*Logout* (`/oauth2/sign_out`) deletes oauth2-proxy's cookie, which lives on the gateway's domain. Keycloak's own session is a cookie on Keycloak's domain, which the gateway cannot touch, so without this the next page goes to Keycloak and comes straight back signed in, without a password: Logout looks as if it did nothing. With `OAUTH2_PROXY_BACKEND_LOGOUT_URL` set, oauth2-proxy also calls Keycloak's logout endpoint from the server, with the session's ID token, and Keycloak ends that session. It also signs the person out of every other application that uses the same Keycloak in that browser.

**Who needs it:** a site where Logout should end the person's Keycloak session too. Unset, Logout deletes the gateway's cookie only.

**What it touches:** the oauth2-proxy container only. The gateway, nginx and Keycloak's console are not changed, nothing is migrated, and nobody is signed out by the change: sessions live in the cookie, encrypted with `OAUTH2_COOKIE_SECRET`, which stays as it is.

**Where the files are.** On a host installed with `setup.sh`, the running compose file and `deploy/.env` are in the install directory, **`~/opt/llm-gateway/deploy/`**, not in the git clone: `git pull` alone changes neither. A host that runs the gateway container (`deploy/migration/`) uses `deploy/` of its checkout. The steps below say `$DEPLOY` for that directory:

```bash
DEPLOY=~/opt/llm-gateway/deploy        # setup.sh install
# DEPLOY=/path/to/checkout/deploy      # container host (deploy/migration/)
```

**1. Get the compose file that passes the setting on.** Update the code as in [Updating Code](#updating-code) (`git pull`, then `setup.sh` or the quick update; on a container host, `git pull` in the checkout). Then check that the running compose file has the line; without it the setting never reaches the container:

```bash
grep -n OAUTH2_PROXY_BACKEND_LOGOUT_URL "$DEPLOY/docker-compose.yml"   # must print a line
```

**2. Work out the URL.** It is the realm's logout endpoint with the ID token as the hint: the value of `OIDC_ISSUER_URL` in `$DEPLOY/.env`, then `/protocol/openid-connect/logout?id_token_hint={id_token}`. The preflight prints it for your realm (*oauth2-proxy* → *Logout*):

```bash
grep '^OIDC_ISSUER_URL=' "$DEPLOY/.env"
cd ~/opt/llm-gateway && uv run python scripts/keycloak_preflight.py   # see "Logout"
```

**3. Add it to `$DEPLOY/.env`**, with `{id_token}` written as it is (oauth2-proxy fills it in at each logout) and no quotes:

```bash
OAUTH2_PROXY_BACKEND_LOGOUT_URL=https://keycloak.company.com/realms/company/protocol/openid-connect/logout?id_token_hint={id_token}
```

**4. Apply.** `up -d` recreates oauth2-proxy because its settings changed; PostgreSQL is left alone. Not `restart`: it does not read `.env` again.

```bash
docker compose -f "$DEPLOY/docker-compose.yml" up -d    # setup.sh install
# bash deploy/migration/compose.sh up -d               # container host, from the checkout
```

**5. Check that the container has it**, and started cleanly:

```bash
docker exec llm-gateway-oauth2-proxy env | grep BACKEND_LOGOUT    # the URL, {id_token} included
docker logs llm-gateway-oauth2-proxy --tail 20                    # no error since the restart
```

**6. Try it in a browser:** sign in, press *Logout*, then open `/dashboard` again. Keycloak must ask for the password. While trying, watch `docker logs -f llm-gateway-oauth2-proxy`: nothing is logged when the call works.

**If it does not work:**

| What you see | Why | What to do |
|---|---|---|
| Signed straight back in, nothing in oauth2-proxy's log | The setting is not in the container | Step 5 prints nothing: step 1 (an old compose file), or the line was added to a `deploy/.env` in another directory |
| `error while calling backend logout: ... x509: certificate signed by unknown authority` | The container does not trust Keycloak's certificate | `OAUTH2_PROXY_PROVIDER_CA_FILES`, as in step 2 of [Sign-in at Keycloak](#sign-in-at-keycloak); the logout call uses the same trust as the sign-in |
| `error while calling backend logout: ... no such host` | The container cannot resolve Keycloak's name | `extra_hosts` in the compose file |
| `error while calling backend logout url, returned error code 400` (or 404) | Not this realm's logout URL, or `{id_token}` is missing | Compare with step 2; the preflight's *Logout* line says what is wrong |
| Logout works (no error logged), but the next sign-in at Keycloak still asks for no password | Keycloak signs the person in by itself: Windows sign-in (Kerberos / SPNEGO), or another identity provider behind Keycloak that still has its own session | Keycloak's settings (the realm's authentication flow, the identity provider's logout); nothing in the gateway |

**Going back:** remove the line from `$DEPLOY/.env` and run step 4 again. Logout then deletes the gateway's cookie only, as before.

## Accounts of people who left

Disabling a person's sign-in at Keycloak does not stop their API key: the gateway checks a key against its own accounts and never asks the identity provider. The offboarding job closes that gap by asking Keycloak which users are disabled. It is off until `.env` turns it on, and it asks with a client of its own, never the one people sign in with: it only needs Keycloak to know people by the usernames they have on the gateway.

| `OFFBOARDING_MODE` | What happens to a person Keycloak reports as disabled |
|---|---|
| `off` (default) | Nothing; Keycloak is not asked |
| `monitor` | Listed on the admin page under *Needs attention*, and under the Users table's filter *Sign-in disabled, account still active*. You disable the account (tick the rows → *Disable*). Start here |
| `enforce` | The same, and the gateway disables the account itself, with a row in the audit log (actor `job:offboarding`) |

**1. In Keycloak (realm admin)**: a client of its own, for example `llm-gateway-directory` (the gateway's read-only client for the realm's users: this check and the preflight read with it; one made earlier as `llm-gateway-offboarding` can be renamed in place, see [docs/keycloak-setup.md](../docs/keycloak-setup.md#6-the-checking-client)): OpenID Connect, *Client authentication* on, *Service accounts roles* on, every other flow off. Under *Service accounts roles* → *Assign role* → client roles, search for the role's name, `view-users` (it belongs to the client `realm-management`; the search does not find a client's name), and assign nothing else: it reads, it cannot change a user.

**2. Gateway (`.env`)**

```bash
OFFBOARDING_MODE=monitor
OFFBOARDING_KEYCLOAK_URL=https://keycloak.company.com/realms/company
OFFBOARDING_KEYCLOAK_CLIENT_ID=llm-gateway-directory
OFFBOARDING_KEYCLOAK_CLIENT_SECRET=<the client's secret>
# OFFBOARDING_KEYCLOAK_CA_FILE=/etc/ssl/company-ca.pem    # Keycloak certificate from an internal CA
```

**3. Try it before restarting.** This reads Keycloak and prints who is disabled there and still active here; it writes nothing, and works while the mode is still `off`:

```bash
uv run python scripts/offboarding_check.py
```

Check the list against what you know: a person who left last month should be on it. If someone who left is missing, they were probably deleted in Keycloak rather than disabled, or their username differs; the job only acts on an explicit "disabled", so such an account is not found.

**4. Restart** (`bash deploy/rolling-restart.sh`). The job runs once an hour (`OFFBOARDING_INTERVAL_S`). `scheduled_jobs` holds its last outcome (`name = 'offboarding'`), and the log has an `Offboarding | ...` line whenever it finds someone new.

**Moving to `enforce`**: once the list has been right for a while, set `OFFBOARDING_MODE=enforce` and restart. Everyone still on the list is disabled at the next check.

- **Only an explicit "disabled" counts.** A failed read, an empty answer or a person Keycloak does not know disables nobody. If the check itself stops working (Keycloak unreachable, the secret rotated), *Needs attention* says so.
- **A cap.** `enforce` disables at most `OFFBOARDING_MAX_PER_RUN` (20) accounts in one check. With more due it disables none and lists them: that many at once is more likely a mistake at the source.
- **A person who comes back** is enabled again by an admin, after Keycloak has enabled them. The job never enables an account. In `enforce`, an account you enable while Keycloak still reports the person disabled is disabled again at the next check: make the exception in Keycloak.
- **Service accounts** are never touched. When an owner is disabled, the service account is listed under *Needs attention* as having an owner to review; regenerate its key if that person should no longer have it.
- **`the client sees no users`**: the client has `query-users` but not `view-users`. **`HTTP 401`** on the client's sign-in: wrong secret, or *Service accounts roles* is off. **`HTTP 403`** on the user list: the role is missing. **`HTTP 401`** on the user list, after a sign-in that worked: Keycloak 26.8 and later want the client scope `kc-admin-api` on the client as Default ([docs/keycloak-setup.md](../docs/keycloak-setup.md)); the role is not the cause.

### People who changed department

A person's department (`org_code`) is otherwise what their last sign-in said, so someone who moved keeps the old one until they next open the web UI. It decides which IP allowlist rules admit them and whether they still see a service account that belongs to a department. Name the Keycloak user attribute that holds the org code and the same check updates it:

```bash
OFFBOARDING_KEYCLOAK_ORG_ATTR=department
```

Find the attribute, and see who would change, before setting it for real. This prints the attribute names that exist (never a value) and, once the setting names one, every account whose department differs:

```bash
uv run python scripts/offboarding_check.py --everyone
```

- The value must be **the same code the sign-in gives** (what the Users table shows today). If the list shows nearly everyone as different, it is another kind of value: don't turn it on.
- It updates in `monitor` and `enforce` alike: the mode is about disabling accounts, and this writes what the person's next sign-in would write. Every change is in the audit log (`job:offboarding`).
- An empty value never overwrites a department, and a difference in upper / lower case only is not a change.
- More than `OFFBOARDING_MAX_PER_RUN` (20) people to move in one check changes **nobody** and *Needs attention* says so: that is a reorganisation or a wrong attribute. For a real reorganisation, raise the number for one run.
- With the attribute set the check lists every user of the realm each hour, not only the disabled ones.

### Before switching sign-in to Keycloak

For a site that moves its [sign-in to Keycloak](#sign-in-at-keycloak) from another provider, this check is a safe first step: it uses a client of its own, changes nothing about sign-in, and proves that the gateway host reaches Keycloak and trusts its certificate. `scripts/offboarding_check.py --everyone` also lists the accounts here that have **no Keycloak user of the same name**. Clear that list before the move: after it, each of those people would sign in to a new, empty account. The client for sign-in is a different one (standard flow, client roles `read` / `admin`); this one stays for the check.

## API keys nobody uses any more

A key has no expiry, so a copy left in an old settings file or script works for as long as the account does. The gateway can look for the keys of people that have not been used for 90 days and replace them. It is off until you turn it on in `.env` (restart afterwards):

```bash
UNUSED_KEY_MODE=monitor      # off (default) | monitor | enforce
# UNUSED_KEY_DAYS=90         # at least 30
# UNUSED_KEY_MAX_PER_RUN=20  # enforce: at most this many keys a day, the longest unused first
# UNUSED_KEY_MAIL=on         # also tell the person by mail (off by default; needs the EXCHANGE_* settings)
```

1. Start with `monitor`. The admin page's *Needs attention* lists the keys (*API keys unused for 90 days or more*), people and service accounts apart, and the Users table has the filter *Unused key, due to be replaced*. Nothing is changed.
2. When the list looks right, switch to `enforce`. Once a day the gateway replaces the keys of the people on it: the old key stops working, the account itself is untouched, and the person finds the new key on their dashboard (which says what happened) or gets it when their terminal tool signs in again. The first days work through the backlog, 20 keys a day.
3. Every replacement is in the audit log as `job:unused_keys`.
4. To have each person told by mail as well, set `UNUSED_KEY_MAIL=on`. It is a switch of its own and off by default: replacing keys does not mail anyone unless you turn it on. The mail never contains the key; it says what happened and where the new key is, goes out in the mail job's batches, and is in the *Mail log* as `key_replaced`. Turned on later, it mails only the replacements of the last 7 days.

A service account's key is never replaced, only listed: regenerate one from its drawer once its owner has agreed. An account whose own key has requests in the usage record is never touched even if its key's last-use date says otherwise; *Needs attention* then says the two disagree.

## Database Backup

`deploy/backup-db.sh` takes an online backup: `pg_dump` reads the whole database in one snapshot, so the dump is consistent and the gateway keeps serving. It only blocks schema changes, so never run it alongside `alembic upgrade` / `setup.sh` (the script refuses while an `alembic upgrade` is running).

```bash
bash ~/opt/llm-gateway/deploy/backup-db.sh                  # → ~/backup/llm-gateway
bash ~/opt/llm-gateway/deploy/backup-db.sh /mnt/nas/llmgw   # another directory
bash ~/opt/llm-gateway/deploy/backup-db.sh --check FILE     # is this dump readable? (.gpg needs the private key)
bash ~/opt/llm-gateway/deploy/restore-drill.sh              # restore the latest backup into a throwaway container
```

It reads `PG_USER` / `PG_DB` from `deploy/.env`, checks free space against the database size, writes `daily/llm-gateway-<date>_<time>.dump` (`pg_dump -Fc`) through a temporary file, verifies it with `pg_restore --list` before keeping it, copies the first backup of each month to `monthly/`, and prunes to `KEEP_DAILY` (30) and `KEEP_MONTHLY` (12). Files are `600`, directories `700`: a dump holds every API key. Set `BACKUP_COPY_TO=user@host:/path/` to rsync each backup off the host; without it the script warns that the backup only lives on this machine. Exit code 0 on success; a failure leaves no partial file.

### Encryption

Set `BACKUP_GPG_RECIPIENT_FILE` to a GnuPG **public** key and every backup is written as `llm-gateway-<date>_<time>.dump.gpg`. Only the public key lives on the gateway host; the private key is kept offline by whoever owns the backups, so a stolen disk, NAS or offsite copy yields nothing readable. The dump is verified before it is encrypted, and the plaintext temporary file is deleted right after (it sits for seconds in the `700` backup directory, on the same disk as the database itself); only the encrypted file is kept, copied to `monthly/` and sent to `BACKUP_COPY_TO`. A key that cannot encrypt (wrong file, expired) fails the run before the dump starts. Without a key the script still backs up the database, and warns that the backup is not encrypted; the settings files are then left out (next section).

Create the key pair once, on the key owner's machine, not on the gateway host:

```bash
gpg --quick-gen-key "LLM Gateway backup <dba@your-company.com>" default default never   # set a passphrase
gpg --armor --export dba@your-company.com > llm-gateway-backup.pub.asc                     # → the gateway host
gpg --armor --export-secret-keys dba@your-company.com > llm-gateway-backup.key.asc          # → offline storage
```

Copy the `.pub.asc` to the gateway host (for example `~/opt/llm-gateway/keys/backup.pub.asc`) and add it to the cron line. `BACKUP_GPG_RECIPIENT=<fingerprint>` works too when the key is already in that user's keyring. Losing the private key means losing every encrypted backup: keep two copies in separate places. Decrypt by hand with `gpg --decrypt FILE.dump.gpg > FILE.dump`.

Run it before every upgrade, and daily from cron at an off-peak hour. A database backup is a host task, not one of the gateway's in-process jobs (those never touch Docker):

```bash
30 2 * * * BACKUP_GPG_RECIPIENT_FILE=$HOME/opt/llm-gateway/keys/backup.pub.asc BACKUP_COPY_TO=user@nas:/backup/llmgw/ bash $HOME/opt/llm-gateway/deploy/backup-db.sh >> $HOME/backup/llm-gateway/backup.log 2>&1
```

### Settings files

After the database, the same script backs up the settings files as `daily/config-<same date>_<time>.tar.gz.gpg`, the pair of that run's dump. The monthly copy, the retention counts and `BACKUP_COPY_TO` are the same, and the cron line does not change. In it:

| Where it unpacks | What it is |
|---|---|
| `config/` | `config.toml`, `guardrails.toml`, `client_settings.json` and `mcp_servers.toml` of the `CONFIG_DIR` the gateway really reads |
| `.env`, `deploy/.env` | The gateway's environment; the settings of PostgreSQL and oauth2-proxy |
| `deploy/llm-gateway.nginx.conf` | The site's nginx config, when there is one |

- **It needs the public key.** These files hold the downstream keys and every password, so without `BACKUP_GPG_RECIPIENT_FILE` (or `BACKUP_GPG_RECIPIENT`) they are not backed up, and the output says so. Plaintext is never written to disk, not even as a temporary file.
- `config.toml` and `.env` must be there; any other file the site does not have is skipped and named. When this part fails, the database's backup is still finished and copied off the host, and the script ends non-zero.
- The directory is found by itself: the one the running gateway container mounts, `.env`'s `CONFIG_DIR`, `config/` in the install directory, the install directory, in that order; the output says which. On a host with only the database, set `BACKUP_CONFIG=0`.
- **Not in it**: the TLS certificate and its private key (reissue them, or keep them elsewhere), the company CA's file, the code (it is in git). There is one a day: of two changes on the same day, the version in between is not kept.

To get old settings back (on the machine with the private key; what comes out is plaintext, delete it afterwards):

```bash
gpg --decrypt config-<date>_<time>.tar.gz.gpg | tar -tzf -                                   # what is in it
gpg --decrypt config-<date>_<time>.tar.gz.gpg | tar -xzOf - config/config.toml > config.toml  # one file
mkdir -m 700 restored && gpg --decrypt config-<date>_<time>.tar.gz.gpg | tar -xzf - -C restored # all, into an empty directory
```

Put the files back where they belong (those of `config/` in `CONFIG_DIR`, the install directory when it is not set) and restart the gateway.

### Restore drill

`pg_restore --list` proves a file is readable, not that it restores. `deploy/restore-drill.sh` does the real thing: run it quarterly and after any change to how backups are taken. It never connects to the production database.

```bash
bash ~/opt/llm-gateway/deploy/restore-drill.sh                     # latest file in <BACKUP_DIR>/daily
bash ~/opt/llm-gateway/deploy/restore-drill.sh FILE                # a specific .dump or .dump.gpg
DRILL_GPG_KEY=/media/usb/llm-gateway-backup.key.asc \
    bash ~/opt/llm-gateway/deploy/restore-drill.sh                 # encrypted: bring the private key
```

It starts a throwaway container from the **same image** as `llm-gateway-pg` (or `DRILL_IMAGE`) with no network, decrypts and restores with `pg_restore --exit-on-error`, then checks the schema version, the row counts of `users` / `usage_logs` / `usage_daily` / `audit_log`, the newest usage row, and that `audit_log`'s append-only triggers came back. Then it opens the settings files of the same backup: `config.toml` and `.env` are there and every TOML / JSON file parses (read in memory, never written to disk or shown). The log line says `config=<number>files`, or `config=missing` when that backup has none. The container is removed with its data volume whatever the outcome. `DRILL_GPG_KEY` is imported into a temporary GnuPG directory that is deleted on exit, so the private key does not stay on the host; without it the user's own keyring is used. gpg asks for the passphrase on the terminal.

Every run, passed or failed, appends one line to `<BACKUP_DIR>/restore-drill.log` (`DRILL_LOG`): time, result, file and its SHA-256 prefix, who ran it, restore and total time, schema version and counts. That file is the evidence an auditor asks for (ISO 27001 A.8.13), and the restore time is a measured figure for your RTO. Exit code 0 only when the restore and every check passed.

To restore after a real loss, into a fresh database (decrypt first: `gpg --decrypt FILE.dump.gpg | ...`):

```bash
docker exec -i llm-gateway-pg pg_restore -U "$PG_USER" --create -d postgres < FILE
```

## Database Health Check

`deploy/db-health.sh` lists what PostgreSQL is using and points out what needs attention. It only reads, and the gateway keeps serving:

```bash
bash deploy/db-health.sh
```

- **Disk**: every subdirectory of the data directory, every database, every table of the gateway database with its data, indexes, row estimate and dead rows, every index, and the tables of any other database above 100 MB in the same PostgreSQL.
- **What stops space from being reclaimed**: replication slots nobody reads (PostgreSQL keeps the WAL for them forever), transactions left open (no table's dead rows can be removed meanwhile), prepared transactions, a failing WAL archive, autovacuum off.
- **`usage_logs`**: rows, size, the days it covers, and how much of its id range is used.
- **The gateway's own jobs**: how far the daily rollup has got, each scheduled job's last result.
- **Memory**: PostgreSQL's memory settings, every container's current use, the gateway service, the host.

It ends with one line saying where the space is and a list of anything it flagged (the thresholds are the constants at the top of the script). Exit status: 0 nothing to note, 1 something flagged, 2 cannot connect.

It sends `SELECT` statements only, on a read-only connection with a 15-second statement limit and a 2-second lock wait, counts rows from PostgreSQL's statistics rather than scanning a table, and writes no file. It reads `PG_USER` / `PG_DB` from `deploy/.env` like `backup-db.sh` (`ENV_FILE`, `PG_CONTAINER` to override).

## Host Check

`deploy/host-check.sh` looks at what stops the service or loses data, and says when something is wrong:

| Check | It is a problem when |
|---|---|
| gateway | An instance's `/readyz` is not 200 three times in a row (5 s apart); not while `rolling-restart.sh` runs, unless every instance is gone |
| containers | `llm-gateway-pg` or `llm-gateway-oauth2-proxy` is not running, or Docker does not answer |
| TLS certificate | The one nginx **serves now** has less than `CERT_WARN_DAYS` (30) days left, or 443 on this host does not answer |
| disk | The disk of the system, `PGDATA_DIR`, the backups, the logs or Docker is `DISK_WARN_PCT` (85) % full or more |
| backups | The newest database backup or settings backup is older than `BACKUP_MAX_AGE_H` (26) hours, or there is none |
| log | Since the last check, usage was not written to the database (`Failed to log usage`) or a scheduled job failed |

Run it by hand first. It lists the result of every check (it reads only and writes no file), so you can see that it looks at the right ports, name and directories:

```bash
bash ~/opt/llm-gateway/deploy/host-check.sh
```

Then add it to cron. With `--notify` it is quiet, and prints once when a problem starts, when one ends and when the log has new failures; what is not solved is said again every `REMIND_HOURS` (24). cron mails what it prints to `MAILTO` (the host needs an MTA that can send):

```bash
MAILTO=ops@your-company.com
*/10 * * * * bash $HOME/opt/llm-gateway/deploy/host-check.sh --notify
```

When the host cannot send mail, or the message belongs in a chat, set `HOST_CHECK_NOTIFY` to a command that takes the message on its stdin; when it fails, the message is sent again the next time. Put a long command in a script of your own (`%` has a meaning in a crontab):

```bash
*/10 * * * * HOST_CHECK_NOTIFY="$HOME/bin/notify-team" bash $HOME/opt/llm-gateway/deploy/host-check.sh --notify >> $HOME/backup/llm-gateway/host-check.log 2>&1
```

- What it shares with the other scripts must agree: if you changed `GATEWAY_PORTS`, `BACKUP_DIR` or `BACKUP_CONFIG`, give them here too. `CHECK_TLS=0` when TLS ends on another machine, `CHECK_BACKUP=0` when the backups are made elsewhere; the other variables are at the top of the script.
- A message holds the host's name, paths and numbers, never a user, a key or a line of the log.
- **What it cannot see**: it runs on the same host, so when the host is off or cut off it cannot say so. Have another machine ask `https://<gateway>/readyz`. A vLLM server that is down, the share of 5xx and the latency are not here either (see Prometheus Metrics and the admin's *Status* tab).

Exit status: 0 nothing wrong, 1 something is, 2 wrong usage, a message that could not be sent, or a previous run that has not finished.

## PostgreSQL Data Migration (Volume Change)

When moving PG data to a different volume (e.g., wrong disk mount, capacity expansion), using `pg_dumpall` logical backup is safest — unaffected by filesystem or permission differences.

```bash
# 1. Export entire database (while container is still running)
docker exec llm-gateway-pg pg_dumpall -U "$PG_USER" > /tmp/pg_backup.sql

# 2. Stop all services
docker compose -f deploy/docker-compose.yml down

# 3. Update deploy/.env, point PGDATA_DIR to new volume
#    e.g.: PGDATA_DIR=/mnt/new-volume/pgdata

# 4. Start PG (initializes empty database on new volume)
docker compose -f deploy/docker-compose.yml up -d postgres

# 5. Import backup after PG is ready
docker exec -i llm-gateway-pg psql -U "$PG_USER" -d "$PG_DB" < /tmp/pg_backup.sql

# 6. After verifying data, start remaining services
docker compose -f deploy/docker-compose.yml up -d
```

> **Note**: Ensure the new volume is mounted and has sufficient space before proceeding. `$PG_USER` / `$PG_DB` correspond to values in `deploy/.env`.

## Directory Structure

```
~/opt/llm-gateway/
├── app/                      # Application code
├── scripts/                  # Anomaly scan, usage-log cleanup, one-off tools
├── .venv/                    # uv-managed virtual environment
├── config.toml               # Model routing config
├── guardrails.toml           # Guardrails' settings (written by the admin panel; absent until then)
├── .env                      # Application env vars
├── logs/                     # App log files, one per worker (LOG_DIR)
└── deploy/
    ├── docker-compose.yml    # PG + oauth2-proxy
    ├── .env                  # Docker services env vars (template: .env.example)
    ├── pgdata/               # PostgreSQL data
    ├── setup.sh              # Deployment script
    ├── backup-db.sh          # Online backup: the database (pg_dump, verify, encrypt, retention) and the settings files (encrypted only)
    ├── db-health.sh          # Read-only report: disk and memory use, what blocks space reclaim, usage_logs
    ├── host-check.sh         # Host check: gateway, containers, certificate, disks, backups, log; speaks when something changes (cron)
    ├── restore-drill.sh      # Restore a backup into a throwaway container, log the result
    ├── migration/            # Gateway container, move to a new server, and its drill (own README)
    ├── gen-selfsigned-cert.sh               # Self-signed TLS cert for :443
    ├── llm-gateway@.service                 # Gateway systemd unit, one instance per port (@8050 to @8053)
    ├── rolling-restart.sh                   # Restart the instances one at a time (setup.sh Step 7 calls it)
    ├── llm-gateway-example.nginx.conf       # Nginx template
    └── llm-gateway.nginx.conf               # Your site copy (gitignored)
```

## Config Files

| File | Purpose |
|---|---|
| `deploy/.env` | Docker services: PG credentials/port/`PGDATA_DIR`, OIDC issuer, oauth2-proxy client, redirect URL, cookie |
| `.env` | Gateway app environment; see below |
| `config.toml` | Model routing (vLLM, Azure, Bedrock), pricing, fallback, `[app]` runtime settings |
| `guardrails.toml` | Guardrails' settings: the judge model, the policies of the two groups (DLP, Conduct), the categories. Written by the admin panel's *Guardrails* card, beside `config.toml`; without it Guardrails is off. `backup-db.sh` backs it up with `config.toml`; it holds the judge's API key and the policies. [`guardrails.toml.example`](../guardrails.toml.example) explains every key |

`.env` is read by the systemd unit (`EnvironmentFile`); restart the gateway after editing it. [`.env.example`](../.env.example) documents every variable, and the root [README](../README.md#env-environment) has a table with defaults. In short:

- **Core**: `DATABASE_URL`, `APP_TITLE`, and the web UI's sign-in, `KEYCLOAK_ISSUER_URL` (required) and `KEYCLOAK_CLIENT_ID` (see [Sign-in at Keycloak](#sign-in-at-keycloak))
- **Cloud network**: `AZURE_HTTP_PROXY` / `BEDROCK_HTTP_PROXY` and `AZURE_INSECURE` / `BEDROCK_INSECURE` (see Proxy Configuration)
- **Bedrock shared credentials**: `BEDROCK_REGION`, `BEDROCK_AWS_ACCESS_KEY_ID`, `BEDROCK_AWS_SECRET_ACCESS_KEY`, used by every `[bedrock_models.*]` entry that doesn't set its own. Kept here so the secret never reaches `config.toml` or the admin page.
- **Budgets**: `ENFORCE_DAILY_LIMIT=false` is a gateway-wide soft mode (overruns are logged, not rejected). There is no per-user "unlimited": a user limit of `0` is a $0 budget.
- **Logging**: `LOG_DIR`, `LOG_LEVEL`, `LOG_ROTATION`, `LOG_RETENTION`, `SLOW_REQUEST_WARN_S`, `LOG_REQUEST_BODIES` (see Log Privacy)
- **Langfuse** (optional): `LANGFUSE_HOST` + `LANGFUSE_PUBLIC_KEY` + `LANGFUSE_SECRET_KEY` (all three, or it stays off), `LANGFUSE_SAMPLE_RATE`, `LANGFUSE_CAPTURE_IO`
- **Connection pool**: `DOWNSTREAM_MAX_CONNECTIONS` (default 1000; each open stream holds one connection)

## Nginx Configuration

`setup.sh` builds the site from **`deploy/llm-gateway.nginx.conf`**, your copy of `deploy/llm-gateway-example.nginx.conf`, replacing `__APP_DIR__` and `llm-gateway.your-domain.com`. Create that copy before step 9, and keep your edits there: every run that reaches step 9 rewrites `/etc/nginx/sites-available/llm-gateway`.

The example's `:443` block points at Let's Encrypt paths (`/etc/letsencrypt/live/<domain>/`) and `nginx -t` fails until those files exist. Every page is served from that block, so get a certificate before installing: Let's Encrypt, a company CA, or `bash deploy/gen-selfsigned-cert.sh` (airgapped hosts; writes `/etc/nginx/ssl/llm-gateway.{crt,key}` by default and prints the edits to make; browsers warn about a self-signed certificate).

The example sets `server_tokens off;` in both server blocks, so responses say `Server: nginx` without the version and nginx's own error pages do not print it. A site copy made from an older example lacks the line: add it under each `server_name`, or once in the `http {}` block of `/etc/nginx/nginx.conf` to cover every site on the host.

The gateway serves every model API route without the `/v1` prefix too (`/chat/completions` beside `/v1/chat/completions`), for a client whose base URL leaves `/v1` out. The example passes them in one location, `location ~ ^/(models|chat/completions|...)(/|$)`; a site copy made before it had that location sends those requests to `location /`, where a client with an API key gets the browser sign-in page instead of an answer. Copy the block from the example, above `location /auth/`. The same goes for `location ~ ^/(docs|openapi\.json)$` if `/docs` should open without a sign-in (delete that block to keep it behind one). `tests/test_nginx_example.py` fails when the gateway gains a route without the prefix that the example does not pass.

To adjust the installed site by hand:

```bash
sudo nano /etc/nginx/sites-available/llm-gateway
sudo nginx -t && sudo systemctl reload nginx
```

Let's Encrypt certificate (optional):

```bash
sudo certbot --nginx -d your-domain.com
```

### Moving an existing HTTP deployment to HTTPS

Earlier versions served the Web UI over HTTP and only the API on `:443`. To switch an existing install:

> **Updating the code before switching?** `docker-compose.yml` now makes the SSO cookie `Secure`, which a browser never sends over plain HTTP: sign-in to the Web UI stops working. Until step 5, add `OAUTH2_COOKIE_SECURE=false` to `deploy/.env` before running `setup.sh`, and remove it when you switch.


1. **Certificate.** The whole site now needs one the browsers trust: Let's Encrypt, a company CA, or `deploy/gen-selfsigned-cert.sh` (self-signed makes every browser warn; prefer a company CA on an intranet).
2. **Keycloak.** Allow `https://<domain>/oauth2/callback` on the sign-in client (*Valid redirect URIs*). Keep the old `http://` callback until the switch is done.
3. **`deploy/.env`.** Edit `OAUTH2_REDIRECT_URL` to `https://<domain>/oauth2/callback` by hand: `setup.sh` never overwrites an existing `deploy/.env`.
4. **Nginx.** Merge the new example into your `deploy/llm-gateway.nginx.conf` (all locations under `:443`; `:80` keeps the model API and redirects the rest with 308), then run `setup.sh` or `sudo nginx -t && sudo systemctl reload nginx`. If `:443` carries `allow` / `deny` lines, they now gate the Web UI and login too, and they do not reach the `:80` server: repeat them there, or a range refused on `:443` gets in over `http://`.
5. **oauth2-proxy.** `docker compose -f ~/opt/llm-gateway/deploy/docker-compose.yml up -d` recreates it with the https callback and the `Secure` cookie. Everyone signs in once more: the old cookie was not `Secure`.
6. **Clients.** Change every base URL to `https://`: Claude Code `ANTHROPIC_BASE_URL`, SDK `base_url`, and `GATEWAY_URL` in `setup/install-claude-code.bat`. Until they have, the `:80` server answers them in the clear (next step).
7. **The API on HTTP.** The example's `:80` server keeps the model API on HTTP with its own access log, so no client breaks at the switch and you can see who still calls `http://` (the *Clients* tab's `CC002` lists the accounts and can tell them). When the log stays empty, delete that location: the API is then redirected with 308 like everything else.
8. **HSTS, later.** Once everything works over https, uncomment the `Strict-Transport-Security` line with a short `max-age` and raise it after a while.

Check:

```bash
curl -sI http://your-domain.com/dashboard | head -3      # expect 308 and Location: https://...
curl -s http://your-domain.com/v1/models -H "Authorization: Bearer <key>" | head -c 200   # answered while :80 keeps the API
curl -s https://your-domain.com/v1/models -H "Authorization: Bearer <key>" | head -c 200
```

## Proxy Configuration

`setup.sh` does not prompt for a proxy. It exports `http_proxy` from your shell to the commands it runs (e.g. `uv sync`) with `no_proxy=localhost,127.0.0.1,*.company.local`; the Docker daemon needs its own proxy configuration to pull images:

```bash
export http_proxy=http://proxy.example.com:8080
```

The commented `HTTP_PROXY` / `HTTPS_PROXY` lines in `llm-gateway@.service` do **not** reach the gateway's downstream traffic: its httpx clients are built with an explicit transport, so httpx ignores proxy environment variables. Use the per-cloud settings below.

### Cloud-only HTTP proxy (Azure, Bedrock)

If Azure OpenAI or AWS Bedrock can only be reached through a corporate HTTP proxy while internal vLLM downstreams must stay direct, set `AZURE_HTTP_PROXY` and/or `BEDROCK_HTTP_PROXY` in the Gateway's `.env`. Only that cloud's downstream calls (from `/azure/v1/*`, `/aws/v1/*` and the `/v1/*` aliases that route there) go through it; vLLM traffic always goes direct. Inline credentials are supported (`AZURE_HTTP_PROXY=http://user:pass@proxy.company.local:8080`). If a TLS-inspecting proxy re-signs the cloud's certificate with a CA the host doesn't trust, `AZURE_INSECURE=true` / `BEDROCK_INSECURE=true` turn off certificate verification for that cloud's client only.
