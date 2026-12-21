---
paths:
  - "app/services/sso_preflight.py"
  - "scripts/keycloak_preflight.py"
  - "docs/keycloak-setup.md"
  - "tests/test_sso_preflight.py"
---
# Keycloak preflight

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[Keycloak preflight](../../docs/architecture.md#keycloak-preflight-appservicessso_preflightpy)**: `scripts/keycloak_preflight.py`, run before a site moves its sign-in to Keycloak and after any change to the realm or the client; it reads only. Per check `ok` / `WARN` / `FAIL` / `todo` (to do at the switch) / `skip` (could not be checked, with the reason), each with what to do. It covers the settings; Keycloak's certificate (does this host trust it with the CA file or without, which CA signed it, what is in the file, a certificate Python 3.13+ refuses for not following RFC 5280; `--save-ca` writes the presented CA certificates, unverified, with their SHA-256); the realm's issuer against the setting and its signing keys; the accounts that would not be found again (capitals, unknown to Keycloak); with `view-clients` / `view-realm` on the checking client, the sign-in client's flow, redirect URI, roles `read` / `admin` and who holds them, the org-code mapper, the token lifespan against `OAUTH2_COOKIE_REFRESH`; whether Logout ends the Keycloak session (`OAUTH2_PROXY_BACKEND_LOGOUT_URL`: `/oauth2/sign_out` alone deletes only the gateway's cookie, and Keycloak signs the person straight back in); what `deploy/.env` must say; and with `--token FILE` one person's access token (or the console's *Evaluate* JSON) through the gateway's own check. The steps in Keycloak's console that lead up to it are [docs/keycloak-setup.md](../../docs/keycloak-setup.md).

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Keycloak preflight**
- `sso_preflight` reads and never writes: not the database, not Keycloak, not a setting or a file other than `--save-ca`'s (which refuses to overwrite). It must stay runnable on production at any time, before oauth2-proxy is pointed at the realm too (`test_it_only_reads`). A leftover `SSO_PROVIDER` that names another provider is the one setting it fails by name: the gateway does not start with it (`test_a_leftover_setting_that_names_another_provider_fails`).
- A check that could not be made is `skip` with its reason, never `ok`, and what is merely not done yet at the switch (`deploy/.env`) is `todo`, never `fail`: the exit status is 1 only for something that would break (`test_what_cannot_be_checked_is_a_skip_never_a_pass`, `test_still_another_providers_values_are_a_to_do_not_a_fault`).
- It checks with the gateway's own code wherever there is some, never a copy: the trust is `ssl.create_default_context(cafile=…)` as `keycloak._fetch_jwks` builds it, the keys are `keycloak._fetch_jwks` / `_parse_jwks`, a token is `keycloak.decode`, the users are `offboarding.read`. A preflight that passes what the gateway would refuse is worse than none.
- The chain the server presents is read without verification only to name things for the admin (`presented_chain`); nothing is sent over that connection and nothing is trusted from it. `--save-ca` says its file is unverified and prints the SHA-256 to confirm. Never make the gateway itself less strict to get a certificate through: a chain that only verifies without the RFC 5280 checks is reported as a certificate to reissue (`test_the_right_ca_but_a_certificate_python_refuses`).
- Whether oauth2-proxy will trust Keycloak is asked with the public CAs alone (`publicly_trusted`), never with this host's trust store: its container does not see the host's, and a host that trusts the company CA said nothing about the container. That gap took every page down (500) at the first switch (`test_a_company_ca_is_not_one_the_container_trusts`, `test_and_a_failure_once_switched`).
- A CA file is judged by whether Keycloak verifies with it (`probe_tls`), not by what else is in it: a host's bundle is a legitimate file and always holds expired certificates, which verification skips. `inspect_ca_file` fails only a file with nothing valid left; failing a bundle for an expired stranger sent the admin after a problem that was not there (`test_a_hosts_bundle_with_expired_certificates_in_it_is_fine`).
- A token is given as a file or on stdin, never as an argument, and no check prints a token, a secret or Keycloak's response body.
