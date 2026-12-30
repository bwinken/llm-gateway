---
paths:
  - "app/services/ip_allowlist.py"
  - "app/core/deps.py"
  - "app/routers/admin/security.py"
  - "tests/test_ip_allowlist.py"
---
# IP allowlist

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[API IP allowlist](../../docs/architecture.md#api-ip-allowlist-appservicesip_allowlistpy)**: admin *IP Allowlist* card. `[app].ip_allowlist_mode` `off` (default) / `monitor` (log with account, address, reason) / `enforce` (403), checked in API-key auth. Rules in `ip_allow_rules`: CIDR × who (accounts and / or org codes; none = everyone) × window (optional start, optional end = permanent; Asia/Taipei in the form). A request needs one active rule covering its address and its account. Only admins add, edit or end rules; users have no self-service. Per-worker snapshot, reloaded every 15 s and after each change; a preset end time is exact.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**IP allowlist**
- The check needs the account, so it runs inside `deps._authenticate` (called with the request by `get_current_user`, and by `get_account_user` for every key), right after the key is resolved. Every API route must authenticate through one of those two, or it skips the allowlist (`TestEveryApiRouteIsChecked`). An API token in the key's place is checked there like the key (`test_the_ip_allowlist_applies`). An SSO sign-in on an account endpoint is not checked, like the dashboard whose data it reads: the list is about keys, and those routes return none. Never add it to the web UI, admin, OAuth or health paths: the admin page that edits the list must stay reachable from an unlisted address, and the load balancer must keep seeing `/readyz` (`test_web_ui_and_health_are_never_gated`). `POST /auth/api-key` is not one of those: it gives out the key the list guards, so it calls `ip_allowlist.check` itself (`test_an_unlisted_address_is_told_at_sign_in`).
- A rule admits an account by username or org code (both empty = everyone). Store usernames and org codes, not user ids: deleting an account must never touch `ip_allow_rules`. Adding and editing go through `validate_who`, which refuses unknown names (`test_unknown_accounts_and_org_codes_are_refused`).
- `ip_allowlist.check` passes no org code for a service account: a rule for a department admits that department's people. A service account's `org_code` is the department its owners must be in, and must open no address (`TestTheAllowlistDoesNotReadIt`).
- The client address is `request.client.host` (uvicorn's proxy headers, trusting `--forwarded-allow-ips`). Never read `X-Forwarded-For` / `X-Real-IP` yourself: the leftmost hops are whatever the client sent.
- The request path reads the per-worker snapshot only, never the DB. Anything that writes `ip_allow_rules` calls `ip_allowlist.refresh()` afterwards; the other workers catch up within `REFRESH_S` (`test_ending_a_rule_early_applies_after_the_refresh`).
- Only admins create, edit or end rules. Users get no way to open access themselves (no dashboard control, no endpoint) and the dashboard never shows them their address (`TestNoUserSelfService`). `created_by` is a username, not a foreign key.
- A new account permission column is also a `status` filter and a *Special access* chip: add it to `admin.users._status_clause`, `USER_TABLE_STATUSES` and `SPECIAL_ACCESS_KEYS` (and to the `special` clause), or the overview silently misses it (`TestSpecialAccess`), and to the access review (`access_review.build`), or a manager signs a list without it. A column that is on by default counts the accounts where it is off (`no_overflow`, people only).
- Settings are read through `ip_allowlist.settings()`, so the conftest's one patch keeps the allowlist off in every test.
