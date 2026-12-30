# Routers — API Endpoints and Page Routes

[中文版](README.zh-TW.md)

Defines FastAPI routes: the unified `/v1/*` public API, the Azure-only `/azure/v1/*` API, the Bedrock-only `/aws/v1/*` API, Web UI pages, Admin management, and the unauthenticated health probes.

## Module Overview

```mermaid
graph LR
    Client["Client App<br/>(SDK / curl)"] -->|Bearer API key| v1_api
    Client -->|Bearer API key| account_api
    Client -->|Bearer API key| azure_api
    Client -->|Bearer API key| aws_api
    Browser["Browser"] -->|JWT via oauth2-proxy| web_ui
    Browser -->|JWT via oauth2-proxy| dashboard
    Browser -->|JWT via oauth2-proxy| admin

    subgraph routers
        v1_api["v1_api.py<br/>/v1/* model API<br/>(unified: vLLM default + Azure / Bedrock dispatch)"]
        account_api["account_api.py<br/>/v1/me • /v1/status • /v1/usage ...<br/>(account endpoints: no model, never billed)"]
        azure_api["azure_api.py<br/>/azure/v1/*<br/>(Azure-only)"]
        aws_api["aws_api.py<br/>/aws/v1/*<br/>(Bedrock-only)"]
        web_ui["web_ui.py<br/>/ • /setup"]
        dashboard["dashboard/<br/>/dashboard • /dashboard/api/*"]
        health_api["health_api.py<br/>/healthz • /readyz • /v1/version<br/>(no auth)"]
        auth_api["auth_api.py<br/>POST /auth/api-key<br/>(Keycloak token → API key)"]
        admin["admin/<br/>/admin"]
    end

    v1_api -->|default| vllm_proxy["services/vllm_proxy.py"]
    v1_api -->|alias ∈ AZURE_MODELS + can_use_azure| azure_proxy["services/azure_proxy.py"]
    v1_api -->|alias ∈ BEDROCK_MODELS + can_use_bedrock| bedrock_proxy["services/bedrock_proxy.py"]
    azure_api --> azure_proxy
    aws_api --> bedrock_proxy
    dashboard --> dashboard_view["services/dashboard_view.py"]
    account_api --> account_view["services/account_view.py"]
    dashboard --> account_view
    web_ui --> dashboard_view
    dashboard_view --> stats["services/stats.py"]
    admin --> stats
    admin --> config["core/config.py"]
```

---

## `v1_api.py` — The Model API: Unified `/v1/*` Inference (OpenAI- and Anthropic-compatible)

**Auth**: `deps.get_current_user` (API key + daily limit check). `chat/completions`, `responses` and `messages` use `limited_v1_user` (same check plus a concurrency slot); `/v1/me` is an account endpoint (below) and uses `deps.get_account_user` (no daily-limit 429).

`v1_api.py` is the model API, the main public entry: every route here calls a model (or lists them for a client's picker). The account endpoints, which share the `/v1` prefix, are in `account_api.py` (next section).

It serves the vLLM backend by default, and dispatches to a cloud backend when the requested `model` alias is configured there and the caller may use it (the account's `can_use_azure` / `can_use_bedrock` flag):

- **Azure**: alias under `[azure_models.*]` + `can_use_azure` → chat / responses / messages / count_tokens.
- **Bedrock**: alias under `[bedrock_models.*]` + `can_use_bedrock` → chat / messages / count_tokens.

One base URL surfaces every backend to clients like Claude Code's model picker. Routes are also exposed without the `/v1` prefix to accommodate clients (Roo Code, Cline, Cursor, Anthropic SDK) whose base URL omits it.

### Endpoints

| Method | Path(s) | Description | Proxy Method | Allowed Types |
|---|---|---|---|---|
| `GET` | `/v1/models`, `/models` | List models (LLM/VLM only, `hidden` entries left out). Azure aliases merged in for users with `can_use_azure`, Bedrock aliases for `can_use_bedrock` | Direct response | `llm`, `vlm` |
| `POST` | `/v1/chat/completions`, `/chat/completions` | Chat completion generation | `vllm_forward_chat_completions` (vLLM) / `azure_forward_chat_completions` (Azure) / `bedrock_forward_chat_completions` (Bedrock) | `llm`, `vlm` |
| `POST` | `/v1/responses`, `/responses` | Responses API (no Bedrock dispatch: a Bedrock alias falls back to vLLM) | `vllm_forward_responses` (vLLM) / `azure_forward_responses` (Azure) | `llm`, `vlm` |
| `POST` | `/v1/embeddings`, `/embeddings` | Text embeddings | `vllm_forward_simple_request` | `embedding`, `vision_embedding` |
| `POST` | `/v1/rerank`, `/rerank` | Document reranking | `vllm_forward_simple_request` | `reranker`, `vision_reranker` |
| `POST` | `/v1/score`, `/score` | Relevance scoring | `vllm_forward_simple_request` | `reranker`, `vision_reranker` |
| `POST` | `/v1/systemone`, `/systemone` | System One typed decisions (TypeSafe's wire format; the path the TypeSafe Python SDK calls). `model` optional — absent means the systemone default. On-prem only | `vllm_forward_systemone` | `systemone` |
| `POST` | `/v1/messages`, `/messages` | Anthropic Messages (translates to OpenAI; streams `reasoning_content` as `thinking` blocks; emits SSE `ping` every 10 s of downstream silence) | `vllm_forward_messages` (vLLM) / `azure_forward_messages` (Azure) / `bedrock_forward_messages` (Bedrock) | `llm`, `vlm` |
| `POST` | `/v1/messages/count_tokens`, `/messages/count_tokens` | Anthropic token counting (forwards to vLLM `/tokenize`, falls back to chars/4; Azure and Bedrock paths use a chars/4 estimate). Not billed | `vllm_forward_count_tokens` (vLLM) / `azure_forward_count_tokens` (Azure) / `bedrock_forward_count_tokens` (Bedrock) | `llm`, `vlm` |
| `POST` | `/v1/tokenize`, `/tokenize` | vLLM-native pass-through tokenize (no cloud path — neither Azure nor Bedrock has a tokenize endpoint) | `vllm_forward_tokenize` | `llm`, `vlm` |
| `POST` | `/v1/chat/completions/render`, `/chat/completions/render` | vLLM-native pass-through render — chat template applied, nothing generated (debug aid; on-prem vLLM only, no Azure/Bedrock path). The only route carrying a documented request body in `/docs`, declared via `openapi_extra` so nothing is validated away. `decoded_prompt` (detokenized text) is added by default; `?decode=false` for a pure pass-through. Not billed and not sent to Langfuse | `vllm_forward_render` | `llm`, `vlm` |

### Dispatch logic

Helpers `_peek_model_alias` + `_route_to_azure` + `_route_to_bedrock` determine routing:

```
alias in AZURE_MODELS   AND can_use_azure   → Azure path   (chat, responses, messages, count_tokens)
alias in BEDROCK_MODELS AND can_use_bedrock → Bedrock path (chat, messages, count_tokens)
alias in AZURE_MODELS / BEDROCK_MODELS, no permission     → vLLM path (silent fallback via _resolve_model)
anything else                                             → vLLM path
```

`/v1/responses` has no Bedrock dispatch (Converse has no Responses-style API), so a Bedrock alias posted there falls back to vLLM.

A cloud-bound request (count_tokens included) then passes `_cloud_budget_gate` (the daily cloud cap, Azure + Bedrock together). Exhausted → 429 by default; with `[app].cloud_budget_fallback = true` (admin panel → Cloud Budget Fallback) the request drops through to the vLLM path instead and the response carries `X-Budget-Fallback`. The overall daily limit is still enforced at auth, so a user with no budget left anywhere gets the usual 429 either way; `/azure/v1/*` and `/aws/v1/*` never fall back.

**Concurrency limit**: `chat_completions`, `responses` and `messages` (and their `/azure/v1/*` / `/aws/v1/*` counterparts) authenticate through `v1_api.limited_v1_user` / `deps.limited_azure_access` / `deps.limited_bedrock_access` instead of the plain auth dependencies. Those hold a row in `concurrency_leases` until the response — stream included — has been sent, and 429 an account already at `[app].concurrency_limit` in-flight requests when the mode is `enforce` (admin panel → Concurrency Limit; waived accounts exempt). `count_tokens`, `tokenize`, `render`, `models`, embeddings, rerank and systemone are not counted. See `app/services/concurrency.py`.

The "cloud alias from a user without the flag → vLLM fallback" branch matches the gateway's longstanding liberal alias handling. Cloud-backend existence is hidden via the per-user `/v1/models` filter rather than a 404 at request time. `MODEL_ROUTING`, `AZURE_MODELS` and `BEDROCK_MODELS` must not share alias names — `_build_config` raises `ValueError` at startup if they do, and `PUT /admin/api/config` rejects a collision before writing.

### Proxy Methods

| Method | Streaming | Use Case | Features |
|---|---|---|---|
| `vllm_forward_chat_completions` | stream + non-stream | Chat Completions | SSE parsing, auto-injects `stream_options.include_usage` |
| `vllm_forward_simple_request` | non-stream only | Embeddings, Rerank, Score | 120s timeout, handles reranker total_tokens reporting |
| `vllm_forward_responses` | stream + non-stream | Responses API | Raw pass-through, only replaces model field |
| `vllm_forward_messages` | stream + non-stream | Anthropic Messages | Anthropic→OpenAI request, OpenAI→Anthropic response (uses `services/anthropic_adapter.py`) |
| `vllm_forward_count_tokens` | non-stream | `count_tokens` | Forwards to vLLM `/tokenize`; falls back to chars/4 if downstream tokenizer unavailable; not billed |
| `vllm_forward_tokenize` | non-stream | `/tokenize` | vLLM-native pass-through; not billed |
| `vllm_forward_systemone` | non-stream | `/systemone` | Body forwarded verbatim to `{server root}/v1/systemone`, `base_url` with or without `/v1` (only `model` rewritten; the response's `model` set to the alias); billed on `input_tokens + cached_tokens` (decider reports its cached schema prefix beside `input_tokens`); Phase 2 captures `{state, questions}` → `answers` |
| `vllm_forward_render` | non-stream | `/chat/completions/render` | vLLM-native pass-through; applies the same reasoning-dialect alignment as chat completions, swaps the alias back onto the echoed `model`; adds `decoded_prompt` via the same server's `/detokenize` by default (best-effort — failures land in `decode_error`; `?decode=false` opts out); not billed, not observed |

### Common Behavior

All vLLM proxy methods share `_resolve_model()` for health-aware routing:

```
1. Exact match + server alive → use directly
2. Server DOWN → use configured fallback of same type
3. No match found → use any alive server of same type
4. No alive servers → best-effort try any server of compatible type
```

When fallback occurs, the response includes an `X-Model-Fallback` header explaining the reason.

---

## `account_api.py` — Account Endpoints

**Auth**: `deps.get_account_user`: the account's API key (checked like `get_current_user`, IP allowlist included, but **without** the daily-limit check, so they answer once the budget is spent), or the person's SSO sign-in (a browser; the web UI's token check and rules, a write refused cross-site, no IP allowlist). The answer is about the account the credential belongs to: `X-On-Behalf-Of` is for model requests and is refused here (403), and a service account reads its own account. Both get the same answer, with two exceptions only a sign-in is told: `is_admin` (true or false by the token's scope; absent by key), and in `/v1/service-accounts` who each account sent requests for (`sent_for`, with `top_users`). Neither is ever given a key in full: `/v1/me` has the caller's key masked, `/v1/service-accounts` each account's.

What an account reads and reports about itself, as JSON, for a program that is not a browser (a terminal tool, a status line). These share the `/v1` prefix with the model API in `v1_api.py` and nothing else: they call no model, are never billed and take no concurrency slot. The five reads (`me`, `status`, `usage`, `service-accounts`, `notices`) have their body built in `app/services/account_view.py`, which the dashboard's `/dashboard/api/*` calls too. Additive changes only, never a `null`.

| Method | Path(s) | Description |
|---|---|---|
| `GET` | `/v1/me`, `/me` | Caller's access (on-prem / Azure / AWS) and today's budget per backend. Auth skips the daily-limit 429 so it answers when the budget is spent |
| `GET` | `/v1/status` | The models the caller can see with `state` (`up` / `down` on-prem, `unchecked` cloud), load and billed prices, the prompt-cache read / write prices where set and the reasoning-effort levels a model declares (`model_catalog.visible_models` → `model_extras`). Unmetered auth; no DB read |
| `GET` | `/v1/usage` | The caller's usage per local day (`?days=`, 1 to 90, default 7), and today and this month by model, through `usage_rollup.aggregate`; `month.rank` is its place this month among the people with usage (its own place only). Unmetered auth; plain `def` |
| `GET` | `/v1/service-accounts` | The service accounts the caller owns with their daily limit and this month's usage, in total and per model (`stats.get_owned_apps_summary`), never their keys. Unmetered auth; plain `def` |
| `GET` | `/v1/notices` | The caller's open client-rule notices and their patches as `{set, unset}` (`client_rules.notices_for` / `combined_for`). Unmetered auth; plain `def` |
| `POST` | `/v1/notices/resolved` | *I've applied it* by API key: resolves the caller's open notices, all or the `ids` named, through the dashboard's `client_rules.resolve` / `resolve_all` (`deps.resolve_client_notices`). The one account write a key has; in the audit log (`audit._AUDITED_KEY_ROUTES`). Unmetered auth; plain `def` |
| `POST` | `/v1/events` | What a setup tool did on the caller's machine: installed / updated / uninstalled / settings applied, for which component (`kind`, `client`), version, OS and hostname (`client_events.clean` → `deps.record_client_event`). Telemetry for the admin's *Client installs* card; 300 an hour per account. Unmetered auth; plain `def` |
| `GET` | `/v1/settings` | The client settings a tool can offer the caller when it sets a client up: per variable a description, a `default` and its `options`, by tier (the account's cloud access), from the admin's `client_settings.json` (`client_settings.fields_for`). Read-only; unmetered auth; no DB read |

---

## `azure_api.py` — Azure OpenAI Compatibility

**Auth**: `deps.require_azure_access` (wraps `get_current_user`, additionally checks `user.can_use_azure` and the daily cloud cap) — same gateway API key + daily limit as `/v1/*`, plus a per-user Azure access flag. `chat/completions`, `responses` and `messages` go through `deps.limited_azure_access` (same checks plus a concurrency slot).

Same client API key, same usage logging, same observability as the `/v1/*` path. Only the downstream URL/header conventions differ — handled by `services/azure_proxy.py`. Azure deployments are configured under `[azure_models.<alias>]` in `config.toml`. Users without `can_use_azure` (and not admin) get 403 with `"Azure access not granted. Contact your administrator."`; an exhausted cloud cap is a 429 (no on-prem fallback on this prefix).

### Endpoints

| Method | Path | Description | Proxy Method |
|---|---|---|---|
| `GET` | `/azure/v1/models`, `/azure/models` | List configured Azure deployments, `hidden` entries left out (always Azure-only, regardless of `/v1/models` filter) | Direct response |
| `POST` | `/azure/v1/chat/completions`, `/azure/chat/completions` | Chat completion via Azure deployment | `azure_forward_chat_completions` |
| `POST` | `/azure/v1/responses`, `/azure/responses` | Pure pass-through to Azure's Responses API (only mutates `body.model`) | `azure_forward_responses` |
| `POST` | `/azure/v1/messages`, `/azure/messages` | Anthropic Messages → Azure (shared `anthropic_adapter`; same `thinking`-block translation and 10 s SSE `ping` heartbeat as the vLLM path) | `azure_forward_messages` |
| `POST` | `/azure/v1/messages/count_tokens`, `/azure/messages/count_tokens` | Token counting (chars/4 estimate; Azure has no tokenize endpoint). Not billed | `azure_forward_count_tokens` |

There is intentionally **no** `/azure/v1/embeddings` — the Responses API doesn't cover embeddings; configure embedding models on a vLLM backend instead.

### Azure-specific behavior

- Every LLM/VLM call goes to the v1 Responses API: `{endpoint}/openai/v1/responses` (no `api-version`). Chat and Anthropic requests are translated to Responses (`services/responses_adapter.py`) and the answer translated back
- Header: `api-key: <key>` (not `Authorization: Bearer`)
- Body's `model` field is set to the Azure deployment name
- `_resolve_azure` instead of `_resolve_model`: exact alias → `[azure_fallback]` of the same type → first compatible entry (`X-Model-Fallback` on fallback). No health check
- Sampling knobs are stripped on chat/messages, not on the `/azure/v1/responses` pass-through
- `_calc_cost` is decoupled — `azure_proxy` looks up `AZURE_MODELS` and passes the route dict to `_log_usage(route=...)`

---

## `aws_api.py` — AWS Bedrock Compatibility

**Auth**: `deps.require_bedrock_access` (wraps `get_current_user`, additionally checks `user.can_use_bedrock` and the daily cloud cap). `chat/completions` and `messages` go through `deps.limited_bedrock_access` (same checks plus a concurrency slot).

Naming split: the URL prefix is **`/aws`**, but config, flags and the backend tag all say **`bedrock`** (`[bedrock_models.<alias>]`, `can_use_bedrock`, `usage_logs.backend = "bedrock"`). Users without `can_use_bedrock` (and not admin) get 403 with `"Bedrock access not granted. Contact your administrator."`; an exhausted cloud cap is a 429 (no on-prem fallback on this prefix). Downstream handling lives in `services/bedrock_proxy.py`.

### Endpoints

| Method | Path | Description | Proxy Method |
|---|---|---|---|
| `GET` | `/aws/v1/models`, `/aws/models` | List configured Bedrock models, `hidden` entries left out (always Bedrock-only) | Direct response |
| `POST` | `/aws/v1/chat/completions`, `/aws/chat/completions` | OpenAI chat completion, translated to Converse | `bedrock_forward_chat_completions` |
| `POST` | `/aws/v1/messages`, `/aws/messages` | Anthropic Messages → Converse (shared `anthropic_adapter` + `converse_adapter`) | `bedrock_forward_messages` |
| `POST` | `/aws/v1/messages/count_tokens`, `/aws/messages/count_tokens` | Token counting (chars/4 estimate; Bedrock has no tokenize endpoint). Not billed | `bedrock_forward_count_tokens` |

There is intentionally **no** `/aws/v1/embeddings` and **no** `/aws/v1/responses` — Converse covers neither.

### Bedrock-specific behavior

- Every call goes to the Converse API: `https://bedrock-runtime.{region}.amazonaws.com/model/{model_id}/converse` (or `/converse-stream`); a per-entry `endpoint` overrides the host
- Auth: IAM keys, SigV4-signed per request (`services/aws_sigv4.py`), or a long-term Bedrock API key sent as `Authorization: Bearer`. The region and IAM pair can be shared by every entry via `.env` (`BEDROCK_REGION`, `BEDROCK_AWS_*`); an entry's own value wins
- Streams are binary AWS event-stream frames (`services/aws_eventstream.py`), not SSE; the proxy re-emits them as the client's SSE shape with the same 10 s `ping` heartbeat
- `_resolve_bedrock`: exact alias → `[bedrock_fallback]` of the same type → first compatible entry (`X-Model-Fallback` on fallback). No health check

---

## `dashboard/` and `web_ui.py` — User Dashboard and the Other Pages

**Auth**: `auth.get_web_user` (JWT scope must include `read` or `admin`). Its POSTs are refused cross-site (403, `CrossSiteRequestGuard`) and recorded in `audit_log` (`AuditMiddleware`).

The dashboard is a package of its own, `app/routers/dashboard/`, being separated into a frontend of its own, backend first. Its data is put together in `app/services/dashboard_view.py`; the modules authenticate and answer. `web_ui.py` keeps `/` (a redirect to the dashboard) and the Setup page.

### Pages (`dashboard/page.py`, `web_ui.py`)

| Method | Path | Description |
|---|---|---|
| `GET` | `/` | Redirects to `/dashboard`, whose *How to use* section is the API guide (`web_ui.py`) |
| `GET` | `/dashboard` | Dashboard page: today's budget, usage stats, trend charts, cost by model, server status, and for owners the *Service accounts* tab. After *I've applied it* or *I've switched* its script loads the page again: no route serves a part of it |
| `GET` | `/setup` | Claude Code installer page (Windows). 404, like the installer download, with `SETUP_PAGE_ENABLED=false` (`web_ui.py`) |

### What only a signed-in person may call (`dashboard/api.py`)

The dashboard's data is not here: a frontend of its own reads the account endpoints (`GET /v1/me`, `/v1/status`, `/v1/usage`, `/v1/service-accounts`, `/v1/notices`), which take the person's SSO sign-in as well as an API key and show a signed-in person a little more (see *Account endpoints* above). What stays under `/dashboard/api` is what an API key must never be able to do. Additive changes only, never a `null`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/dashboard/api/api-key` | The caller's own key, in full. Never cached, in the audit log |
| `GET` | `/dashboard/api/service-accounts/{app_id}/api-key` | An owned service account's key, in full: an owner in its department, else 403. Never cached, in the audit log |
| `GET` | `/dashboard/api/model-breakdown` | Cost by Model card data as the page draws it (`?period=month` default, or `day`; else 400). Backs the page's Month/Today toggle and refresh button |

### Actions and downloads (`dashboard/actions.py`)

JSON for a caller that sends `Accept: application/json`; a plain form submit is redirected to `/dashboard`.

| Method | Path | Description |
|---|---|---|
| `POST` | `/dashboard/refresh-key` | Regenerate own API key (`schema.issue_api_key`: 256-bit key, resets its issue / last-use dates), returns JSON `{ok, api_key}` |
| `POST` | `/dashboard/app/{app_id}/refresh-key` | Regenerate owned service account's API key (an owner in its department, else 403) |
| `POST` | `/dashboard/client-rules/{rule_id}/resolved` | *I've applied it*: hide this notice for at least two weeks; it returns only if the gateway still sees the problem after that |
| `POST` | `/dashboard/client-rules/all/resolved` | *I've applied everything*: the same for every open notice |
| `POST` | `/dashboard/model-changes/{change_id}/applied` | *I've switched*: folds the change and stops its mail. The change by its number or as the API shows it (`MC3`) |
| `GET` | `/dashboard/client-rules/all/patch.{bat,sh}` | The account's one settings patch: everything it has open, merged (`client_rules.combined_for`). There is no download per check. 404 when there is nothing to apply (a browser is sent to `/dashboard`) |
| `GET` | `/dashboard/model-changes/patch.{bat,sh}` | The account's model-change script: renames only |
| `GET` | `/dashboard/api-key/patch.{bat,sh}` | The caller's own key as a settings patch: sets `ANTHROPIC_AUTH_TOKEN`, removes `ANTHROPIC_API_KEY` (`client_patch.key_env`). What to run after regenerating the key. In the audit log |
| `GET` | `/dashboard/auto-mode-review/hook.{bat,sh}` | A script that adds the auto mode review's hook to Claude Code; holds no key. 404 while the review is off |
| `POST` | `/dashboard/auto-mode-review/dismissed` | *I don't use auto mode*: the dashboard stops asking the account to add that hook. 404 while the review is off |
| `GET` | `/dashboard/install-claude-code.bat` | Windows Claude Code installer download, `setup/install-claude-code.bat` with `__USER_API_KEY__` replaced by the caller's key and line endings normalized to CRLF; while the auto mode review is on it also adds the review's hook (404 when the template is absent) |

### Dashboard Data Sources

| Section | Data Function | Description |
|---|---|---|
| Budget / Today | `get_user_daily_summary()` + `effective_cloud_limit()` | Today's requests, cost per backend, daily limit and cloud cap usage |
| Stats Cards | `get_user_monthly_summary()` | Current month requests, cost, tokens |
| Usage Trend | `get_daily_trends()` | Daily requests/cost for last 30 days |
| Cost by Model | `get_model_breakdown()` via `dashboard_view.model_breakdown()` | Per-model cost grouped by backend; cloud backends the user may not use are left out, except peak-overflow rows, which are marked `overflow` (`model_catalog.visible_usage_rows`) |
| Service accounts tab | `get_owned_apps_summary()` via `dashboard_view.owned_service_accounts()` | Owned service accounts: key, daily limit, this month's totals and usage per model with each model's share |
| System Status | `MODEL_ROUTING` + `is_alive()` | Server health grouped by type; Azure / Bedrock model lists only for users with access |

---

## `admin/` — Admin Panel + Admin API

The package is one router (`common.py`: the `/admin` prefix, the admin scope, the template environment and the helpers several tabs share). `page.py` renders `GET /admin`; the routes are in one module per tab of that page, `overview.py`, `users.py`, `clients.py`, `security.py`, `settings.py`, and `model_config.py` for the Models page. A module registers its routes when the package imports it (`__init__.py`).

**Auth**: Router-level `Security(get_web_user, scopes=["admin"])` — all `/admin/*` endpoints (including REST API) use JWT auth

Every POST / PUT / PATCH / DELETE here, every full API key shown and every export is recorded in `audit_log` by `AuditMiddleware` (`app/services/audit.py`), whatever the outcome. Cross-site writes are refused (403) by `CrossSiteRequestGuard`.

Limits are validated by `_limit_usd`: a finite number ≥ 0, where `0` is a $0 budget (never "unlimited"). Form endpoints redirect (303) back to `/admin`; those marked JSON reply with JSON when sent `Accept: application/json` (in-place toggles).

### Web UI Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/admin` | Admin home: usage summary, DAU trends, department usage, leaderboards, user management. Supports pagination (`?limit=15&offset=0&app_limit=15&app_offset=0`) and server-side search (`?q=keyword`, ILIKE on username/display_name/org_code) |
| `POST` | `/admin/users/create` | Create a service account (form `username`, `daily_limit_usd`, `owner_usernames` comma-separated). The name is kept as typed (no `app_` prefix is added); 400 unless it is letters, digits, `.` `_` `-` starting with a letter or digit. Each owner must be an existing person (400 otherwise, and nothing is created). Created concurrency-waived. JSON reply with `Accept: application/json` |
| `GET` | `/admin/api/owner-search?q=` | For the owner picker: up to 8 people (never a service account) whose username, display name or org code contains `q`, names starting with it first |
| `POST` | `/admin/users/{id}/owner` | Replace a service account's owners (form `owner_usernames`, comma-separated). 400, changing nothing, on an unknown name, an owner that is a service account, or a target that is a person's account. Returns `{ok, owners}` |
| `POST` | `/admin/users/{id}/limit` | Update user daily limit (form `new_limit`) |
| `POST` | `/admin/users/{id}/cloud-limit` | Set the user's own cloud cap (form `new_cloud_limit`; blank clears it so the user follows the default, `0` is a $0 cap) |
| `POST` | `/admin/users/{id}/delete` | Delete user after clearing every row referencing it (app owners, legacy `owner_id`, anomaly events, concurrency leases). Usage logs and the daily rollup are kept (billing / audit record); the id → account mapping is logged. Cannot delete self |
| `GET` | `/admin/users/{id}/api-key` | One account's full API key, JSON (listings only carry masked keys). Recorded in the audit log (who, whose key; never the key) |
| `POST` | `/admin/users/{id}/refresh-key` | Regenerate any user's API key, returns JSON |
| `POST` | `/admin/users/{id}/toggle-disable` | Flip the user's `is_disabled` flag. Refuses to disable yourself (400). Allows enabling yourself |
| `POST` | `/admin/users/{id}/toggle-azure` | Flip the user's `can_use_azure` flag (gates `/azure/v1/*` and Azure dispatch on `/v1/*`). JSON |
| `POST` | `/admin/users/{id}/toggle-bedrock` | Flip the user's `can_use_bedrock` flag (gates `/aws/v1/*` and Bedrock dispatch on `/v1/*`). JSON |
| `POST` | `/admin/users/{id}/toggle-concurrency-waive` | Flip the user's concurrency-limit exemption. JSON |
| `POST` | `/admin/default-limit` | Set the default daily limit (USD). Persists to `[app].default_daily_limit_usd` in `config.toml` and bulk-bumps any user with `0 < daily_limit_usd < new_floor` up to the floor (users at `daily_limit_usd = 0`, a deliberate $0 budget, are never modified) |
| `POST` | `/admin/cloud-limit` | Set the default cloud cap `[app].cloud_daily_limit_usd` (Azure + Bedrock per day) for users with cloud access and no cap of their own (form `new_cloud_limit`; blank removes the default, `0` is a $0 cap) |
| `POST` | `/admin/cloud-budget-fallback` | Form `enabled` (`on` / `off`) → `[app].cloud_budget_fallback`: serve `/v1/*` cloud requests over the cloud cap on-prem instead of 429. JSON |
| `POST` | `/admin/concurrency-limit` | Form `mode` (`off` / `monitor` / `enforce`) + `limit` (integer ≥ 1). JSON |
| `POST` | `/admin/site-links` | Form `support_bot_url`, `install_guide_url` → `[app]`; only `http(s)://` or site-relative URLs (else 400); empty hides the element |
| `GET` | `/admin/models` | Model config page (SPA, loads data via API) |

### Users panel, client rules, IP allowlist, Guardrails

Behavior is described in [docs/architecture.md](../../docs/architecture.md) (Admin Users tab, Client rules, API IP allowlist, Guardrails). Form endpoints reply with JSON when sent `Accept: application/json`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/admin/user-table` | One Users-tab panel (`kind=users\|apps`) as an HTML fragment (`_admin_user_table.html`), with the same `q` / `sort` / `status` / paging parameters as `/admin` |
| `POST` | `/admin/client-rules/{rule_id}` | Save a check's settings: on / off, action, wording, patch, mail. What it detects is code and not editable |
| `POST` | `/admin/client-rules/{rule_id}/reset` | Back to the defaults in code; recorded violations are kept |
| `POST` | `/admin/client-settings` | Save `client_settings.json` (form field `settings`, the JSON text): the fields `GET /v1/settings` offers. Validated first; an invalid text is a 400 and nothing is written |
| `POST` | `/admin/client-settings/check` | What a settings text (form field `settings`) would offer each tier, without saving it: the card's live view. Same validation; invalid is a 400. Writes nothing, not audited |
| `POST` | `/admin/client-settings/reset` | Remove `client_settings.json`: the shipped example is offered again |
| `POST` | `/admin/client-rules/{rule_id}/mail` | Queue a mail to the check's accounts (`only_unmailed=on\|off`); the first batch goes out after the reply, the mail job sends the rest |
| `POST` | `/admin/client-rules/mail-all` | Queue a mail to every account with anything open under any check |
| `POST` | `/admin/client-rules/{rule_id}/mail-test` | Send that check's mail as the form stands to one company address (`to`, `audience`) |
| `POST` | `/admin/client-rules/mail-test-all` | Send the combined mail (every check that is on, one merged patch) to one company address |
| `POST` | `/admin/client-rules/monthly-mail` | Turn the monthly reminder on or off (`[app].client_rules_monthly_mail`) |
| `GET` | `/admin/client-rules/mail-log` | One page of the mail log as JSON (`status=sent\|failed\|test`, `q`, `page`) |
| `GET` | `/admin/client-rules/{rule_id}/patch.{bat,sh}` | Preview the patch script one kind of account downloads (`?audience=local\|azure\|aws`) |
| `POST` | `/admin/ip-allowlist` | Save the allowlist mode (`off` / `monitor` / `enforce`) |
| `POST` | `/admin/ip-allowlist/rules` | Add a rule: address or CIDR, who (`usernames`, `org_codes`; both empty = everyone), optional start and end |
| `POST` | `/admin/ip-allowlist/rules/{rule_id}/who` | Change who a rule admits |
| `POST` | `/admin/ip-allowlist/rules/{rule_id}/end` | End a rule now |
| `POST` | `/admin/guardrails` | Save Guardrails' settings to `guardrails.toml` (the judge, what the four scopes share, the two groups DLP and Conduct, the categories); 400 while the file on disk cannot be read |
| `POST` | `/admin/guardrails/test` | Have the Guardrails judge read a sample text, and an image beside it for a VLM, under one scope, with the form's values (not audited: a read-only probe) |
| `POST` | `/admin/tool-review` | Save the auto mode review's settings (`[app].tool_review_*`) |
| `POST` | `/admin/tool-review/test` | Judge one shell command with the form's values (not audited: a read-only probe) |
| `POST` | `/admin/api/test-model` | Model Config's *Test connection*: `GET base_url/models` and check `real_model` is served (not audited) |

### Admin REST API (JWT auth, requires admin scope)

| Method | Path | Description |
|---|---|---|
| `GET` | `/admin/users` | List all users (masked `api_key`, `daily_limit_usd`, `cloud_daily_limit_usd`, `concurrency_waived`, `owner_ids`, `display_name`, `org_code`) |
| `POST` | `/admin/users` | Create user (JSON body: `username`, `daily_limit_usd`, `cloud_daily_limit_usd` — `null` follows the default, `is_service_account` — a JSON boolean, false when absent whatever the name (an `app_` prefix no longer makes a service account), `concurrency_waived` — a JSON boolean, defaulting to true for service accounts, `owner_ids`). 409 on a duplicate username; the reply carries the full `api_key`. `is_admin` in the body (here and on `PATCH`) is a 400: the stored flag is retired, the sign-in token's `admin` scope decides |
| `PATCH` | `/admin/users/{id}` | Update user (`daily_limit_usd`, `cloud_daily_limit_usd`, `owner_ids` — replaces the owner list, `concurrency_waived` — a JSON boolean) |
| `GET` | `/admin/api/anomalies` | Anomaly findings written by the gateway's hourly scan (`app/services/anomaly_scan.py`) (`?status=new` default, `acknowledged`, `resolved` or `all`; `?limit=50`, max 200) |
| `POST` | `/admin/api/anomalies/{id}/ack` | Mark a finding `acknowledged` |
| `POST` | `/admin/api/anomalies/{id}/resolve` | Mark a finding `resolved` |
| `GET` | `/admin/api/audit-log` | Audit trail, newest first (`?limit=100`, max 1000; `?before_id=` pages; `?actor=` filters) |

`POST` / `PATCH /admin/users` reject the retired per-backend fields `azure_daily_limit_usd` / `bedrock_daily_limit_usd` with 400: Azure and AWS share one cloud cap, `cloud_daily_limit_usd`.

### Usage Export (JWT auth, requires admin scope)

| Method | Path | Description |
|---|---|---|
| `GET` | `/admin/api/export/usage.xlsx` | Monthly usage report workbook (4 sheets) for `?from=YYYY-MM&to=YYYY-MM` (inclusive, at most 24 months) |
| `GET` | `/admin/api/export/user-backend-costs.csv` | One row per month × account (users and service accounts), cost split into vLLM / Azure / Bedrock columns; same `from` / `to` |
| `GET` | `/admin/api/export/users.csv` | All human users (no service accounts) with flags, daily limit, this month's cost/requests and last activity |
| `GET` | `/admin/api/export/access-review.xlsx` | Access review for a manager: every account (people and service accounts) with permissions, limits, key age and last use, owners and what to check; `?department=` for one department (404 when nobody is in it). No API key in it |
| `GET` | `/admin/api/export/audit-log.csv` | The audit trail of the last `?days=` days (default 365), newest first |

CSV exports start with a UTF-8 BOM so Excel opens CJK text correctly.

### Model Config API (JWT auth, requires admin scope)

| Method | Path | Description |
|---|---|---|
| `GET` | `/admin/api/config` | Get `config.toml` contents (`models`, `pricing`, `fallback`, `azure_models`, `azure_fallback`, `bedrock_models`, `bedrock_fallback`) plus `bedrock_shared` (`region`, `iam_credentials: bool` — never the secret). Set secrets (`api_key`, `aws_secret_access_key`) come back as `<stored:section/alias/field>` references, never values |
| `PUT` | `/admin/api/config` | Validate (alias uniqueness across backends, field types, reasoning-effort keys, `rate_limit_fallback` targets), save to `config.toml` and reload immediately. References are swapped back for the stored secrets first (400 if one points at nothing); the audit log records which fields changed, not their values |

---

## `auth_api.py` — Sign-in for Clients That Are Not a Browser

| Method | Path | Description | Auth |
|--------|------|-------------|------|
| `POST` | `/auth/api-key` | The API key of the account a Keycloak access token belongs to: `{object, username, api_key, legacy_key}`. The existing key, never a new one. Finds or auto-provisions the account like the web UI | Keycloak access token of the gateway's sign-in client, sent by the client itself (`read` or `admin` scope) |

A terminal tool signs the person in at Keycloak (through the realm's public client for tools on people's machines, `llm_gateway_tools`), posts the token here once, and is an ordinary API-key client from then on. Validation is `core/auth._decode_jwt`, the web UI's. Throttled with the failed-auth throttle, refused for a disabled account or by the API IP allowlist, and audited (`audit._AUDITED_TOKEN_ROUTES`) whenever the token names an account. Served by nginx's `location /auth/`, without oauth2-proxy in front. Details: `docs/architecture.md` → *Authentication*.

## `health_api.py` — Liveness & Readiness Probes

**Auth**: none — deliberately. Probes come from nginx, an external load
balancer, or a container runtime, none of which carry an API key or an SSO
session. Neither endpoint reveals anything an unauthenticated caller could
not learn by watching the service respond at all.

| Method | Path | Description | Codes |
|---|---|---|---|
| `GET` | `/healthz` | Liveness. Zero I/O — answers as long as the process is up and the event loop is turning. | always `200` |
| `GET` | `/readyz` | Readiness. Round-trips `SELECT 1` against the database; reports the vLLM health-cache counts as information. | `200` / `503` |
| `GET` | `/v1/version` | The API versions this gateway serves and the status of each (`stable` / `deprecated` / `nightly`; `app/core/api_versions.py`): what a frontend or a tool released apart from the gateway asks first. No database read. | always `200` |

`/readyz` gates on the **database only**. The vLLM health cache is reported
but never fails the probe: it is filled by a background loop that has not
run yet during the first ~30 s after boot (a fresh worker would report
itself unready), and a fleet-wide downstream outage would pull every
Gateway instance out of the load balancer at once — turning a degraded
service into a total one.

The two probes are `include_in_schema=False`, so they stay out of the OpenAPI
document; `/v1/version` is in it.

---

## Route & Auth Reference

```mermaid
graph TD
    subgraph "API Key Auth (deps.py)"
        V1["/v1/* (+ no-/v1 aliases)<br/>models • me • chat/completions • embeddings<br/>rerank • score • systemone • responses<br/>messages • messages/count_tokens • tokenize<br/>chat/completions/render<br/>(vLLM default + Azure / Bedrock dispatch)"]
        Azure["/azure/v1/* (+ /azure/* aliases)<br/>models • chat/completions • responses<br/>messages • messages/count_tokens<br/>(Azure-only, require_azure_access)"]
        AWS["/aws/v1/* (+ /aws/* aliases)<br/>models • chat/completions<br/>messages • messages/count_tokens<br/>(Bedrock-only, require_bedrock_access)"]
    end

    subgraph "No Auth (health_api.py)"
        Probes["/healthz • /readyz<br/>(liveness • readiness)"]
    end

    subgraph "JWT Auth (auth.py via oauth2-proxy)"
        Dashboard["/ • /dashboard/* • /setup<br/>Security: read scope"]
        Admin["/admin/*<br/>Security: admin scope<br/>(Web UI + REST API + Model Config + Export)"]
    end

    V1 -->|get_current_user| DB["DB: users.api_key"]
    Azure -->|require_azure_access<br/>(get_current_user + can_use_azure)| DB
    AWS -->|require_bedrock_access<br/>(get_current_user + can_use_bedrock)| DB
    Dashboard -->|get_web_user| JWT["JWT: sub → users.username"]
    Admin -->|get_web_user| JWT
```

On every route: CORS allows any origin but never credentials (`app/core/browser_security.py`). On `/admin` and `/dashboard` writes: `CrossSiteRequestGuard` (403 cross-site) and `AuditMiddleware` (`audit_log`). API-key auth also runs the failed-auth throttle (`services/auth_throttle.py`, 429 after many distinct invalid keys from one address).
