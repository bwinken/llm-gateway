# Tech Debt

Known suboptimal-but-shipped items. Each entry should have:
- **What** — the issue in one line
- **Context** — why it exists, when it was incurred
- **Impact** — what's affected today
- **Suggested fix** — direction for whoever picks it up
- **Added** — date noted

Pick items off as time allows. New entries go to the top.

---

## Drop the six retired columns

- **What**: drop `users.password_hash`, `azure_daily_limit_usd`, `bedrock_daily_limit_usd`, `acts_for_users` and `client_rule_settings.auto_email`, `email_repeat_days`.
- **Context**: the code stopped naming them in 0.7.4 (`b3d7f15a8c24` gave `password_hash` a default). They could not go in the same release: the instances are restarted one after the other, and 0.7.3 names them in every query of those tables.
- **Impact**: none; six unused columns.
- **Suggested fix**: in a release after 0.7.4 has been deployed on every instance, a migration that drops them (`SET LOCAL lock_timeout = '5s'`), with `RETIRED_COLUMNS` taken out of `alembic/env.py` and their lines out of `alembic/README*.md`. A rollback from there goes to 0.7.4, not further. The admin API keeps refusing the old field names (`admin/common.py`).
- **Added**: 2026-12-24
