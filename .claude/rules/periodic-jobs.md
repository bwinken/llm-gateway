---
paths:
  - "app/services/scheduler.py"
  - "app/services/anomaly_scan.py"
  - "app/services/usage_retention.py"
  - "app/main.py"
  - "scripts/scan_anomalies.py"
  - "scripts/cleanup_usage_logs.py"
  - "tests/test_scheduled_jobs.py"
  - "tests/test_anomaly_scan.py"
---
# Periodic jobs

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[In-gateway jobs](../../docs/architecture.md#in-gateway-jobs-appservicesschedulerpy)**: no systemd timers. `job_loop` per job per worker, ~60 s ticks; `run_if_due` claims with a conditional UPDATE on `scheduled_jobs` (`last_started_at <= now - interval`), so each job runs once per interval across workers and hosts, and records `last_status` / `last_detail`. Jobs: anomaly scan (hourly, `ANOMALY_SCAN_INTERVAL_S`), usage-log retention (daily, off unless `USAGE_LOG_RETENTION_DAYS`) client-rule mail (a batch every 10 min, `CLIENT_RULE_MAIL_INTERVAL_S` / `_BATCH` / `_PAUSE_S`, idle while mail is not configured), the weekly reports (a look every 5 min, `WEEKLY_REPORT_TICK_S`; each report off until an admin turns it on), the leaver check (hourly, `OFFBOARDING_INTERVAL_S`; off unless `OFFBOARDING_MODE` is set), the unused-key check (daily, `UNUSED_KEY_INTERVAL_S`; off unless `UNUSED_KEY_MODE` is set), the AD detector's role check (hourly, `AD_DETECTOR_ROLE_CHECK_INTERVAL_S`; off unless `AD_DETECTOR_ROLE_CHECK_ENABLED` is on), the status check of the outside services (every 5 min, `STATUS_PROBE_INTERVAL_S`; reads only) and peak overflow (a round every 30 s, `OVERFLOW_TICK_S`, on its own shorter tick; idle while the mode is `off`). `setup.sh` removes the old scan / cleanup timers.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Periodic jobs**
- Periodic work runs inside the gateway, never as a systemd timer or cron entry: a `scheduler.Job` started by `job_loop` in the lifespan, claimed per interval in `scheduled_jobs` (exactly one worker runs it), body in a thread with its own session, never raising into the app. The rollup is the one exception with its own loop (per-day advisory lock) (`tests/test_scheduled_jobs.py`).
- A job holding the shared pool keeps its statements bounded with a transaction-scoped `SET LOCAL statement_timeout`, never a session-level `SET` (that would leak into the pooled connection).
- Retention never deletes past the rollup watermark and only whole local days: a raw row not yet in `usage_daily` would vanish from every report. It stays off unless `USAGE_LOG_RETENTION_DAYS` is set (`TestRetention`).
- Anomaly findings for accounts that no longer exist are dropped before persist: `anomaly_events.user_id` is a foreign key and usage of deleted accounts is kept.
- An anomaly finding is one row per scope × rule × **local day**: a rule's `window_start` is `local_day_start_utc()`, never the hour (an episode that lasts the afternoon was a row per scan), and `persist` keeps the day's peak. A rule about an account compares it with its own busy day (`anomaly_scan._daily_history`, the 90th percentile of its days with usage), never with a median or a fixed count alone: both flagged ordinary heavy use, such as an agent left running overnight. Open findings not seen for 7 days are closed by the scan (`close_stale`); `info` findings stay out of *Needs attention* (`TestCostSpike`, `TestOffHours`, `TestBurstRate`, `TestPersistIdempotency`).
- The scan's `guardrails_violations` rule reads Guardrails' verdicts from Langfuse (`langfuse_reader.guardrails_accounts`, the weekly report's own tally), because they are kept nowhere else: don't add a write on the request path to count them. It is off unless Guardrails is judging something (a judge set and a scope not `off`) and `langfuse_reader.monitoring()` is on, ends the session's transaction before the HTTP read (not with a pooled connection held), and carries counts and category names only, never the judged text or the judge's reason. One violation is not a finding (a judge misjudges): the thresholds are the constants in `anomaly_scan.py`. A failed read costs this rule, not the scan. Findings written before the rename keep their rule name `guardrail_unsafe`: `anomaly_events` is a record, never rewritten (`TestGuardrailsViolations`).
