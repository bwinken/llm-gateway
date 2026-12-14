#!/usr/bin/env python3
"""Give the people Keycloak already lets in an account here, in one go.

Reads the members of every Keycloak group that holds a role of the
gateway's client that lets a person in (``KEYCLOAK_USER_ROLES``,
``KEYCLOAK_SUBSIDIARY_ROLES``, ``KEYCLOAK_ADMIN_ROLES``; the groups below
such a group included), and makes the account a first sign-in would make
for each enabled one who has none (app/services/keycloak_import.py).

Without ``--apply`` it reads Keycloak and prints, and writes nothing. It
needs the ``OFFBOARDING_KEYCLOAK_*`` settings in ``.env`` (the gateway's
read-only directory client, with ``view-users`` and ``view-clients``) and
``KEYCLOAK_CLIENT_ID``; ``OFFBOARDING_MODE`` may stay ``off``.

Nobody who has an account is changed, and nobody is disabled or deleted. A
second run adds whoever joined a group since.

Usage:
    uv run python scripts/keycloak_import.py            # print only
    uv run python scripts/keycloak_import.py --apply    # make the accounts
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlmodel import Session  # noqa: E402

from app.core import auth, keycloak  # noqa: E402
from app.core.database import engine  # noqa: E402
from app.services import keycloak_import  # noqa: E402

_SHOWN = 50


def _list(rows: list[str]) -> None:
    for row in rows[:_SHOWN]:
        print(f"  {row}")
    if len(rows) > _SHOWN:
        print(f"  ... and {len(rows) - _SHOWN} more")


def main() -> int:
    parser = argparse.ArgumentParser(description="Make accounts for the members of the Keycloak groups with a role.")
    parser.add_argument("--apply", action="store_true", help="Make the accounts (default: print only).")
    parser.add_argument("--all", action="store_true", help=f"Print every name, not the first {_SHOWN} of a list.")
    args = parser.parse_args()
    if args.all:
        global _SHOWN
        _SHOWN = 10**9

    s = keycloak_import.settings()
    roles = keycloak.role_settings()
    print(f"[import] realm={s['realm_url'] or '(not set)'} checking client={s['client_id'] or '(not set)'} "
          f"roles of={s['gateway_client'] or '(not set)'}")
    print(f"[import] roles that let a person in: parent company={','.join(roles['user']) or '-'} "
          f"subsidiary={','.join(roles['subsidiary']) or '-'} admin={','.join(roles['admin']) or '-'}")
    if auth.sso_provider() != "keycloak":
        print("[import] NOTE: sign-in is not Keycloak (SSO_PROVIDER): the accounts are made under Keycloak's "
              "usernames, which a person's sign-in finds only if it gives the same name")
    try:
        listing = keycloak_import.read(s)  # before the first query: no connection held meanwhile
    except keycloak_import.ImportFailed as exc:
        print(f"[import] Keycloak could not be read: {exc}")
        return 1
    for note in listing.notes:
        print(f"[import] NOTE: {note}")

    print(f"[import] {len(listing.groups)} group(s) with a role (subgroups included):")
    for path, held in listing.groups.items():
        print(f"  {path:<40} {','.join(held):<24} {listing.members.get(path, 0)} member(s)")
    if not listing.groups:
        print("  (none: no group holds a role of the client. Roles given to a person directly are not read)")
    print(f"[import] {len(listing.people)} enabled user(s) with a role in them; "
          f"{len(listing.skipped)} listed user(s) get no account" + (":" if listing.skipped else ""))
    _list([f"{name:<24} {why}" for name, why in listing.skipped])

    with Session(engine) as session:
        planned = keycloak_import.plan(session, listing.people)
        print(f"[import] {len(planned.existing)} already have an account here (left as they are)")
        if planned.refused:
            print(f"[import] {len(planned.refused)} refused:")
            _list([f"{name:<24} {why}" for name, why in planned.refused])
        print(f"[import] {len(planned.new)} account(s) to make" + (":" if planned.new else ""))
        _list([
            f"{p.username:<24} {p.display_name or '(no name)':<24} department={p.org_code or '(none)':<12} "
            f"{p.affiliation or '(admin role only)'}"
            for p in planned.new
        ])
        if not args.apply:
            print("[import] print only: nothing written (use --apply to make the accounts)")
            return 0
        made = keycloak_import.apply(session, planned)
        print(f"[import] {len(made)} account(s) made, each as a first sign-in makes it "
              "(default daily limit, no cloud access)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
