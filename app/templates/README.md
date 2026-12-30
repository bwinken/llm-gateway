# Web UI Frontend Pages

[中文版](README.zh-TW.md)

All pages are protected by oauth2-proxy + nginx `auth_request` — users must complete SSO login first. Pages are rendered with Jinja2 templates + Tailwind CSS (built into `app/static/css/tailwind.css`) + Chart.js, all served from this site.

## Page Overview

```
/                    → Redirects to /dashboard (requires read or admin scope)
/dashboard           → User Dashboard (requires read or admin scope)
/admin               → Admin Panel (requires admin scope)
/admin/models        → Model Config (requires admin scope)
/setup               → Claude Code installer page (requires read or admin scope; SSO-protected; off with SETUP_PAGE_ENABLED=false)
disabled.html        → Rendered by AccountDisabledError handler when a disabled user hits any HTML route
/oauth2/sign_out     → Logout (handled by oauth2-proxy)
```

---

## `/dashboard` — User Dashboard

**File**: `dashboard.html` ← `dashboard/page.py` (data: `services/dashboard_view.py`; the same data as JSON: `/dashboard/api/*`)
**Permission**: JWT scope includes `read` or `admin`

The page is drawn for both themes, light and dark (`page_themes`; every colour is a theme variable, and the charts read theirs with `gwColor` and draw again on `gw:theme`). A side navigation on the left (a row of sections above the page below `lg`) holds the sections, shown one at a time by `gwTabs('dashTabs', 'dashTab')` (see [`base.html`](#basehtml--base-layout)): **Models** (the default; a "N down" / "N queueing" count), **Usage** (this month's cost), **Service accounts** (only for people who own one) and **How to use**. Under the open section it lists that section's parts (`data-jump`: opens the section and scrolls to the part; the part in view is marked while scrolling), and below the sections it links *My API key*, *Set up Claude Code* and the API reference (`/docs`). A toggle at its top folds it to its icons (`gwSideNav` in `base.html`; kept per browser). The page header, one *Needs your attention* card and the budget hero stay above the sections.

### Page Sections

| Section | Tab | Description |
|---|---|---|
| **Header** | — | "Set up Claude Code" link (→ `/setup`) and **My API Key** button (opens the key modal) |
| **Needs your attention** | — | One card, one item each with a coloured edge, and no card when there is nothing: the key the gateway replaced, older-format keys, client-rule notices, model changes, the auto mode review's hook (its two scripts and *I don't use auto mode*, until the hook has called), and *Get started* (while the account has no requests this month; links to `/setup`). Client-rule notices for this account (`_client_notices.html`), only while it has something open. Leads with **one** patch download (`.bat` / `.sh`) that fixes everything a script can fix, says which notices it does not cover, and offers *I've applied everything* with two or more notices. Each row explains one notice, shows its variables for doing it by hand and has *I've applied it*; no row has a download of its own |
| ↳ **Please regenerate your API key** | — | Shown when the user's key, or a key of an app they own, predates the current 256-bit format (`schema.is_legacy_api_key`). Asks them to regenerate when they can update their clients; nothing is forced, the old key keeps working. Removed in place once the user regenerates their own key |
| **Spent today (budget hero)** | — | Today's cost vs `daily_limit_usd`, Remaining (coloured by state: ok < 70 % · warn < 90 % · crit < 100 % · over), time until the reset (local midnight), and one bar. `daily_limit_usd = 0` shows "No daily budget on this account". When the user may use a cloud backend (an admin by the token's scope always), the bar is split by backend (on-prem green, Azure violet, AWS orange) with a legend of each one's amount — only the backends the user can use — and a thin **Cloud (Azure + AWS)** line below gives today's combined cloud spend against the user's cloud cap (`deps.effective_cloud_limit`; hidden when there is no cap) |
| **This month** | — | Monthly cost, requests, tokens in / out (with today's figures) |
| **Base URL** | Models | The one base URL every model answers on, without `/v1` (every model route is served with and without the prefix; the model's name decides the backend; no `/azure/v1` or `/aws/v1` is shown), with Copy, and the legend of the cards' capability letters (T tools, R reasoning, V vision, C prompt cache) and of the price (in / out; cache read / write where the model has its own) |
| **On-Prem Models** | Models | Every non-hidden vLLM model as a card, grouped by type (the types side by side, a group as wide as its cards) in the one display order: name with a copy button, display name, billed in / out price per 1M (per-model → per-type → default, same as billing), context and max out (`128K · 32K out`), state (available with running, queued, busy, or down with the model its requests go to), capability letters, and a third line when the model has its own prompt-cache prices or declares reasoning-effort levels (`cache $0.30 read · $3.75 write`, `effort low · medium · xhigh`; the *R* and *C* letters' tooltips give the whole rule and the prices). All of it from `model_catalog.model_extras`, what `/v1/status` gives. A down or busy model's card is tinted red, a queueing one amber. Header shows online / queueing / down counts |
| **Azure OpenAI Models** | Models | Only when `can_use_azure`, or for an admin by the token's scope. Non-hidden `[azure_models.*]` as the same cards (price, cache prices, effort levels, context, capabilities; no health check, so *Managed service*). If access is granted but nothing is configured, shows "Contact your administrator" |
| **AWS Bedrock Models** | Models | Same as Azure, for `can_use_bedrock` (or an admin by the token's scope) and `[bedrock_models.*]` |
| **Usage Trend** | Usage | Chart.js bars, 30 days, stacked by backend (on-prem / Azure / AWS), toggle between Cost (USD) / Requests |
| **Cost by Model** | Usage | Per-model cost grouped by backend (On-Prem / Azure / AWS Bedrock) with a share bar and doughnut chart; This Month / Today toggle and a Refresh button, both fetching `GET /dashboard/api/model-breakdown?period=month\|day` and re-rendering in place. Backends the user has no access to are left out |
| **Daily Breakdown** | Usage | Last 30 days with requests: requests, cost, input / output tokens |
| **Connect** | How to use | The one base URL (the root: every model route answers with and without `/v1`, so it is the same for the OpenAI SDKs, Claude Code and the Anthropic SDKs) with Copy, and how to send the key (`Authorization: Bearer` or `x-api-key`) |
| **Protocols** | How to use | OpenAI-compatible, Anthropic Messages, rerank / score, all on the one base URL: the model's name decides the backend |
| **Endpoints** | How to use | The model API's routes with the model types each serves, and the account endpoints (`/v1/me`, `/v1/status`, `/v1/usage`) |
| **Examples** | How to use | Python (OpenAI SDK), curl, the Anthropic SDK, Claude Code's `settings.json`, embeddings and rerank, with the account's own first chat / embedding / reranker model. The key is never in them: they read `GATEWAY_API_KEY` |
| **Limits and errors** | How to use | The daily limit and its 429, the concurrency 429, fallback with `X-Model-Fallback`, 401 / 403 |
| **Service accounts** | Service accounts (a section of its own, shown only to people who own one) | One card per owned service account: truncated API key with Copy and Regenerate, daily limit, this month's cost / requests / tokens, and a table of this month's usage per model (backend, requests, tokens, cost, share of the account's month) |

### Available Actions

| Action | Path | Description |
|---|---|---|
| View API Key | Button → Modal | Shows full API key, copyable to clipboard |
| Regenerate Key | `POST /dashboard/refresh-key` | Regenerate own API key (old key immediately invalidated); from the key modal |
| Regenerate service account key | `POST /dashboard/app/{id}/refresh-key` | Regenerate owned service account's API key (owner only) |
| Copy service account key | Button | Copy service account's full API key |
| Cost by Model refresh | `GET /dashboard/api/model-breakdown?period=` | JSON for the Cost by Model card (`month` or `day`) |
| The page's data as JSON | `GET /v1/me` · `/v1/status` · `/v1/usage` · `/v1/service-accounts` · `/v1/notices`, signed in by SSO; a key in full is `GET /dashboard/api/api-key` | Not used by this page: for a frontend of its own (see *Dashboard* in `docs/architecture.md`) |
| Download installer | `GET /dashboard/install-claude-code.bat` | Personalized Claude Code installer (linked from `/setup`) |
| Download settings patch | `GET /dashboard/client-rules/all/patch.{bat,sh}` | One script for everything the account has open (the mail links to the same URL) |
| I've applied it / everything | `POST /dashboard/client-rules/{id}/resolved` · `/all/resolved` | Hides the notice(s); the page then loads again |
| Download key patch | `GET /dashboard/api-key/patch.{bat,sh}` | From the key modal: sets `ANTHROPIC_AUTH_TOKEN` to the current key and removes `ANTHROPIC_API_KEY`. The modal points at it after *Regenerate* |

---

## `/admin` — Admin Panel

**File**: `admin.html` ← `admin/page.py`
**Permission**: JWT scope includes `admin`

Drawn for both themes. On the left, the shared `_admin_tabs.html` side navigation with **Overview / Users / Clients / Security / Limits / Settings** (in-page tabs via `gwSideNav('adminTabs', 'adminTab', 'adminPanels', …)`, the open tab's sections listed under it as jumps) and **Models** / **Guide**, links to pages of their own; it folds to its icons. Above the sections: only the **Needs attention** strip, a `<details>` that is one line of counts when folded (open on Overview, folded on the other tabs; it follows the `gw:tab` event), so the open section is on screen when the page opens. Tab badges: Users shows "N blocked" / "N near limit" (else the account count); Limits shows "limit: monitor|enforce" while the concurrency limit is on.

### Page Sections

| Section | Tab | Description |
|---|---|---|
| **Needs attention** | — | Folded: counts per kind (models down, anomalies, at / near daily limit, client rules violated). Open: Three columns: open usage anomalies from the gateway's hourly scan (`app/services/anomaly_scan.py`) (severity, user/model, rule, summary; Ack / Resolve buttons), on-prem models down or queueing, and accounts at ≥ 90 % of today's daily limit (each links to `?q=<username>#users`). Below them, when there is any: client rules violated, service account owners to review, and people whose sign-in was disabled at Keycloak while their account still works (the offboarding job, `app/services/offboarding.py`: each opens the account, a link lists them in the Users table; it also says when that check is not working). Collapses to "All clear" when empty |
| **Key numbers** | Overview | Spend today, Requests today, Active users today, In flight now (concurrency leases; "tracking off" when the limit is `off`), this month's cost / requests / tokens |
| **DAU Trend** | Overview | Chart.js bar chart, 30-day Daily Active Users, today's DAU in top-right |
| **Service Account Leaderboard** | Overview | Service account ranking, top-10 by monthly cost descending |
| **User Leaderboard** | Overview | User ranking, top-10 by monthly cost descending, shows display_name and org_code badge |
| **Department Usage** | Overview | Usage grouped by org_code: Users, Cost, Input / Output Tokens, Reqs; client-side pager past 15 rows |
| **Export Usage Report** | Overview | Month range (max 24 months) → **Download xlsx** (`GET /admin/api/export/usage.xlsx`, 4 sheets) or **Backend costs (CSV)** (`GET /admin/api/export/user-backend-costs.csv`, one row per month × account with On-prem / Azure / Bedrock cost columns) |
| **Access review** | Users | Under the *Special access* strip: pick a department (or all) → **Download xlsx** (`GET /admin/api/export/access-review.xlsx`), a workbook a manager can go through: permissions, limits, key age and last use, owners, what to check. No API key in it |
| **User Management** | Users | Users / Service accounts sub-toggle (each service account row has the owner picker: who it is assigned to, saved on every change), server-side search (`q`, ILIKE on username / display_name / org_code), server-side pagination (`limit/offset`, `app_limit/app_offset`), **Export Users (CSV)** (`GET /admin/api/export/users.csv`). Users table: User, API Key (View Key, with *used N d ago* / *never used* — amber past 90 days — and *old format* for keys predating the current format; the tooltip gives the key's issue and last-use dates), Total Spend, Daily Limit (+ *Cloud $*), Actions. Apps table adds an editable Owner column. The status filter includes **Older-format API key** (`legacy_key`) and **Key unused 90+ days** (`stale_key`), for access reviews |
| **Concurrency Limit** | Limits | Mode (`off` / `monitor` / `enforce`) + per-account limit (≥ 1) → `POST /admin/concurrency-limit`; shows requests in flight, accounts and busiest account. Enforce asks for confirmation |
| **Default Daily Limit** | Limits | `POST /admin/default-limit` — sets `[app].default_daily_limit_usd` and bulk-bumps any user with `0 < daily_limit_usd < new_floor` up to the floor (users at `daily_limit_usd = 0`, a deliberate $0 budget, are never modified) |
| **Cloud Daily Limit** | Limits | `POST /admin/cloud-limit` — default cap on each user's combined Azure + AWS spend per day (`[app].cloud_daily_limit_usd`) for users with cloud access and no *Cloud $* of their own. Blank = no default cap; 0 = cloud refused |
| **Cloud Budget Fallback** | Limits | Checkbox → `POST /admin/cloud-budget-fallback`. When on, a `/v1/*` cloud request over the cloud cap is served on-prem instead of a 429 (the overall daily limit still applies; `/azure/v1/*` and `/aws/v1/*` never fall back) |
| **Create Service Account** | Users | Name (used as typed; no prefix), Daily Limit, Owners (the owner picker: type to search, pick existing people from the matches) → `POST /admin/users/create`, handled in place (errors as a toast, the new row loaded into the table). Service accounts are created concurrency-waived |
| **Site Links** | Settings | Support Bot URL (floating button on every page) and Install Guide URL (card on `/setup`) → `POST /admin/site-links`. Only `http(s)://` or site-relative URLs; empty hides the element |
| **Client rules** | Clients | Settings and violators of the built-in checks (`client_checks.py`, CC001…), Claude Code versions in use, *Mail everyone* and *Test the combined mail* (every rule that is on in one mail with one merged patch), the mail log (every mail tried: address, rules, why, sent or failed; filter, search, paging), deprecated / retired checks; see Client rules in `docs/architecture.md`. |
| **Status** (the row of lights and the six cards under it) | Status | What the gateway knows of everything it depends on (`system_status.build`): on-prem servers, cloud backends, database, background jobs, outside services and files, and one row per connection to Keycloak. On top one light per row (`.gw-light`: green OK, red to look at, a ring on but not seen working yet, grey off), with what is known of it as a tooltip (`gw-tip gw-tip-lines`, the row's `tip`) and a click that opens its card; a card with nothing to look at starts folded (`data-fold-default`). Read-only; opening the page probes nothing: whether Keycloak, Langfuse, the guard server and each Azure endpoint answer is asked every 5 minutes by a background job (`status_probe`) and read from `status_probes`; see `docs/architecture.md`. |
| **IP Allowlist** | Security | Mode and rules of the API IP allowlist; see `docs/architecture.md`. |
| **Guardrails** | Security | A judge model (a general LLM or VLM) and its policies. What the two groups share in each of the four scopes (input / output × cloud / on-prem): what of an input the judge reads, and stream handling (judged as it comes every N chunks and cut, judged at the end, or held). Then a block per group, **DLP** (the data) and **Conduct** (the behaviour): per scope its mode, fail open or closed and policy text, its categories with a rule per scope, and its block message. Whether the judge reads images and how many, whether it may think first and whether its reply is structured output; how the judge is asked; *Try a text or an image*. Saved in place; see `docs/architecture.md`. |
| **Audit Log** | Security | The newest 20 entries of `audit_log` (time in Asia/Taipei, who and from which address, method + route, status, a one-line summary of target and submitted fields) and **Download CSV (last 365 days)** (`GET /admin/api/export/audit-log.csv`). Every write under `/admin` and `/dashboard`, every full key shown and every export is recorded; secrets are redacted |

### Actions column

Each user / app row has these buttons, left to right:

| Button | Path | Rendered for | Behavior |
|---|---|---|---|
| **Azure** | `POST /admin/users/{id}/toggle-azure` | every row | Flips `can_use_azure` (purple when granted, ghost when not). In place |
| **AWS** | `POST /admin/users/{id}/toggle-bedrock` | every row | Flips `can_use_bedrock` (orange when granted, ghost when not). In place |
| **Waive** | `POST /admin/users/{id}/toggle-concurrency-waive` | non-admin rows | Flips `concurrency_waived` (green when waived). In place |
| **Disable / Enable** | `POST /admin/users/{id}/toggle-disable` | non-admin user rows, every app row | Flips `is_disabled` (warn-yellow "Enable" when disabled). The server refuses self-disable. Full POST → redirect |
| **Delete** | `POST /admin/users/{id}/delete` | non-admin user rows, every app row | Deletes the user and the rows referencing it (ownerships, anomalies, leases); usage is kept for billing / audit; cannot delete self. Full POST → redirect |

Every Actions button asks for confirmation first. The in-place toggles (Azure, AWS, Waive) listen in the bubble phase, after the form's own `onsubmit` confirm, so Cancel sends nothing; on OK they POST with `Accept: application/json`, get the new flag back as JSON and repaint only that button; without that header the endpoints answer with the classic 303 → `/admin`.

### Other Actions

| Action | Path | Description |
|---|---|---|
| Update Daily Limit | `POST /admin/users/{id}/limit` | Change user's daily spend limit (finite, ≥ 0; 0 is a $0 budget) |
| Update Cloud $ | `POST /admin/users/{id}/cloud-limit` | User's own Azure + AWS daily cap. Shown for users with Azure or AWS access and for admins; the placeholder shows the default; empty clears it back to the default, 0 refuses cloud |
| Set Owners | `POST /admin/users/{id}/owner` | Apps table: replace the app's owners (comma-separated usernames) |
| View API Key | `GET /admin/users/{id}/api-key` | Listings carry masked keys only; the modal fetches the full key per account (recorded in the audit log) |
| Regenerate Key | `POST /admin/users/{id}/refresh-key` | Regenerate any user's API key (from the key modal) |
| Ack / Resolve anomaly | `POST /admin/api/anomalies/{id}/ack` · `/resolve` | From the Needs attention panel |

> Limit and Cloud $ saves are submitted with `fetch` and flash the input green / red instead of reloading. The Cloud Budget Fallback checkbox posts an explicit `enabled=on|off` (a disabled control would be dropped from `FormData`). Actions that do reload (Disable, Delete, search, pagination, form POSTs) restore the scroll position and the Users / Apps sub-toggle from `sessionStorage`, and the active tab via `gwTabs`' `sessionStorage` fallback, since every POST redirects to plain `/admin`.

The same router also serves JSON endpoints that the page does not use: `GET` / `POST /admin/users`, `PATCH /admin/users/{id}`, `GET /admin/api/anomalies`.

---

## `/admin/models` — Model Config

**File**: `admin_models.html` ← `admin/model_config.py`
**Permission**: JWT scope includes `admin`

Master–detail editor over `GET` / `PUT /admin/api/config`, rendered beside the same `_admin_tabs.html` side navigation (Overview / Users / Clients / Security / Limits / Settings link back to `/admin#<tab>`; Models is active). It is a separate page on purpose: its URL hash is the selection, and its unsaved-changes guard must fire on navigation.

### Page Sections

| Section | Description |
|---|---|
| **Model list** (left) | Searchable (alias, real model / deployment / model ID, display name). Groups: On-prem (vLLM) by type, Azure OpenAI, AWS Bedrock, each with a count and **+ Add**. Badges: `vlm` (cloud), `think` (`is_reasoning`), `429→<alias>` (rate-limit fallback), `hidden`. Amber dot = edited since last save; red dot = missing required fields. A **Fallbacks & pricing** entry sits on top |
| **Model editor** (right) | Header with backend, type, served path and "used as fallback by …"; **Duplicate** / **Rename** / **Delete**. Sections: **Connection** (type + vLLM `real_model` / `base_url` / `api_key`; Azure `endpoint` / `deployment` / `api_key`; Bedrock `model_id` / `region` / `api_key` / `endpoint` / IAM key pair, secrets masked with Show), **Routing & visibility** (listed in `/v1/models` ↔ `hidden`; vLLM and Bedrock (Claude only) `native_messages`; cloud `rate_limit_fallback` with the resolved chain, up to 3 hops), **Pricing overrides** (input / output / cached input $/1M; blank = type default), **Reasoning** (`is_reasoning`, accepted `reasoning_efforts`, `reasoning_effort_map` for unaccepted levels: map or strip), **Metadata** (`display_name`, `context_window`, `max_output_tokens`, `supports_tools` / `vision` / `prompt_caching`) |
| **Fallbacks & pricing** | Per-type fallback dropdowns for vLLM, Azure and Bedrock (`fallback`, `azure_fallback`, `bedrock_fallback`; blank = auto) and the type pricing table (Default + each type, input / output $/1M) |
| **Unsaved-changes bar** | Sticky bar with Discard / Save while the config differs from the last loaded snapshot |

### Behavior

- Selection lives in the URL hash (`#vllm/<alias>`, `#azure/<alias>`, `#bedrock/<alias>`, `#settings`), so a reload stays put.
- Saved secrets (`api_key`, Bedrock `aws_secret_access_key`) never reach the page: `GET /admin/api/config` sends a `<stored:…>` reference, shown as an empty box with the placeholder *saved — type to replace* and no Show button. Untouched, the reference stays in `config` and the server keeps the stored value on save (rename and duplicate included); typing replaces it.
- Every input writes straight into the page's `config` object through `setField` (`data-kind` / `data-alias` / `data-field` / `data-t` coercion; blank optional fields delete their key). There is no DOM re-collection at save time — only the selected model's form is in the DOM.
- Dirty tracking compares `JSON.stringify(config)` with the last saved snapshot; Ctrl/Cmd+S saves, `beforeunload` warns.
- Add / Duplicate / Rename share one dialog that enforces alias uniqueness across all three backends. Rename and Delete repoint or clear type fallbacks and `rate_limit_fallback` references.

### Available Actions

| Action | Path | Description |
|---|---|---|
| Add Model | Button → dialog | Pick backend, type and alias; creates an empty entry to fill in |
| Duplicate / Rename / Delete | Editor header | Copy all settings into a new alias (default `<alias>-copy`) / rename / delete (takes effect on save) |
| Set Fallback | Fallbacks & pricing | Per-type fallback model for each backend |
| Edit Pricing | Fallbacks & pricing / model editor | Type pricing table, or per-model overrides |
| Save | `PUT /admin/api/config` | Refused client-side while any model is missing a required field; the server validates (including cross-backend alias collisions) before writing `config.toml`, then reloads |
| Discard | Button | Revert to the last loaded config |

---

## `/setup` — Claude Code Installer Page

**File**: `setup.html` ← `web_ui.py`
**Permission**: JWT scope includes `read` or `admin` (SSO-protected; nginx does not bypass oauth2-proxy for `/setup`)

Single-purpose page that walks the user through installing the Claude Code CLI: (1) download the personalized installer (`GET /dashboard/install-claude-code.bat`, which inlines the requesting user's API key; when `setup/install-claude-code.bat` is missing on the server the page asks the user to contact the operator instead), (2) run it, (3) a `~/.claude/settings.json` reference with the supported `env` keys grouped by topic. A collapsed Troubleshooting section follows. When the admin has set `install_guide_url` (Admin → Settings → Site Links), a highlighted "Step-by-step Install Guide" card is rendered above the steps.

The former CA-certificate tab (and its `/setup/files/<name>` download route) was removed — the gateway no longer ships a cert installer.

---

## `disabled.html` — Account Disabled Page

**File**: `disabled.html` ← rendered by the global `AccountDisabledError` handler in `app/main.py`

Standalone styled error page (no `base.html` chrome) returned with HTTP 403 when a disabled user opens any browser-bound route. The handler discriminates by the `Accept` header:

- `Accept` contains `text/html` → this page (Account Disabled headline + explanation + Sign Out button → `/oauth2/sign_out`)
- Otherwise → JSON 403 `{"detail": "Account disabled. Contact your administrator."}` (for SDKs and curl)

Admins are exempt from the disable check at auth time, so this page never blocks an admin from logging in to fix the situation.

---

## Shared Components

### `base.html` — Base Layout

Shared framework for all pages:

- **Navbar** — Logo (App title initial) + App title (→ `/dashboard`), Setup link, Admin link (shown for admin scope), display name + org_code badge, Logout button
- **Footer** — Copyright + year + App title
- **Support Bot button** — floating bottom-right link, rendered only when `support_bot_url` is set (Admin → Site Links); read through the `get_site_links` template global
- **`gwTabs(barId, storageKey)`** — page tabs: buttons `data-tab="x"` in the bar, panels `data-panel="x"` (several panels may share a name). Active tab comes from the URL hash, else `sessionStorage[storageKey]` (form POSTs redirect to a URL without the hash), else the first tab. Fires a `resize` event after each switch so charts in a hidden tab get sized
- **Tooltips** — any element with `gw-tip` + `data-tip` (`gw-tip-wide` for long text)
- **Assets** — Tailwind CSS, Chart.js, Roboto + Roboto Mono fonts, all under `app/static/` and linked with `static_url(...)`. Nothing loads from a CDN. After adding a class to a template run `bash scripts/build_css.sh` and commit the stylesheet ([docs/frontend-build.md](../../docs/frontend-build.md))

### `_admin_tabs.html` — Admin Side Navigation

The quick search, then the tabs, Models and Guide, and *My dashboard*; it folds to its icons (`gwSideNav`, `localStorage` `gw-side`). Included by `admin.html` (`on_admin_page = true`: Overview / Users / Clients / Security / Limits / Settings are `data-tab` buttons) and `admin_models.html` (`on_admin_page = false`: they are links to `/admin#<tab>`). After them come two links to pages of their own: **Models** (`/admin/models`) and **Guide** (`/admin/guide`, which sets `admin_section = 'guide'` so its own tab is the active one).

### Partials

| File | Used by | What it is |
|---|---|---|
| `_client_notices.html` | `dashboard.html` | The *Action needed* panel. Change the notices here, not in `dashboard.html` |
| `_admin_user_table.html` | `admin.html`; alone from `GET /admin/user-table` | The Users / Apps tables with one row macro: change a column here, not in two copies |
| `_admin_macros.html` | `admin.html`, `_admin_user_table.html` | Jinja macros shared by the admin page and its partials |

### Auth Flow

```
Browser → Nginx → auth_request /oauth2/auth → oauth2-proxy validates cookie
                                ↓ pass
                  Nginx injects Authorization: Bearer <JWT>
                                ↓
                  FastAPI → get_web_user() decodes JWT
                                ↓
                  Page access determined by scopes
```

| Scope | Accessible Pages |
|---|---|
| `read` | `/`, `/dashboard`, `/setup` |
| `admin` | `/`, `/dashboard`, `/setup`, `/admin`, `/admin/models` |

### Logout

Logout button points to `/oauth2/sign_out` — oauth2-proxy clears the session cookie and redirects to login page.
