---
paths:
  - "app/routers/v1_api.py"
  - "app/routers/azure_api.py"
  - "app/routers/aws_api.py"
  - "app/core/config.py"
  - "app/core/deps.py"
  - "app/core/server_state.py"
  - "app/services/vllm_proxy.py"
  - "app/services/azure_proxy.py"
  - "app/services/bedrock_proxy.py"
  - "app/services/downstream.py"
  - "app/services/*_adapter.py"
  - "app/services/chat_stream.py"
  - "app/services/aws_*.py"
  - "app/services/model_*.py"
  - "app/services/reasoning_effort.py"
  - "app/services/rate_limit_fallback.py"
  - "app/services/concurrency.py"
  - "app/services/health.py"
  - "app/services/metrics.py"
  - "app/services/model_catalog.py"
  - "app/routers/account_api.py"
  - "app/services/account_view.py"
  - "app/templates/admin_models.html"
  - "app/routers/admin/model_config.py"
  - "config.toml.example"
  - "tests/test_unified_dispatch.py"
  - "tests/test_chat_completions.py"
  - "tests/test_messages.py"
  - "tests/test_native_messages.py"
  - "tests/test_responses*.py"
  - "tests/test_azure_*.py"
  - "tests/test_aws_*.py"
  - "tests/test_bedrock_*.py"
  - "tests/test_failover.py"
  - "tests/test_rate_limit_fallback.py"
  - "tests/test_reasoning_effort.py"
  - "tests/test_concurrency_limit.py"
  - "tests/test_cloud_*.py"
  - "tests/test_daily_limit.py"
  - "tests/test_model_*.py"
  - "tests/test_models_endpoint.py"
  - "tests/test_health_*.py"
  - "tests/test_status_usage.py"
  - "tests/test_account_info.py"
  - "tests/test_embeddings.py"
  - "tests/test_vlm.py"
  - "tests/test_tokenize.py"
  - "tests/test_render.py"
  - "tests/test_systemone.py"
  - "tests/test_rerank_score.py"
  - "tests/test_vision_*.py"
  - "tests/test_config_fallback.py"
  - "tests/test_admin_model_config.py"
---
# Routing, backends and config

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[Unified dispatch](../../docs/architecture.md#unified-v1-dispatch)**: `_peek_model_alias` reads `body["model"]` from the cached body; `_route_to_azure` / `_route_to_bedrock` decide. Each base URL has its own fallback domain. `/v1/responses` has no Bedrock dispatch.
- **[vLLM proxy](../../docs/architecture.md#vllm-proxy-appservicesvllm_proxypy)**: eight `vllm_forward_*` methods sharing `_resolve_model` (exact → type fallback → any alive). One request-time failover on connect failure or 502/503/504 (connect failures `mark_down()` the server). `native_messages` routes pass Anthropic bodies through natively after `normalize_anthropic_messages` + `sanitize_native_messages_body`. `systemone` (decider) and `render` (template preview, decoded by default) have their own sections.
- **[Azure](../../docs/architecture.md#azure-openai-proxy-appservicesazure_proxypy)**: every LLM/VLM call goes to the v1 Responses API. Sampling knobs are stripped on chat/messages (not on `/azure/v1/responses`), `max_output_tokens` is raised to at least 16, and orphan `function_call`s are dropped. Mid-stream errors are surfaced, with rate limits mapped to `overloaded_error`. Optional `AZURE_HTTP_PROXY` / `AZURE_INSECURE` client.
- **[Bedrock](../../docs/architecture.md#aws-bedrock-proxy-appservicesbedrock_proxypy)**: calls go to Converse, except Messages requests for a Claude entry with `native_messages = true`, which go to bedrock-runtime's `/anthropic/v1/messages` (first-party body shape, SSE, relayed by the shared `_relay_native_anthropic_sse`) so prompt caching and thinking replay survive. Converse streams are binary AWS event-stream (`aws_eventstream.py`), not SSE. Auth is IAM keys (SigV4, `aws_sigv4.py`) or a long-term API key as Bearer; region and the IAM pair can be shared by every model via `.env` (`BEDROCK_REGION`, `BEDROCK_AWS_*`), an entry's own value winning. Roles are merged to alternate. A sampling field a model rejects is dropped and the request retried (`_send_converse`), and an output limit below the minimum a model states (16 on the GPT models) is raised to it, so new families need no code. Claude effort: 4.6+ model IDs get adaptive thinking + `output_config.effort` (and 4.7+ never get `temperature`/`top_p`); older ones a thinking budget.
- **[Rate-limit fallback](../../docs/architecture.md#rate-limit-fallback-appservicesrate_limit_fallbackpy)**: cloud entries may chain `rate_limit_fallback` on 429 (up to 3 hops). Azure streams are read ahead for up to 5 s to catch an in-stream rate-limit event.
- **[Anthropic adapter](../../docs/architecture.md#anthropic-messages-api-appservicesanthropic_adapterpy)**: stateless request/response translation and `AnthropicStreamTranslator`. 10 s pings, 300 s max idle, 280 s non-stream timeout (below nginx's 300 s). `count_tokens` uses vLLM `/tokenize`, falling back to chars/4.
- **[Reasoning effort](../../docs/architecture.md#reasoning-effort-compatibility-appservicesreasoning_effortpy)**: per-model `reasoning_efforts` / `reasoning_effort_map`, applied at each backend's outgoing body; edited in Admin → Model Config.
- **[Concurrency limit](../../docs/architecture.md#per-user-concurrency-limit-appservicesconcurrencypy)**: `[app].concurrency_limit_mode` (`off` / `monitor` / `enforce`) + `concurrency_limit` (≥ 1; "unlimited" is `off`, never `0`) for local requests + `concurrency_cloud_limit` (default 10) for Azure / Bedrock ones, counted apart (`concurrency_leases.pool`). Optional off-peak hours (`concurrency_offpeak_start` / `_end`, Asia/Taipei, may cross midnight; `_weekends`) lift the local limit only, through `concurrency.is_offpeak`. Leases are taken by a `deps.limited(auth_dep, pool)` dependency on chat/responses/messages only. The heartbeat renews the leases a worker still holds for a running request and sweeps those of dead workers, including once at startup. Only `users.concurrency_waived` exempts an account; service accounts (`users.is_service_account`) are created waived, and migration `e4b7c2d91a58` waived the ones that existed then.
- **[Health and metrics](../../docs/architecture.md#runtime-patterns-http-clients-health-loop-logging-export)**: 30 s loop on a dedicated client, with hysteresis (2 failures to go DOWN). Scrapes vLLM `/metrics` with an **exact** metric-name match (vLLM ≥ 0.20's `*_waiting_by_reason` would double-count). `PoolTimeout` keeps the previous state.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Routing and config**
- Aliases are unique across `[models.*]`, `[azure_models.*]` and `[bedrock_models.*]`. `_build_config` raises at startup; `PUT /admin/api/config` rejects collisions before writing.
- Which model stands in for a down or unknown one is `model_fallback.pick`, shared by `vllm_proxy._resolve_model` and the pages that tell users (the dashboard's model cards, `/v1/status` `falls_back_to`, both via `model_catalog.fallback_target`). Never give a page its own guess, and never name a hidden alias there (`tests/test_model_fallback.py`).
- What an account is told a model costs and takes (`GET /v1/status`, the dashboard's model cards) is read by the code that bills and adapts the request: the prices through `model_catalog.resolve_prices` / `resolve_cache_prices` (the cache prices from the same dict as the input price, by billing's rule; a price not set is left out, never `0` or `null`), the effort levels through `reasoning_effort.effort_summary` (the parsers `adapt_effort` uses; absent when the model declares nothing, `[]` when it takes none). Both go through `model_catalog.model_extras`: never give a page its own reading of `config.toml` (`test_cache_prices_are_the_billed_ones`, `test_it_predicts_what_adapt_effort_does`).
- An unknown alias falls back (with `X-Model-Fallback`) rather than returning 404. A cloud alias requested without permission silently falls back to vLLM: cloud models are hidden through the `/v1/models` filter, not through errors.
- `/v1` is two things that share a prefix, in two router modules, and they are not mixed: the **model API** (`v1_api`: inference and `/v1/models`; billed, limited, routed to a backend, authenticated with `get_current_user` or a `limited(...)` dependency) and the **account endpoints** (`account_api`: what an account reads and reports about itself; never billed, authenticated with `get_account_user`, which takes an API key or an SSO sign-in). A route that calls no model goes in `account_api`, one that does in `v1_api`; `account_api` imports no proxy and no `billing`, `v1_api` builds no account answer, and neither imports the other. Say which one is meant in a doc or a message: "the `/v1` API" alone is ambiguous (`test_the_model_api_and_the_account_endpoints_are_two_routers`, `test_neither_of_the_two_imports_the_other_or_its_service`).
- `GET /v1/me` authenticates with `get_account_user`, never `get_current_user`: it must answer when the budget is spent, which is when clients ask (`TestOverBudget`). Its response never contains `null` (`no_nulls` in `tests/conftest.py`).
- Every account has a limit: `daily_limit_usd = 0` is a **$0 budget**, never "unlimited", and a cloud cap of `0` refuses cloud (absent = no cloud cap). Admin writes go through `admin.common._limit_usd` (finite, ≥ 0); never reintroduce a `<= 0` → skip branch (`TestZeroLimit`, `TestAdminLimitValidation`).
- `GET /v1/status`, `/v1/usage`, `/v1/service-accounts`, `/v1/notices` and `/v1/settings`, and the two that write (`POST /v1/notices/resolved`, `POST /v1/events`), authenticate the same way, for the same reason, and are never billed. With `/v1/me` they are what programs outside this repository (a terminal tool, a status line) are built against: change them by addition only (never rename or remove a key, respell a `state` / `backend` value, or return a `null`), and keep the gateway to the data: no text rendering, no client script and no installer for such a tool here (`tests/test_status_usage.py`).
- No account endpoint returns an API key in full, the caller's or an app's, to a key or to a sign-in (`deps.get_owned_apps` puts `mask_api_key(...)` in their place before they leave it; `/v1/me` has the caller's own key masked); a key is given to a client only for an SSO sign-in (`POST /auth/api-key`) and shown only under `/dashboard`. A leaked personal key must not open the service accounts behind it (`test_an_apps_key_is_never_returned`, `test_no_read_holds_the_key_in_full_either_way`).
- The account endpoints read, with two exceptions, and neither changes what an account may do or spend. `POST /v1/notices/resolved` is *I've applied it* for a client that is not a browser, and for a frontend signed in by SSO: it goes through the dashboard's own `client_rules.resolve` / `resolve_all` (`deps.resolve_client_notices`), resolves only what is open, and is in the audit log (`audit._AUDITED_KEY_ROUTES`). It is allowed by key because it is the account's own word and changes nothing it may do or spend: the most a leaked key gains is hiding the account's notices for the quiet two weeks (`RESOLVED_QUIET_DAYS`), and the call is audited. `POST /v1/events` is telemetry (see *Client events* in `.claude/rules/client-events.md`). Don't add a third write: regenerating a key, access, limits and owners stay on the dashboard or the admin panel, behind SSO **and under their own prefix**; an account endpoint taking a sign-in is no reason to move one here (`TestNoticesResolved`, `test_no_other_account_endpoint_writes`).
- The account endpoints take two sign-ins, and one route serves both (`deps.get_account_user`): the account's API key (a tool), or the person's SSO sign-in (a browser: the proxy in front trades the session cookie for the access token, so it arrives as the same `Authorization: Bearer`). Only they take it as a sign-in: the model API, `/azure` and `/aws` authenticate by API key, and the sign-in's token is a 401 there unless the site switched API tokens on (see *API tokens* in `.claude/rules/sign-in.md`: the token then stands in for the key and is judged as the key, never as a sign-in). Don't give an answer a second route for the other sign-in (`/dashboard/api/me` ... `notices` were that, and are gone), and don't make the model API take the sign-in's token outside that switch (`TestEitherSignIn`, `TestTheModelApiTakesNoSignIn`, `test_the_five_reads_are_the_account_endpoints`).
- The key comes first: a bearer value goes to `_authenticate` unless it is shaped like a token **and** is no account's key; only then is it checked as one, with `auth._decode_jwt`. Never decide by shape alone (a key set by hand may have any shape), and never give the sign-in a second token check. A key keeps every rule it had (IP allowlist, last-use stamp); a sign-in gets the web UI's (`_authenticate_sso`: the `read` scope, `auth._sync_user`, admin by the token's scope, a disabled account refused unless it is one) and none of the key's: no allowlist, as on the dashboard whose data it is. Either way the answer is about the account the credential belongs to (`TestAKeyKeepsItsRules`, `TestTheSignInIsTheWebUis`, `tests/test_account_sign_in.py::TestIpAllowlist`).
- A write by sign-in is refused cross-site inside `_authenticate_sso` (`browser_security.cross_site_reason`, the guard's own check): these paths are under no cookie prefix, and only once the sign-in is read is it known the request was not a key's. Never run it for a key: a browser application on another origin calls the API with its key (`TestCrossSite`).
- The failed-auth throttle stays about keys. A token that does not verify is a 401 and is **not** counted (it is signed and cannot be guessed, and several people's expired tokens behind one office address would lock every API client there); while an address is locked no key is looked up for it, token-shaped or not, and a valid sign-in still answers; a key sent beside a bad token is judged as a key and counted (`tests/test_account_sign_in.py::TestThrottle`).
- Both sign-ins get the same answer (the owner's decision: a tool with the key draws what the dashboard draws, with no token to refresh), with two exceptions for a person signed in by SSO, built in `account_view` (`me_signed_in`, `service_accounts_signed_in`) and given only when `schema.signed_in_by_sso(user)`: `is_admin`, true or false by the token's scope (absent by key: a key has no admin right and cannot say whether its holder is an admin, and `false` read as "this person is none"; the owner's decision), and `sent_for` with `top_users` (who an application was used for: the one thing here about other people). A new key that is about the caller's own account goes to both; one that is about other people, or that only an admin right gives, goes behind that test, never in a handler. (`TestTheSameAsByKey`, `TestWhatAKeyIsNotShown`, `test_one_router_answers_both_sign_ins_from_the_service`).
- An account endpoint shows what the dashboard shows, through the same function: `/v1/notices` is `client_rules.notices_for` + `combined_for`, `/v1/usage` the `stats` readers (its `sources` is `stats.get_usage_sources`, the *Usage Flow* card), `/v1/status` `model_catalog`. `/v1/service-accounts` is `stats.get_owned_apps_summary`, the dashboard's *Service accounts* tab; the `model_changes` block of `/v1/notices` is `model_changes.for_account`, its model-change panel. Don't give the API its own query or its own idea of what is open (`test_what_the_dashboard_panel_shows`, `test_same_numbers_once_rolled_up`, `test_same_figures_as_the_api`).
- `GET /v1/settings` serves the admin's `client_settings.json` and nothing else: it never reads the client checks or their patches (the dependency runs one way: a check's patch may take a value from setup with `NAME=@setup`, setup never looks at a check), and a field or a value is never added in code. The file lives in `CONFIG_DIR` like `config.toml` and is written the same way (temp file, `os.replace`), by hand or by `POST /admin/client-settings`; every reader goes through `client_settings.load`, which re-reads on a changed mtime and keeps the last good fields when the file is broken, so a bad edit never empties or fails the endpoint. What the response guarantees a client is enforced in `parse` / `_resolve`, not left to the file: every field has a `description`, its `default` is non-empty and one of its `options`, a model the account cannot use is never offered, and the variables that hold the key are refused as fields. A tier is the account's cloud access; per-tier values resolve only through `client_settings.pick` (`both`, else `aws`, else `azure`, else `everyone`) (`TestSettings`, `TestClientSetupAdmin`).
- The concurrency limit counts local and cloud requests apart (`concurrency_leases.pool`; `concurrency_limit` / `concurrency_cloud_limit`), and a request's pool is the backend that will serve it: the `/v1/*` resolver (`v1_api._concurrency_pool`) decides through the handler's own `_route_to_azure` / `_route_to_bedrock`, and a cloud alias served on-prem (no access, or a cloud-budget fallback) is `local`, or it would get the wide limit on the shared GPUs. A new limited route takes `deps.limited(auth_dep, pool)` with the pool it really serves; a new dispatch rule in a `/v1` handler goes in the resolver too (`TestPools`).
- A lease is renewed because its request is running, never because the row carries the worker's name: the heartbeat (`concurrency.renew_and_sweep`) renews only the ids the worker holds in memory (`concurrency._held`), and the dependency's exit gives the lease up (`concurrency.forget`, nothing to await) **before** it tries the `DELETE`. Renewed by `worker_id`, a row whose `DELETE` had failed never expired, and its account got `429 ... already in flight` for days with nothing running, until a restart. Don't renew by `worker_id` alone, don't move `forget` after anything that can fail or be cancelled, and add a lease to `_held` only once its row is committed (`TestALeaseNobodyHolds`).
- Off-peak hours lift the **local** limit only, and a local request still takes its lease then (`enforce=False`), so the count is true when the window closes: never skip the lease off-peak, and never extend the off-peak to the cloud pool. Whether it is off-peak is `concurrency.is_offpeak` (never raises; a broken setting keeps the limit), nowhere else (`TestOffpeak`).
- An exhausted cloud cap is a **429**, not a silent vLLM fallback, unless `[app].cloud_budget_fallback` is on, and that only applies on `/v1/*`.
- Cloud spending has **one** cap for Azure + Bedrock together: a user's own `users.cloud_daily_limit_usd`, whose NULL means **follow `[app].cloud_daily_limit_usd`**, not "no cap". Read it only through `deps.effective_cloud_limit`. It only applies to users with Azure or AWS access. Don't reintroduce per-backend amounts: `azure_daily_limit_usd` / `bedrock_daily_limit_usd` are retired and not in the code, and the admin API 400s those fields (`tests/test_cloud_limit.py`).
- `rate_limit_fallback` stays on the **same backend**, and the request body is rebuilt per attempt from a deep copy of the original.
- Reasoning effort: no nearest-level guessing. Forward what was asked, what config maps it to, or nothing. An undeclared route is byte-faithful. `max` is a level of its own, not a spelling of `xhigh`. `reasoning_effort` is only emitted for `is_reasoning` models.
- Thinking history replayed downstream carries **both** `reasoning` and `reasoning_content` (vLLM ≥ 0.20 reads only the former).
- System messages appear only at index 0. Mid-conversation system/developer entries merge into the adjacent user turn as `<system-reminder>` text: hoisting them would break prefix caching.
- Every page that lists models sorts them with `app/services/model_order.py` (type, the backend's `[display_order]` list, price, natural alias order), Cost by Model included: never add a list with its own sort. `admin_models.html` mirrors it in `displayOrder`; change both together (`tests/test_model_order.py`).
- A model is in two lists, each with its own switch, and neither refuses a request that names it: `GET /v1/models` (and `/models`, `/azure/v1/models`, `/aws/v1/models`: what a client's model picker reads) follows `config.listed_in_api` (`list_in_api`, and for a model without it, not `hidden`, so an older config lists what it did); the pages (the dashboard's model cards, `/v1/status`, the stand-in a page names) follow `hidden`. Don't read `hidden` in an API listing or `list_in_api` on a page, and keep the editor's two ticks independent: unticking *Shown on the dashboard* first writes down the model's `/v1/models` listing so it does not move (`setField`, `tidyListing` in `admin_models.html`) (`TestTwoLists`).
- New per-model config keys go in the right tuple: `_MODEL_METADATA_KEYS` (surfaced in `/v1/models`), `_MODEL_PRICING_KEYS`, `_MODEL_REASONING_KEYS`, or the internal / cloud-routing / local-routing keys (`_MODEL_INTERNAL_KEYS`, `_CLOUD_ROUTING_KEYS`, `_LOCAL_ROUTING_KEYS`; never surfaced).
- `/readyz` gates on the database only. The vLLM health cache is per-worker and failing on downstream outages would pull every instance out of the load balancer at once.
