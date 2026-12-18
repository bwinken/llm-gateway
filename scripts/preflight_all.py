#!/usr/bin/env python3
"""Every preflight whose module is switched on, as one list.

``deploy/setup.sh`` runs it after the migration and before it restarts the
gateway, with ``--before-restart``; it can be run by hand at any time. It is
the three preflights as they are, each run once without its options:

- Keycloak sign-in (``scripts/keycloak_preflight.py``): while
  ``SSO_PROVIDER=keycloak``; also while Keycloak is only set up
  (``KEYCLOAK_ISSUER_URL``), where a failure is shown and holds nothing up;
- the MCP gateway (``scripts/mcp_preflight.py``): while ``MCP_GATEWAY_ENABLED``;
- the AD detector (``scripts/ad_detector_preflight.py``): while ``AD_DETECTOR_ENABLED``.

A module that is off is listed as off and not run. Nothing is written (not
the database, not Keycloak, not a setting). Each preflight signs in at
Keycloak with the client it checks, as it does when run by hand.

For each module: on or off, passed or failed, its counts, and the lines
that failed or are to look at. The rest of a preflight's lines, and its
options (``--url``, ``--token``, ...), are that preflight's own script.

``--before-restart``: the gateway that answers is still the one that was
running, so a check that asks it over the network is something to look at,
never a failure.

Usage:
    uv run python scripts/preflight_all.py
    uv run python scripts/preflight_all.py --before-restart

Exit status: 0 when no module that is on failed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlmodel import Session  # noqa: E402

from app.core import auth, keycloak  # noqa: E402
from app.core.database import engine  # noqa: E402
from app.services import (  # noqa: E402
    ad_detector,
    ad_detector_preflight,
    mcp_gateway,
    mcp_preflight,
    sso_preflight,
)
from app.services.sso_preflight import FAIL, OK, SKIP, TODO, WARN, Check  # noqa: E402

ON, PREPARED, OFF = "on", "set, not in use", "off"
STATUSES = (FAIL, WARN, TODO, SKIP, OK)

# The areas of a preflight that ask the gateway that is running now.
_ASKS_THE_RUNNING_GATEWAY = {"mcp": {"endpoint"}}
_OLD_PROCESS = " (asked of the gateway running now, before the restart: run the preflight again after it)"


@dataclass(frozen=True)
class Result:
    key: str
    name: str
    script: str
    state: str            # ON | PREPARED | OFF
    why: str              # what the state was read from
    checks: list[Check] = field(default_factory=list)
    error: str = ""       # the exception's type when the preflight itself did not run

    def count(self, status: str) -> int:
        return sum(1 for check in self.checks if check.status == status)

    @property
    def ran(self) -> bool:
        return self.state != OFF and not self.error

    @property
    def failed(self) -> bool:
        return bool(self.error) or self.count(FAIL) > 0

    @property
    def holds_up(self) -> bool:
        """Whether this is a reason not to restart: only a module in use."""
        return self.state == ON and self.failed


def _keycloak_state() -> tuple[str, str]:
    provider = auth.sso_provider()
    if provider == "keycloak":
        return ON, "SSO_PROVIDER=keycloak"
    if keycloak.settings()["issuer"]:
        return PREPARED, f"KEYCLOAK_ISSUER_URL is set, sign-in is still {provider}"
    return OFF, "sign-in is not Keycloak's and KEYCLOAK_ISSUER_URL is not set"


def _mcp_state() -> tuple[str, str]:
    if mcp_gateway.settings()["enabled"]:
        return ON, "MCP_GATEWAY_ENABLED is on"
    return OFF, "MCP_GATEWAY_ENABLED is not on"


def _ad_detector_state() -> tuple[str, str]:
    if ad_detector.settings()["enabled"]:
        return ON, "AD_DETECTOR_ENABLED is on"
    return OFF, "AD_DETECTOR_ENABLED is not on"


# key, name, script, its state, its preflight (called with a session or None, and the repository's root)
_MODULES: tuple[tuple[str, str, str, Callable[[], tuple[str, str]], Callable[..., list[Check]]], ...] = (
    ("keycloak", "Keycloak sign-in", "scripts/keycloak_preflight.py", _keycloak_state,
     lambda session, root: sso_preflight.run(session, repo_root=root)),
    ("mcp", "MCP gateway", "scripts/mcp_preflight.py", _mcp_state,
     lambda session, root: mcp_preflight.run(session)),
    ("ad-detector", "AD detector", "scripts/ad_detector_preflight.py", _ad_detector_state,
     lambda session, root: ad_detector_preflight.run(session)),
)


def _checks(run: Callable[..., list[Check]], engine, root: Path | None) -> list[Check]:
    """One preflight, with a session of its own; without one when the
    database cannot be read from here, as each script does by itself."""
    if engine is None:
        return list(run(None, root))
    try:
        with Session(engine) as session:
            return list(run(session, root))
    except SQLAlchemyError:
        return list(run(None, root))


def _before_restart(key: str, checks: list[Check]) -> list[Check]:
    areas = _ASKS_THE_RUNNING_GATEWAY.get(key, set())
    return [
        Check(check.area, check.name, WARN, check.detail + _OLD_PROCESS, check.fix)
        if check.area in areas and check.status == FAIL else check
        for check in checks
    ]


def run(engine=None, *, repo_root: Path | None = None, before_restart: bool = False) -> list[Result]:
    """Each module's state, and its preflight's checks when it is not off.
    Never raises for a preflight's sake: one that does is that module's
    ``error`` and the rest still run."""
    results = []
    for key, name, script, state_of, preflight in _MODULES:
        try:
            state, why = state_of()
        except Exception as exc:
            results.append(Result(key, name, script, ON, "its settings could not be read", error=type(exc).__name__))
            continue
        if state == OFF:
            results.append(Result(key, name, script, state, why))
            continue
        try:
            checks = _checks(preflight, engine, repo_root)
        except Exception as exc:
            results.append(Result(key, name, script, state, why, error=type(exc).__name__))
            continue
        if before_restart:
            checks = _before_restart(key, checks)
        results.append(Result(key, name, script, state, why, checks))
    return results


def holds_up(results: list[Result]) -> list[Result]:
    """The modules in use whose preflight failed or did not run."""
    return [result for result in results if result.holds_up]


def _verdict(result: Result) -> str:
    if result.state == OFF:
        return "not run"
    if result.error:
        return "DID NOT RUN"
    if result.count(FAIL):
        return "FAILED" if result.state != PREPARED else "failed (not in use)"
    return "passed"


def _counts(result: Result) -> str:
    if result.state == OFF:
        return result.why
    if result.error:
        return f"the preflight itself raised {result.error}: run {result.script} to see it"
    return (f"{result.count(FAIL)} failed, {result.count(WARN)} to look at, {result.count(TODO)} to do, "
            f"{result.count(SKIP)} not checked, {result.count(OK)} ok")


def render(results: list[Result]) -> list[str]:
    lines = []
    for result in results:
        lines.append(f"  {result.name:<17} {result.state:<16} {_verdict(result):<21} {_counts(result)}")
        if result.state == PREPARED:
            lines.append(f"      ({result.why}: what fails here holds nothing up)")
        for check in result.checks:
            if check.status == FAIL:
                lines.append(f"      [ FAIL ] {check.name}: {check.detail}")
                if check.fix:
                    lines.append(f"               → {check.fix}")
        for check in result.checks:
            if check.status == WARN:
                lines.append(f"      [ WARN ] {check.name}: {check.detail}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description="Every preflight whose module is on, as one list. Reads only.")
    parser.add_argument("--before-restart", action="store_true",
                        help="The gateway has not been restarted yet: what asks the running gateway is not a failure.")
    args = parser.parse_args()

    results = run(engine, repo_root=ROOT, before_restart=args.before_restart)

    print("Preflights (they read only; a module that is off is not run)\n")
    print(f"  {'module':<17} {'state':<16} {'result':<21} what its preflight said")
    for line in render(results):
        print(line)

    try:
        if urllib.request.getproxies().get("https"):
            print("\n(HTTPS_PROXY is set in this shell: the checks went the way this shell reaches a host, "
                  "which may not be the service's.)")
    except Exception:
        pass

    on = [r for r in results if r.state == ON]
    failed = holds_up(results)
    print()
    if failed:
        print(f"{len(failed)} of the {len(on)} in use failed: " + ", ".join(r.name for r in failed) + ".")
        for result in failed:
            print(f"  every line of it: uv run python {result.script}")
        return 1
    if not on:
        print("None of the three is in use: nothing to check.")
    else:
        print(f"Nothing failed in the {len(on)} in use.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
