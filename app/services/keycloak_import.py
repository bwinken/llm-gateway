"""Give the people Keycloak already lets in an account here, in one go.

An account is otherwise made when a person first signs in
(``auth._sync_user``), or when an application names them and Keycloak
confirms the name (``app/services/on_behalf_lookup.py``). This is the same
confirmation for everyone at once, run by hand
(``scripts/keycloak_import.py``): never a job, never on the request path.

Who is read: the members of every group that holds a role of the gateway's
client that lets a person in (a role of ``KEYCLOAK_USER_ROLES``,
``KEYCLOAK_SUBSIDIARY_ROLES`` or ``KEYCLOAK_ADMIN_ROLES``), the groups below
such a group included, since a subgroup's members inherit the role. Of each
member Keycloak is then asked the roles a token of theirs would carry, and
``keycloak.access_of`` says what they give: that is the one place a role's
name is read, so the import lets in exactly whom a sign-in would, and
writes the same affiliation.

Who gets an account: an enabled user with such a role and no account here.
It is the account a first sign-in makes and nothing more (default limit, no
cloud access), made by ``auth._sync_user``, with an audit row. Nothing else
is written:

- a person who has an account keeps it untouched (their name, department
  and affiliation are their next sign-in's to write, or the leaver check's);
- a disabled user, a client's own service-account user, and a name that is
  a service account here or differs from an account only in capitals get
  none, and are listed;
- nobody is disabled, deleted or changed because they are in no group. A
  second run adds whoever joined since and is otherwise a no-op.

It reads with the leaver check's read-only client (``OFFBOARDING_KEYCLOAK_*``
in ``app/services/offboarding.py``: ``view-users`` for the groups and their
members, ``view-clients`` for the roles), whatever ``OFFBOARDING_MODE`` is.

Not found by it: a person who holds the role directly and is in no such
group, and a group that has the role only through a composite role. The
first sign-in makes those accounts, as before.

The read blocks (HTTP) and is finished before the first query: no pooled
connection is held while Keycloak answers.
"""

from __future__ import annotations

from typing import Any, NamedTuple

import httpx
from fastapi import HTTPException
from sqlmodel import Session, select

from app.core import auth, keycloak
from app.core.logger import logger
from app.models.schema import User
from app.services import audit, offboarding, on_behalf_lookup

NAME = "keycloak_import"
_PAGE = 200
# As in the leaver check: an endless loop must not be possible.
_MAX_PAGES = 500
# How deep groups below a group are followed.
_MAX_DEPTH = 20

# Why a user Keycloak listed gets no account.
DISABLED = "sign-in disabled at Keycloak"
NO_ROLE = "holds no role that lets a person use the gateway"
CLIENT_USER = "a client's service-account user, not a person"
SERVICE_ACCOUNT = "the name is a service account here"
SPELLING = "an account here has this name in other capitals"


class ImportFailed(RuntimeError):
    """Keycloak could not be read, or its answer cannot be relied on."""


class Person(NamedTuple):
    username: str             # as Keycloak spells it
    display_name: str
    org_code: str
    affiliation: str
    groups: tuple[str, ...]   # the groups with a role they were found in


class Listing(NamedTuple):
    """What one read of Keycloak said."""
    people: list[Person]                  # enabled, with a role that lets them in
    groups: dict[str, tuple[str, ...]]    # group path -> the roles it was found by
    members: dict[str, int]               # group path -> users listed in it
    skipped: list[tuple[str, str]]        # (username, why), users that get no account
    notes: list[str]


class Plan(NamedTuple):
    """A listing against the accounts here."""
    new: list[Person]
    existing: list[str]
    refused: list[tuple[str, str]]        # (username, why)


def settings() -> dict[str, Any]:
    """The leaver check's connection and the client people sign in with,
    read from the environment on each call."""
    return {**offboarding.settings(), "gateway_client": keycloak.settings()["client_id"]}


def _pages(http: httpx.Client, url: str, headers: dict[str, str], what: str, **params: Any) -> list[dict]:
    """Every row of a paged Admin API list. A 404 is an empty list here:
    the caller decides what a missing role or group means."""
    out: list[dict] = []
    for page in range(_MAX_PAGES):
        resp = http.get(url, params={**params, "first": page * _PAGE, "max": _PAGE}, headers=headers)
        if resp.status_code == 404:
            return out
        rows = offboarding._json(resp, what, admin_api=True)
        if not isinstance(rows, list):
            raise ImportFailed(f"Keycloak's answer to {what} is not a list")
        out.extend(r for r in rows if isinstance(r, dict))
        if len(rows) < _PAGE:
            return out
    raise ImportFailed(f"more than {_MAX_PAGES * _PAGE} rows in {what}: not read to the end")


def _below(http: httpx.Client, base: str, headers: dict[str, str], group: dict, depth: int = 0) -> list[dict]:
    """The groups below ``group``, at every depth. Keycloak 23 and later
    list them at ``/children``; an older one has no such path and nests
    them in the group itself."""
    if depth >= _MAX_DEPTH:
        raise ImportFailed(f"groups nested deeper than {_MAX_DEPTH}: not read to the end")
    url = f"{base}/groups/{group['id']}"
    resp = http.get(f"{url}/children", params={"first": 0, "max": 1}, headers=headers)
    if resp.status_code == 404:
        whole = offboarding._json(http.get(url, headers=headers), "a group", admin_api=True)
        children = whole.get("subGroups") if isinstance(whole, dict) else None
        children = [c for c in children or [] if isinstance(c, dict)]
    else:
        children = _pages(http, f"{url}/children", headers, "a group's subgroups")
    out: list[dict] = []
    for child in children:
        if not isinstance(child.get("id"), str) or not child["id"]:
            raise ImportFailed("a group in Keycloak's answer has no id")
        out.append(child)
        out.extend(_below(http, base, headers, child, depth + 1))
    return out


def _path(group: dict) -> str:
    path = group.get("path") or group.get("name")
    return path if isinstance(path, str) and path else str(group.get("id"))


def read(s: dict[str, Any] | None = None) -> Listing:
    """Ask Keycloak. Blocking. Raises ``ImportFailed`` whenever the answer
    cannot be relied on; nothing here writes."""
    s = s or settings()
    missing = offboarding.missing_settings(s)
    if missing:
        raise ImportFailed("not set: " + ", ".join(missing))
    lists = keycloak.role_settings()
    wanted = [*lists["user"], *lists["subsidiary"], *lists["admin"]]
    notes = [f"role lists: {problem}" for problem in lists["problems"]]
    try:
        base = offboarding.admin_url(s["realm_url"])
        with offboarding._http(s) as http:
            headers = offboarding.sign_in(http, s)
            client_id = on_behalf_lookup._gateway_client_id(http, base, headers, s)

            # group id -> (the group, the roles it was found by), subgroups included
            found: dict[str, tuple[dict, list[str]]] = {}
            known_roles = 0
            for role in wanted:
                url = f"{base}/clients/{client_id}/roles/{role}"
                resp = http.get(url, headers=headers)
                if resp.status_code == 404:
                    notes.append(f"the client '{s['gateway_client']}' has no role '{role}' at Keycloak")
                    continue
                offboarding._json(resp, "a role of the gateway's client", admin_api=True)
                known_roles += 1
                for group in _pages(http, f"{url}/groups", headers, "the groups with a role"):
                    if not isinstance(group.get("id"), str) or not group["id"]:
                        raise ImportFailed("a group in Keycloak's answer has no id")
                    for g in (group, *_below(http, base, headers, group)):
                        roles = found.setdefault(g["id"], (g, []))[1]
                        if role not in roles:
                            roles.append(role)
            if not known_roles:
                # A wrong client or wrong lists must not read as "nobody to add".
                raise ImportFailed(
                    f"the client '{s['gateway_client']}' has none of the roles {', '.join(wanted)} at Keycloak"
                )

            users: dict[str, dict] = {}                 # Keycloak's user id -> the user
            in_groups: dict[str, list[str]] = {}
            members: dict[str, int] = {}
            for group, _ in found.values():
                rows = _pages(http, f"{base}/groups/{group['id']}/members", headers, "a group's members",
                              briefRepresentation="false")
                members[_path(group)] = len(rows)
                for row in rows:
                    if not isinstance(row.get("id"), str) or not row["id"]:
                        raise ImportFailed("a user in Keycloak's answer has no id")
                    users.setdefault(row["id"], row)
                    in_groups.setdefault(row["id"], []).append(_path(group))

            people: list[Person] = []
            skipped: list[tuple[str, str]] = []
            for user_id, row in users.items():
                name = row.get("username")
                if not isinstance(name, str) or not name.strip():
                    continue
                if not isinstance(row.get("enabled"), bool):
                    # Without the field a disabled user could not be told apart.
                    raise ImportFailed("a user in Keycloak's answer has no 'enabled' field")
                if row.get("serviceAccountClientId"):
                    skipped.append((name, CLIENT_USER))
                    continue
                if row["enabled"] is False:
                    skipped.append((name, DISABLED))
                    continue
                # The effective roles, as a token of this person would carry
                # them: what a sign-in is decided by.
                roles = offboarding._json(
                    http.get(f"{base}/users/{user_id}/role-mappings/clients/{client_id}/composite", headers=headers),
                    "a user's roles", admin_api=True,
                )
                if not isinstance(roles, list):
                    raise ImportFailed("Keycloak's answer to a user's roles is not a list")
                scopes, affiliation = keycloak.access_of(
                    [r["name"] for r in roles if isinstance(r, dict) and isinstance(r.get("name"), str)], lists,
                )
                if not scopes:
                    skipped.append((name, NO_ROLE))
                    continue
                attrs = row.get("attributes")
                display = " ".join(
                    part.strip() for part in (row.get("firstName"), row.get("lastName"))
                    if isinstance(part, str) and part.strip()
                )
                org = offboarding._first(attrs.get(s["org_attr"])) if s["org_attr"] and isinstance(attrs, dict) else ""
                people.append(Person(name, display, org, affiliation, tuple(sorted(in_groups[user_id]))))
    except (offboarding.OffboardingError, on_behalf_lookup.LookupFailed) as exc:
        raise ImportFailed(str(exc)) from exc
    except httpx.HTTPError as exc:
        # httpx timeouts stringify to nothing: the type is the message.
        raise ImportFailed(f"Keycloak not reached: {type(exc).__name__}") from exc
    people.sort(key=lambda p: p.username.lower())
    skipped.sort(key=lambda item: item[0].lower())
    groups = {_path(g): tuple(roles) for g, roles in sorted(found.values(), key=lambda item: _path(item[0]))}
    return Listing(people, groups, members, skipped, notes)


def plan(session: Session, people: list[Person]) -> Plan:
    """Who of ``people`` would get an account. Reads only."""
    accounts = session.exec(select(User.username, User.is_service_account)).all()
    exact = {name: bool(service) for name, service in accounts}
    folded = {name.lower() for name in exact}
    new: list[Person] = []
    existing: list[str] = []
    refused: list[tuple[str, str]] = []
    taken: set[str] = set()
    for person in people:
        name = person.username
        if name in exact:
            if exact[name]:
                refused.append((name, SERVICE_ACCOUNT))
            else:
                existing.append(name)
        elif name.lower() in folded or name.lower() in taken:
            # A second account for one person: their sign-in decides which
            # spelling is theirs, not this.
            refused.append((name, SPELLING))
        else:
            taken.add(name.lower())
            new.append(person)
    return Plan(new, existing, refused)


def apply(session: Session, planned: Plan) -> list[str]:
    """Make the accounts of ``planned.new``, each as a first sign-in would
    (``auth._sync_user``, the one place an account is made). Returns the
    usernames made; a name taken since the plan is left as it is."""
    before = set(session.exec(select(User.username)).all())
    made: list[tuple[int, Person]] = []
    for person in planned.new:
        if person.username in before:
            continue
        try:
            user = auth._sync_user(
                session, person.username, person.display_name, person.org_code,
                affiliation=person.affiliation, source="Keycloak import",
            )
        except HTTPException:
            continue  # a service account of that name was made meanwhile
        made.append((int(user.id), person))
    # After the commits: the trail says what happened, never what was about to.
    for user_id, person in made:
        audit.record_job(
            NAME, user_id=user_id, username=person.username,
            reason="account made: in a Keycloak group with a role that lets them in",
            groups=list(person.groups), affiliation=person.affiliation,
        )
    if made:
        logger.warning("Keycloak import | {} account(s) made", len(made))
    return [person.username for _, person in made]
