---
paths:
  - "app/core/api_versions.py"
  - "app/routers/health_api.py"
  - "app/main.py"
  - "pyproject.toml"
  - "scripts/tag_release.sh"
  - ".github/workflows/ci.yml"
  - "tests/test_api_version.py"
  - "tests/test_tag_release.py"
---
# API versions and releases

Claude Code loads this file when it reads a file its `paths` name; any other agent reads it before changing one (the index is in `AGENTS.md`, which holds the rules for every file). The overview links the section of `docs/architecture.md` to read before changing how this works.

## Overview

- **[API versions](../../docs/architecture.md#api-versions-get-v1version)**: `GET /v1/version`, no key: `gateway` (the release), `stable` (the version to build against), `statuses` and `versions`, each `{version, status}` with `status` `stable` (served, changed by addition only), `deprecated` (served until `sunset`, move to `successor`) or `nightly` (may change or go); a version not listed is not served. What a frontend or tool released apart from the gateway asks first. The list is code (`app/core/api_versions.py`), checked at import; today it is `v1`, stable.

## Rules

Each of these has broken production or a test before. The parenthesized test pins it.

**API versions (`GET /v1/version`)**
- The versions and their statuses are code (`api_versions.VERSIONS`), never a setting, an environment variable or a database row: a status is a promise about the code, so it changes in the commit that changes the code. Exactly one version is `stable`; a `deprecated` one has its `sunset` date and `successor`; `check()` runs at import and a list a client could not rely on stops the start (`TestTheListIsChecked`).
- A breaking change to `/v1/*`, `/auth/api-key` or `/dashboard/api/*` (a key renamed or removed, a value respelled, a route gone) is a new version: add it as `nightly`, make it `stable` when released and mark the one before `deprecated` in that same change, and delete an entry only in the change that removes its routes. An addition needs no new version. Four changes that break were made inside `v1` on the owner's word and are not a precedent: `GET /v1/model-changes` (2026-11), whose answer `GET /v1/notices` already carried, and `GET /dashboard/api/me`, `status`, `usage`, `service-accounts` and `notices` (2026-11), merged into the account endpoints of the same name before any frontend was built against them; `is_admin` left out of `GET /v1/me` for an API key, where it was always `false` (2026-11); and `X-On-Behalf-Of` refused on `/v1/me` and `/v1/status`, which used to answer for the named user (2026-11).
- The release number is written once, `version` in `pyproject.toml` (`api_versions.GATEWAY_VERSION` reads it; `/docs` and `gateway` in `GET /v1/version` show it), and **every pull request raises it** (the owner's decision): the last number for a fix, a refactor or docs, the middle one for a change in behaviour or an addition to an API. Then run `uv lock` and commit `uv.lock`: it names the project's version, and CI and the image install with `--locked`. Don't add a second counter (a revision of `v1`) for additions: a client looks for the key it wants, and reads `versions` to know `v1` is served (`TestTheRelease`).
- A merge to `main` is tagged `v<version>` by CI once its tests have passed (`scripts/tag_release.sh`, the `tag` job of `ci.yml`). The script tags and nothing else: it never raises the version (nothing in CI may commit to `main`: which number goes up is a judgement, and a commit there would need a second run of the checks), never moves or replaces a tag, and gives a merge that did not raise the version no tag, with a warning on the run. The `tag` job is the one place the workflow may write (`contents: write` on that job only), and a push to `main` is never superseded by the next one, so two merges minutes apart are both tested and tagged (`tests/test_tag_release.py`).
- It is the one route under `/v1` open to anyone: it lives in `health_api`, never in `v1_api` or `account_api` (where every route authenticates and so passes the IP allowlist), reads no database, and says nothing of accounts, models, settings or the site. Don't add a second public route under `/v1` (the one other route there without a key, `POST /v1/webhooks/ad-detector`, is not public: its sender signs every body, it is a 404 unless switched on and it lives in `webhooks_api`; see `.claude/rules/ad-detector.md`), and don't let a client decide what is supported from `gateway` (the release number): that is what `versions` is for (`test_it_says_nothing_about_the_site`, `test_a_key_changes_nothing`).
- `/docs` is the one docs page: ReDoc and the OAuth2 redirect page are switched off in `app/main.py` (the gateway has no OAuth flow in Swagger). Don't turn them back on (`TestOneDocsPage`).
