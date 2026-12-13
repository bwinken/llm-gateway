---
paths:
  - "app/services/observability.py"
  - "app/services/metrics.py"
  - "app/services/billing.py"
  - "app/services/redact.py"
  - "app/core/logger.py"
  - "tests/test_observability.py"
  - "tests/test_metrics.py"
  - "tests/test_request_timing.py"
  - "tests/test_slow_*.py"
  - "tests/test_downstream_error_logging.py"
  - "tests/test_redact.py"
---
# Observability, metrics and logs

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[Observability](../../docs/architecture.md#observability-appservicesobservabilitypy)**: one Langfuse generation per billable request, emitted from `_log_usage`. Errors are recorded via `_log_error`, with the exception's type and, when I/O capture is on, the request's input; a stream the client abandons leaves no generation. Request headers and the path the client called are captured by `RequestMetaMiddleware` (pure ASGI); the path, not rewritten, is the generation's `name`, so grouping by it shows which endpoints are really called (the route that served it is `metadata.endpoint`). Which agent or application sent a request is the generation's `version` (what a report groups by), the `client` score and the `client:<label>` tag: the name it gives itself in `X-Title`, else a known tool (`claude-code`, `roo-code`, `kilo-code`, `codex-cli`), else its User-Agent's product under its own name (`openai-python`, `curl`, ...), so the list is what really calls the gateway. Phase timing (gateway overhead, upstream TTFB, TTFT, tok/s) comes from httpx event hooks plus the stream pumps, under backend-neutral names. I/O capture (`LANGFUSE_CAPTURE_IO`) records the endpoint's own shape, once, on the generation; the trace keeps a short text of the newest user turn and of the answer for the Tracing list.
- **[Prometheus metrics](../../docs/architecture.md#prometheus-metrics-appservicesmetricspy)**: opt-in `METRICS_ENABLED`; `GET /metrics` (404 when off). Multiprocess mode, one directory per server run under `METRICS_DIR`, summed over workers. Recorded at `_log_usage`, `_log_error`, the 429 sites in `deps.py`, the health loop and `InFlightMiddleware`.
- **[Logging](../../docs/architecture.md#error-log-redaction-appservicesredactpy)**: per-worker log files. `Slow request` / `Slow response headers` warnings above `SLOW_REQUEST_WARN_S`.
