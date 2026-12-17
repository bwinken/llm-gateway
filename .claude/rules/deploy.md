---
paths:
  - "deploy/**"
  - "alembic/**"
  - "tests/test_sso_preflight.py"
---
# Containers, migration drill and backups

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**Containers**
- Existing deployments must not notice any of this: `deploy/docker-compose.yml`, `deploy/.env.example` and `.env.example` stay as they are, and everything new for the container deployment or the move goes under `deploy/migration/`. The gateway services live in `deploy/migration/docker-compose.gateway.yml` and are only loaded by `compose.sh`; never add them (or a profile, or a healthcheck) to the original file.
- A host that runs the gateway container is managed with `deploy/migration/compose.sh` only: a plain `docker compose -f deploy/docker-compose.yml down` there stops PostgreSQL under a still-running gateway. Layering keeps one compose project, so PostgreSQL and oauth2-proxy are not recreated when the gateway is added.
- The gateway container uses `network_mode: host`: requests must keep arriving from `127.0.0.1`, the only address uvicorn trusts for `X-Forwarded-For`. On a bridge network the client address becomes Docker's gateway and the IP allowlist, failed-auth throttle, audit `client` and `CC002` all go wrong. It binds `127.0.0.1` (the image's default `GATEWAY_HOST` too), never `0.0.0.0` on the host network.
- `config.toml` is read from and written to `CONFIG_DIR`; the container mounts that **directory**. `save_config` writes a temp file in the same directory and `os.replace`s it, which a single-file bind mount refuses (the rename onto a mount point fails).
- Every container that imports `app` (`gateway` and `migrate`) gets the path overrides in `x-gateway-paths` (`CONFIG_DIR`, `LOG_DIR`, `AUTH_CENTER_PUBLIC_KEY_PATH`, `METRICS_DIR`): `.env` may hold host paths, and `app.core.logger` creates `LOG_DIR` at import, so a host path there kills the container.
- An addition to `deploy/docker-compose.yml` must be nothing at all while its variable is unset: `OAUTH2_PROXY_PROVIDER_CA_FILES` (the CA of an SSO with an internal certificate) is an environment key **without a value**, so it is not in the container unless `deploy/.env` sets it, and its mount falls back to `/dev/null`. Don't write it as `"${VAR:-}"`: that hands the program an empty value instead of no variable. The path is the same on the host and in the container, so one variable is both (`test_the_compose_file_takes_it_from_the_env_and_nothing_when_unset`). `OAUTH2_PROXY_BACKEND_LOGOUT_URL` (Logout ends the Keycloak session too) is passed the same way (`test_the_compose_file_passes_the_logout_on_and_nothing_when_unset`). A setting that takes a default instead takes the program's own: `OAUTH2_PROXY_COOKIE_EXPIRE` is `${OAUTH2_COOKIE_EXPIRE:-168h}`, oauth2-proxy's default, so unset is still as before (`test_the_compose_file_keeps_the_cookie_a_week_unless_the_env_says`).
- `migrate` runs before `gateway` on every `up` (`service_completed_successfully`).
- The image is built with `-f deploy/migration/Dockerfile` from the repository root. Its ignore file is `Dockerfile.dockerignore` beside it (BuildKit reads `<Dockerfile>.dockerignore`); it excludes `deploy/` except `wait_for_db.py`, so `pgdata` and `deploy/.env` never enter the build context.

**Migration drill**
- Steps 2 to 7 start with `guard_not_production` and refuse on any sign of a production install (the systemd service, a container not labeled with the drill's compose project, an existing `.env` / `config.toml` / `pgdata` without the `.migration-drill` marker). `7-teardown.sh` deletes only the paths that marker lists. Never weaken either: these scripts start a stack and delete data.
- A copy of production must not act on the outside world: `1-bundle.sh` strips `ENV_STRIP_RE` from `.env` before it leaves production (`EXCHANGE_*` would mail real users, `LANGFUSE_*` would pollute production traces, the retention setting would delete drill rows, `OFFBOARDING_*` would sign in to Keycloak with production's client and disable drill accounts; without them the on-behalf lookup cannot ask either, so `ON_BEHALF_LOOKUP_ENABLED` left in is only an error line at startup) and `4-up.sh` filters again. A new setting with an outside effect goes in `ENV_STRIP_RE`, and `6-verify.sh` checks it is absent (`MCP_*` and `KEYCLOAK_CLIENT_SECRET` are there: a drill machine must not hold the secret the gateway exchanges tokens with; `AD_DETECTOR_*` too: a drill must not take the directory's events with production's webhook secret, nor ask the detector for a resync as production).
- The bundle is refused unencrypted unless `DRILL_ALLOW_PLAINTEXT=1`; it holds every API key and downstream secret.
- `drill.env` never overrides a variable given on the command line (`lib.sh` restores the preset environment after sourcing it): otherwise `BUNDLE=... bash 4-up.sh` silently uses the file's bundle.
- The drill uses the same compose files as the real move (through `compose.sh`), not copies, and loads data with `load-backup.sh`, the script the real cutover runs: it rehearses what will run, containers first and data last. Don't give the drill its own restore path. As root it runs the container as uid 1000, never 0.
- `load-backup.sh` replaces a database, so it keeps its guards: it checks the file is a dump and can be decrypted **before** touching anything, shows what the current database holds and wants its name typed (or `--yes`), saves a non-empty database to `before-load/` first, refuses beside a running systemd gateway, and never starts the gateway after a failed restore or migration. It deletes the restored `concurrency_leases` rows (the old host's workers; their hostname differs, so only the 180 s TTL would clear them).

**Backups**
- An encrypted backup never leaves plaintext behind: verify the dump, encrypt it, delete the plaintext, and only then `mv` the `.gpg` into place. In-progress files start with `.` so the monthly copy and pruning (which glob `llm-gateway-*`) never take one for a backup. The gateway host holds the public key only; nothing there may need the private key.
- `db-health.sh` is run on production while it serves, so it only ever sends `SELECT`: no `VACUUM`, `ANALYZE`, `REINDEX` or setting change, however useful next to a finding (the read-only connection it opens refuses data and schema changes, but not those). It counts rows from `pg_class.reltuples`, never `count(*)` on `usage_logs`, and writes no file.
- `restore-drill.sh` removes its container with `docker rm -f -v`: without `-v` the image's data volume survives even a `--rm` container, leaving a full restored copy of the database on the host. Every run, failed ones included, appends to the drill log; that line is the audit evidence.
