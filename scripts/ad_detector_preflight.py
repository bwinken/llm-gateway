#!/usr/bin/env python3
"""Check what the AD detector module depends on (``POST /v1/webhooks/ad-detector``).

Run it on the gateway host with the ``AD_DETECTOR_*`` settings in ``.env``,
before the module is switched on and again whenever an event does not get
through. Nothing is written (not the database, not Keycloak, not a setting)
and the detector is never asked for a resync. It reads:

- the settings: the switch, the webhook's secret (its length, never its
  value), what happens to an account when a person leaves;
- the gateway's own signature check, with the secret as it is set;
- with ``--url``: the address the detector posts to, asked with a signature
  that is wrong on purpose (the gateway's 401 is the right answer; a
  redirect to the sign-in page means nginx does not pass the path through);
- the module's own Keycloak client (``AD_DETECTOR_KEYCLOAK_*``): its
  sign-in at Keycloak and what its token says of itself;
- the detector's API (``AD_DETECTOR_API_URL``) with that token: one person,
  one group, one role;
- the module's tables, and whether everybody has been sent once.

``--lookup USERNAME`` asks about one person instead, the way the gateway
does when an application names them in ``X-On-Behalf-Of`` and they have no
account yet (app/services/on_behalf_lookup.py): whether the detector lists
the name, whether the person is enabled, and whether their roles of the
gateway's client let them in. It prints what the gateway would do and writes
nothing; it works while ``ON_BEHALF_LOOKUP_ENABLED`` is still off.

Usage:
    uv run python scripts/ad_detector_preflight.py
    uv run python scripts/ad_detector_preflight.py --url https://gateway.example.com/v1/webhooks/ad-detector
    uv run python scripts/ad_detector_preflight.py --lookup alice   # what an on-behalf lookup would say

To ask the detector to send everybody (after the first switch-on, or after
events were missed): uv run python scripts/ad_detector_resync.py

Exit status: 0 when nothing failed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlmodel import Session, select  # noqa: E402

from app.core import keycloak  # noqa: E402
from app.core.database import engine  # noqa: E402
from app.models.schema import User  # noqa: E402
from app.services import ad_detector_preflight as preflight  # noqa: E402
from app.services import on_behalf_lookup  # noqa: E402

_MARK = {
    preflight.OK: "  ok  ", preflight.WARN: " WARN ", preflight.FAIL: " FAIL ",
    preflight.SKIP: " skip ", preflight.TODO: " todo ",
}
_AREAS = {
    "settings": "Settings (.env)",
    "receiving": "Taking an event",
    "client": "The directory client (Keycloak)",
    "api": "The detector's API",
    "database": "The database",
}


def lookup(username: str) -> int:
    """What the gateway would be told about ``username``. Reads only."""
    s = on_behalf_lookup.settings()
    roles = keycloak.role_settings()
    print(f"[lookup] the detector's API={s['api_url'] or '(not set)'} asked as client={s['client_id'] or '(not set)'} "
          f"roles of={s['gateway_client']}")
    print(f"[lookup] roles that let a person in: parent company={','.join(roles['user']) or '-'} "
          f"subsidiary={','.join(roles['subsidiary']) or '-'} admin={','.join(roles['admin']) or '-'}")
    for problem in roles["problems"]:
        print(f"[lookup] role lists: {problem}")
    reason = on_behalf_lookup.unavailable_reason(s)
    print("[lookup] the gateway looks people up" if reason is None
          else f"[lookup] the gateway does not look people up yet: {reason}")
    try:
        verdict = on_behalf_lookup.ask(username, s)
    except on_behalf_lookup.LookupFailed as exc:
        print(f"[lookup] the detector could not be asked: {exc}")
        return 1
    print(f"[lookup] '{username}': {verdict.status} ({verdict.detail})")
    if verdict.found:
        print(f"[lookup] an account would be made: username={verdict.username} "
              f"name={verdict.display_name or '(none)'} department={verdict.org_code or '(none)'} "
              f"affiliation={verdict.affiliation or '(none: an admin role only)'}")
        try:
            with Session(engine) as session:
                if session.exec(select(User.id).where(User.username == verdict.username)).first() is not None:
                    print("[lookup] they already have an account here: the gateway would not have asked")
        except SQLAlchemyError as exc:
            print(f"[lookup] (the gateway's database was not read: {type(exc).__name__})")
    else:
        print("[lookup] no account would be made: the request would be refused (403)")
    print("[lookup] print only: nothing written")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight for the AD detector module. Reads only.")
    parser.add_argument("--url", metavar="URL", default="",
                        help="The address the detector posts to, in full: asked once with a wrong signature.")
    parser.add_argument("--lookup", metavar="USERNAME",
                        help="Ask the detector about one person, as an on-behalf lookup would. Reads only.")
    args = parser.parse_args()
    if args.lookup:
        return lookup(args.lookup)

    try:
        with Session(engine) as session:
            checks = preflight.run(session, url=args.url)
    except SQLAlchemyError as exc:  # the database is not reachable from here: the rest still says a lot
        print(f"(the gateway's database was not read: {type(exc).__name__})\n")
        checks = preflight.run(None, url=args.url)

    area = None
    for check in checks:
        if check.area != area:
            area = check.area
            print(f"\n{_AREAS.get(area, area)}")
        print(f"  [{_MARK[check.status]}] {check.name}: {check.detail}")
        if check.fix:
            print(f"           → {check.fix}")

    counts = {status: sum(1 for c in checks if c.status == status) for status in _MARK}
    print(f"\n{counts[preflight.FAIL]} failed, {counts[preflight.WARN]} to look at, "
          f"{counts[preflight.TODO]} still to do, {counts[preflight.SKIP]} not checked, {counts[preflight.OK]} ok")
    if counts[preflight.FAIL]:
        print("Not ready: fix what failed and run it again.")
        return 1
    if counts[preflight.SKIP]:
        print("Nothing failed, but not everything was checked: read the skipped lines.")
    else:
        print("Nothing failed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
