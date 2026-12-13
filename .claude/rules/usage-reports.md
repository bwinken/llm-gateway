---
paths:
  - "app/services/usage_rollup.py"
  - "app/services/stats.py"
  - "app/services/analytics.py"
  - "app/services/usage_export.py"
  - "app/services/billing.py"
  - "app/core/timeutil.py"
  - "app/services/report_content.py"
  - "scripts/rollup_usage_daily.py"
  - "scripts/repair_native_input.py"
  - "tests/test_cache_tokens.py"
  - "tests/test_month_rank.py"
  - "tests/test_usage_rollup.py"
  - "tests/test_usage_export.py"
  - "tests/test_monthly_overview.py"
  - "tests/test_model_breakdown.py"
  - "tests/test_pricing.py"
  - "tests/test_repair_native_input.py"
  - "tests/test_admin_overview_spend.py"
---
# Usage reports

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[Cost and budgets](../../docs/architecture.md#cost-calculation-budgets-cloud-budget-fallback)**: price lookup is per-model → per-type → default, with optional cache-read (`cached_input_price_per_1m`) and cache-write (`cache_write_input_price_per_1m`) rates. The cache reads and writes a backend reported are kept on the usage row (`usage_logs.cached_tokens` / `cache_write_tokens`), so `/v1/usage` gives them per model and the weekly report shows a *Cache hit* share; for a local model they are there only when its vLLM runs with `--enable-prompt-tokens-details`. `usage_logs.backend` splits spend. One cloud cap bounds Azure + Bedrock together: the user's own, else the `[app]` default. 429s carry `Retry-After` until local midnight.
- **[Daily usage rollup](../../docs/architecture.md#daily-usage-rollup-appservicesusage_rolluppy)**: closed local days of `usage_logs` are summed into `usage_daily` (one row per day × user × backend × model × model_type × endpoint × overflow × `via_user_id`, plus `empty_turns` and the prompt-cache counts `cached_tokens` / `cache_write_tokens`, both parts of the input). Every worker runs `rollup_loop` from the lifespan (`USAGE_ROLLUP_INTERVAL_S`, default 600, `0` off), one day per transaction under `pg_try_advisory_xact_lock`, so exactly one worker rolls each day and no external scheduler is needed; days are rolled 15 min after they end, and the first run backfills. Reads go through `aggregate`: up to the watermark from `usage_daily`, the rest from `usage_logs`. `scripts/rollup_usage_daily.py` inspects and repairs (`--recompute`).

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Usage reports**
- Report days and months are **Asia/Taipei** calendar days and months (`timeutil.local_today`, `local_month_start`, `local_day_start_utc_of`), never UTC months.
- Any figure spanning more than today reads through `usage_rollup.aggregate`, never a new `usage_logs` range scan: that scan is what made `/admin` slow as traffic grew. Today-only figures may query `usage_logs`. Every report must give the same numbers whether the rollup has run or not (`TestSameNumbersEitherWay`).
- Only the rollup writes `usage_daily`, never the request path: a per-request upsert would make one user's concurrent requests contend on the same row. Days after the watermark are read from `usage_logs`, so the rollup being off or behind costs speed, never correctness.
- The prompt-cache counts (`usage_logs.cached_tokens` / `cache_write_tokens`, summed in `usage_daily`, returned by `aggregate`) are **parts of** `input_tokens`, never amounts beside it: don't add them to an input or a total. They are what the cost was priced from, written at the one seam (`_log_usage`), and a bad count is stored as 0, never losing the row. A row with no cache reads has no hit rate (`report_content._cache_hit` → `–`), which is not 0 %: most backends and every row from before migration `b7e2d94c1a30` report none (`tests/test_cache_tokens.py`).
- `input_tokens` in `usage_logs` and in Langfuse is the **whole prompt**, cached or not, priced for the cache or not (the owner's decision: what was consumed is what is recorded). A downstream that answers in Anthropic's shape reports only the uncached part as `input_tokens`, with the cache reads and writes beside it: vLLM's native `/v1/messages` (once started with `--enable-prompt-tokens-details`) and Bedrock's Anthropic models. Both read their usage through `downstream.anthropic_usage_tokens`, which adds the three up; never pass an Anthropic `input_tokens` to `_log_usage` as it came (`TestNativeUsageIsTheWholePrompt`).
- A cache hit rate on a page is `stats.cache_shares` (percent of the input, weighted by tokens, a key left out where nothing was reported): never a second formula, and never 0 % for a model whose backend reports no counts (`TestCacheShares`, `TestDashboards`).
- vLLM reports its prefix-cache hits (`usage.prompt_tokens_details.cached_tokens`) only when started with `--enable-prompt-tokens-details`. Every local route reads them through `vllm_proxy._cached_prompt_tokens`, which answers 0 for a block that is absent or malformed and never raises: a server without the flag is served and billed exactly as before. The count is for the gateway's record and price (a local model's cost changes only when its entry sets `cached_input_price_per_1m`); the answer the client gets is never rewritten with it (`TestLocalChatAndMessages`).
- An account's rank (*Your rank this month* on the dashboard, `month.rank` in `GET /v1/usage`) is `stats.get_month_rank`: its own place among the people with usage this local month, by cost and by tokens (input + output), and nothing of anyone else: no name and no other account's figure (the owner's decision: a rank, not a leaderboard; the leaderboards stay on the admin page). That is what lets an API key have it too. People only: a service account is not ranked and takes no place. Behind it is every account's month, the one read on the dashboard that is not about the caller alone, so it is answered from the worker's standings (`_month_standings`, kept `RANK_TTL_S`), never read per request, and a thread never waits for another's read (`tests/test_month_rank.py`).
- Never DISTINCT-count users per day in SQL over request rows (`count(DISTINCT user_id) ... GROUP BY day` sorts every row); count `(day, user_id)` groups (`stats.count_daily_active`).
