---
paths:
  - "app/services/audit.py"
  - "tests/test_audit_log.py"
---
# Audit log

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[Audit log](../../docs/architecture.md#audit-log-appservicesauditpy)**: `AuditMiddleware` writes one `audit_log` row per write under `/admin` / `/dashboard` (any outcome), per full API key shown and per export: actor, route template, status, client, target account (looked up before the handler), redacted request fields and JSON reply, handler notes. After the response, in a thread, never failing the request. Append-only (PG triggers). Admin *Security* → *Audit Log* card, JSON API and CSV.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Audit log**
- Audit coverage comes from `AuditMiddleware`, not from handlers: never replace it with per-endpoint calls, and keep new SSO-authenticated writes under `/admin` or `/dashboard`. A new read that reveals credentials or exports data goes in `audit._AUDITED_READS` (`tests/test_audit_log.py`). The one account-endpoint write in the log is in `audit._AUDITED_KEY_ROUTES`: it takes a key or a sign-in, so its handler names the account and how it signed in (`audit.note_actor(username, via=...)`; the middleware never hands a key to the token check), and like the token route it is recorded only when an account was identified, so a refused key or sign-in cannot fill the table (`test_a_refused_key_cannot_fill_the_audit_log`, `tests/test_account_sign_in.py::TestAudit`).
- A change a periodic job makes to an account has no request for the middleware to see: the job writes its row with `audit.record_job` (actor `job:<name>`, method `JOB`, the account's path), after its own commit. Only for the gateway acting on its own: a handler a person calls never does. The AD detector's event handling is such a case too (no person's request: the directory reported, and the gateway disabled an account or changed a department), and writes as `job:ad-detector` after its commit (`test_it_is_in_the_audit_log_as_the_job`, `test_enforce_disables_the_account_and_says_so_in_the_audit_log`).
- Nothing updates or deletes `audit_log` rows (PostgreSQL triggers refuse it). It stores usernames, never user ids, so `delete_user` leaves it alone.
- Secrets never reach it: request and reply fields go through `audit.redact`; a handler whose body is too large or sensitive is added to `_BODY_NOT_RECORDED` and notes a summary instead (`PUT /admin/api/config` notes `config_changes`, field names only).
- The write never fails the request; a failed write logs the whole record.
