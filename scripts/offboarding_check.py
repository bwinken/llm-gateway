#!/usr/bin/env python3
"""Ask Keycloak who is disabled, by hand.

The gateway asks by itself once ``OFFBOARDING_MODE`` is ``monitor`` or
``enforce`` (app/services/offboarding.py; no timer is needed). This script
is for trying the Keycloak client before switching that on, and for a run
right now.

Without ``--apply`` it reads Keycloak and prints, and writes nothing: it
works while ``OFFBOARDING_MODE`` is still ``off``. It needs the
``OFFBOARDING_KEYCLOAK_*`` settings in ``.env``.

``--everyone`` lists every user of the realm instead of the disabled ones
only, and then also prints:

- the accounts here that Keycloak does not know by that username. The check
  can never find those when they leave, and after a switch of sign-in to
  Keycloak each of them would sign in to a new, empty account;
- which user attributes exist (names and how many users have each, never a
  value), to find the one that holds the department;
- with ``OFFBOARDING_KEYCLOAK_ORG_ATTR`` set, whose department differs.

``--lookup USERNAME`` asks about one person instead, the way the gateway
does when an application names them in ``X-On-Behalf-Of`` and they have no
account yet (app/services/on_behalf_lookup.py): whether Keycloak knows the
name, whether the user is enabled, and which roles of the gateway's client
they hold, through groups included. It prints what the gateway would do and
writes nothing; it works while ``ON_BEHALF_LOOKUP_ENABLED`` is still off.
Try it with a person who has the role only through a group before switching
the lookup on.

Usage:
    uv run python scripts/offboarding_check.py              # print only
    uv run python scripts/offboarding_check.py --everyone   # ... and usernames, attributes, departments
    uv run python scripts/offboarding_check.py --apply      # one run now, in OFFBOARDING_MODE
    uv run python scripts/offboarding_check.py --lookup alice   # what an on-behalf lookup would say
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlmodel import Session, select  # noqa: E402

from app.core.database import engine  # noqa: E402
from app.models.schema import User, service_account_clause  # noqa: E402
from app.core import keycloak  # noqa: E402
from app.services import offboarding, on_behalf_lookup  # noqa: E402


def lookup(username: str) -> int:
    """What the gateway would be told about ``username``. Reads only."""
    s = on_behalf_lookup.settings()
    roles = keycloak.role_settings()
    print(f"[lookup] realm={s['realm_url'] or '(not set)'} checking client={s['client_id'] or '(not set)'} "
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
        print(f"[lookup] Keycloak could not be asked: {exc}")
        return 1
    print(f"[lookup] '{username}': {verdict.status} ({verdict.detail})")
    if verdict.found:
        print(f"[lookup] an account would be made: username={verdict.username} "
              f"name={verdict.display_name or '(none)'} department={verdict.org_code or '(none)'} "
              f"affiliation={verdict.affiliation or '(none: an admin role only)'}")
        with Session(engine) as session:
            if session.exec(select(User.id).where(User.username == verdict.username)).first() is not None:
                print("[lookup] they already have an account here: the gateway would not have asked")
    else:
        print("[lookup] no account would be made: the request would be refused (403)")
    print("[lookup] print only: nothing written")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask Keycloak which users are disabled.")
    parser.add_argument("--apply", action="store_true",
                        help="Run once as the job would, in OFFBOARDING_MODE (default: print only).")
    parser.add_argument("--everyone", action="store_true",
                        help="List every user: also print unknown usernames, attribute names and departments.")
    parser.add_argument("--lookup", metavar="USERNAME",
                        help="Ask about one person, as an on-behalf lookup would. Reads only.")
    args = parser.parse_args()
    if args.lookup:
        return lookup(args.lookup)

    s = offboarding.settings()
    print(f"[offboarding] mode={s['mode']} realm={s['realm_url'] or '(not set)'} client={s['client_id'] or '(not set)'}")
    everyone = args.everyone or bool(s["org_attr"])
    try:
        reading = offboarding.read(s, everyone=everyone)
    except offboarding.OffboardingError as exc:
        print(f"[offboarding] Keycloak could not be read: {exc}")
        return 1
    disabled = reading.disabled
    print(f"[offboarding] Keycloak reports {len(disabled)} disabled user(s)"
          + (f" of {len(reading.usernames)}" if everyone else ""))

    with Session(engine) as session:
        people = session.exec(select(User).where(~service_account_clause()).order_by(User.username)).all()
        matched = [p for p in people if p.username.strip().lower() in disabled]
        for p in matched:
            state = "already disabled here" if p.is_disabled else "STILL ACTIVE here"
            used = p.api_key_last_used_at.isoformat() + "Z" if p.api_key_last_used_at else "never"
            print(f"  {p.username:<24} {state:<22} key last used: {used}")
        active = sum(1 for p in matched if not p.is_disabled)
        print(f"[offboarding] {len(matched)} of them have an account here ({len(people)} people in all); "
              f"{active} still active")

        if everyone:
            unknown = [p.username for p in people if p.username.strip().lower() not in reading.usernames]
            print(f"[offboarding] {len(unknown)} account(s) here have no Keycloak user of that name"
                  + (":" if unknown else ""))
            for name in unknown[:50]:
                print(f"  {name}")
            if len(unknown) > 50:
                print(f"  ... and {len(unknown) - 50} more")
            print("[offboarding] user attributes at Keycloak (name: users that have it):")
            for name, count in sorted(reading.attributes.items(), key=lambda kv: (-kv[1], kv[0])):
                print(f"  {name}: {count}")
            if not reading.attributes:
                print("  (none)")
        if reading.departments is not None:
            differ = [
                (p.username, p.org_code or "(none)", reading.departments[p.username.strip().lower()])
                for p in people
                if reading.departments.get(p.username.strip().lower())
                and not offboarding._same_department(p.org_code, reading.departments[p.username.strip().lower()])
            ]
            print(f"[offboarding] attribute '{s['org_attr']}': {len(reading.departments)} user(s) have it; "
                  f"{len(differ)} account(s) here have another department"
                  + (f" (above OFFBOARDING_MAX_PER_RUN={s['max_per_run']}: a run would change none)"
                     if len(differ) > s["max_per_run"] else ""))
            for name, old, new in differ[:50]:
                print(f"  {name:<24} {old} -> {new}")
        elif everyone:
            print("[offboarding] OFFBOARDING_KEYCLOAK_ORG_ATTR is not set: departments are not compared")

        if not args.apply:
            print("[offboarding] print only: nothing written (use --apply for a run in OFFBOARDING_MODE)")
            return 0
        if s["mode"] == "off":
            print("[offboarding] OFFBOARDING_MODE is off: nothing to apply")
            return 1
        result = offboarding.reconcile(session, disabled, mode=s["mode"], max_per_run=s["max_per_run"])
        departments = None
        if reading.departments:
            departments = offboarding.reconcile_departments(
                session, reading.departments, max_per_run=s["max_per_run"],
            )
        print("[offboarding] " + offboarding.summary(s["mode"], result, departments))
    return 0


if __name__ == "__main__":
    sys.exit(main())
