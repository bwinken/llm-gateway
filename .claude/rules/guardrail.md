---
paths:
  - "app/services/guardrail.py"
  - "tests/test_guardrail.py"
---
# Guardrail

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[Guardrail](../../docs/architecture.md#guardrail-appservicesguardrailpy)**: `[guardrail]` (admin *Guardrail* card) screens the newest user turn of local chat / responses / messages requests with Qwen3Guard-Gen. Runs only when enabled + base URL. Policy: threshold (unsafe / controversial), per-category `block` / `flag` / `ignore`, accounts, exempt users, endpoints; action `monitor` (default; guard runs in the background, no added latency) or `block` (waits for the verdict; 400). Fails open; guard tokens not billed; verdict → Langfuse `guardrail` / `guardrail_action` scores and `guardrail_*` metadata. An account judged unsafe repeatedly in a day (≥ 3 times, or ≥ 2 jailbreak attempts) becomes a `guardrail_unsafe` finding in the admin's *Needs attention*, read from Langfuse by the hourly anomaly scan. Test connection on the card.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Guardrail**
- The guardrail screens local (vLLM) traffic only, right before the `vllm_forward_*` call in `v1_api` (so cloud-budget fallbacks are screened too). Never add it to the Azure / Bedrock paths (`tests/test_guardrail.py::test_cloud_traffic_is_not_screened`).
- It fails **open**, even in `block` mode: timeout, HTTP / connection error or an unparsable reply lets the request through, recorded as `guardrail = timeout | error | parse_error`. The default action is `monitor` (never refuses) (`TestEvaluate`, `test_block_mode_fails_open_on_timeout`).
- The guard call is never billed: it must not reach `_log_usage`, and it uses `get_guardrail_client()` without `UPSTREAM_EVENT_HOOKS` so it doesn't count as the request's upstream (`test_monitor_passes_and_records`).
- The parser is Qwen3Guard-Gen's (`Safety:` / `Categories:`). Changing the guard model means rewriting `build_guard_request` / `parse_qwen3guard`; the admin card says so.
- A blocked request records its own Langfuse generation (it never reaches `_log_usage`); every other screened request carries the verdict on its normal generation via the request-meta contextvar. Never log the screened text.
- Only `block` waits for the verdict. `monitor` runs the guard as a background task alongside the vLLM call, and the request's Langfuse generation is deferred until the verdict is in (`PendingVerdict.add_done_callback`). Never block a thread or the loop waiting for it: the executor threads also carry the `usage_logs` writes (`test_monitor_does_not_wait_for_the_guard`, `test_monitor_langfuse_generation_waits_for_the_verdict`, `test_block_mode_judges_before_forwarding`).
