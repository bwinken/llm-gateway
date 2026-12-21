"""Checks to run before the AD detector module (``ad_detector``) is switched
on, and whenever an event does not get through.

``scripts/ad_detector_preflight.py`` runs them and prints the result. Each
check answers one question, with what to do when the answer is no:

- **settings**: is the module switched on, is the webhook's secret there and
  long enough, what happens to an account when a person leaves;
- **receiving**: does the gateway's own check take a body signed with the
  secret and refuse another; with ``--url``, does the address the detector
  posts to reach the gateway (asked with a signature that is wrong on
  purpose: a 401 from the gateway is the right answer, and nothing is read
  or written for it);
- **client**: can the module's own Keycloak client
  (``AD_DETECTOR_KEYCLOAK_*``; it has no default and is never the leaver
  check's unless the same values are written there) sign in, and is its
  token one the detector's API takes;
- **api**: does the detector's API answer that client (people, and the
  groups and roles the gateway does not use), and, where the role check is
  on, does its list of people say each person's roles and does anybody in it
  hold one of the gateway's client;
- **database**: are the module's tables there, and has everybody been sent
  once.

It reads and never writes: not the database, not Keycloak, not a setting,
and it never asks the detector for a resync (that makes it send everybody:
``scripts/ad_detector_resync.py``). No line holds the secret, a token or a
response body. Nothing here runs in the gateway; it is a script's module,
kept under ``app/services`` so the tests can reach it.
"""

from __future__ import annotations

import base64
import json
import ssl
from typing import Any

import httpx
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app.models.schema import AdDetectorSync, AdDetectorUser
from app.services import ad_detector, ad_detector_roles, offboarding, on_behalf_lookup
from app.services.sso_preflight import FAIL, OK, SKIP, TODO, WARN, Check

# The audience the detector's API asks of a token, by the detector's own
# documentation. Its name is the detector's: not seeing it is a warning, and
# the call to the API is the proof.
API_AUDIENCE = "directory-sync"
_TIMEOUT_S = 10.0
_RESYNC = "uv run python scripts/ad_detector_resync.py"


def _http(s: dict[str, Any]) -> httpx.Client:
    """For the one request to the gateway's own address. A redirect is an
    answer to read (a sign-in page in front), never one to follow."""
    verify: Any = ssl.create_default_context(cafile=s["ca_file"]) if s["ca_file"] else True
    return httpx.Client(timeout=_TIMEOUT_S, verify=verify, follow_redirects=False)


def check_settings(s: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    if s["enabled"]:
        out.append(Check("settings", "AD_DETECTOR_ENABLED", OK, "on"))
    else:
        out.append(Check("settings", "AD_DETECTOR_ENABLED", TODO,
                         f"not on: POST {ad_detector.ROUTE} answers 404",
                         "Set AD_DETECTOR_ENABLED=true and restart once the rest is in order."))
    for name, key, needed in (("AD_DETECTOR_WEBHOOK_SECRET", "secret", True),
                              ("AD_DETECTOR_WEBHOOK_SECRET_NEXT", "secret_next", False)):
        value = s[key]
        if not value:
            if needed:
                out.append(Check("settings", name, FAIL, "not set: no event can be told from a forged one, so none is taken",
                                 "Set it to the secret the detector's admin gave for this gateway's webhook."))
            continue
        if len(value) < ad_detector.MIN_SECRET_CHARS:
            out.append(Check("settings", name, FAIL,
                             f"set, {len(value)} characters: shorter than {ad_detector.MIN_SECRET_CHARS}, so the webhook is not served",
                             "Ask the detector's admin for a longer one (openssl rand -hex 32)."))
        else:
            out.append(Check("settings", name, OK, f"set ({len(value)} characters)" + (
                "" if needed else ": accepted beside the first; remove it once the detector signs with one of them only")))
    acts = ("the gateway disables the account itself, with an audit row" if s["mode"] == "enforce"
            else "the account is marked for an admin to disable (admin → Needs attention)")
    if s["mode_invalid"]:
        out.append(Check("settings", "AD_DETECTOR_MODE", FAIL,
                         "neither monitor nor enforce: it is taken as monitor, so no account is disabled by an event",
                         "Write monitor (mark for the admin) or enforce (also disable the account)."))
    else:
        out.append(Check("settings", "AD_DETECTOR_MODE", OK,
                         f"{s['mode']}: when the directory reports a person disabled or deleted, {acts}"))
    # The mark is the leaver check's own, so its hourly run acts on it too:
    # said here because the two modes are set apart and this is where they meet.
    theirs = offboarding.settings()["mode"]
    if s["mode"] == "monitor" and theirs == "enforce":
        out.append(Check("settings", "with the leaver check", WARN,
                         "OFFBOARDING_MODE=enforce: the hourly leaver check disables every marked account, so a person "
                         "this module only marks is disabled at its next run all the same",
                         "Nothing to do if that is intended; otherwise set OFFBOARDING_MODE=monitor too."))
    out.append(Check("settings", "accounts for people with a role", OK,
                     f"a resync (and the role check's read) makes an account for a person listed as enabled with a role "
                     f"of '{ad_detector.gateway_client()}' that lets them in and who has none, in monitor and enforce alike"))
    out.append(_role_check_setting(s))
    out.append(_lookup_setting())
    if s["leaver_org_codes"]:
        out.append(Check("settings", "AD_DETECTOR_LEAVER_ORG_CODES", OK,
                         f"{len(s['leaver_org_codes'])} org code(s) never written as a person's department"))
    else:
        out.append(Check("settings", "AD_DETECTOR_LEAVER_ORG_CODES", WARN,
                         "not set: a person moved to the leavers' OU before being disabled gets that OU as their department",
                         "Name the org code(s) leavers are moved to, comma-separated, unless they are always disabled at the same time."))
    return out


def _role_check_setting(s: dict[str, Any]) -> Check:
    name = "AD_DETECTOR_ROLE_CHECK_ENABLED"
    rs = ad_detector_roles.settings()
    if not rs["role_check"]:
        return Check("settings", name, OK,
                     "off: a person whose role is taken away at Keycloak keeps a working API key until an admin "
                     "disables the account")
    # The module's own switch is judged above: here, what else the check needs.
    reason = ad_detector_roles.unavailable_reason({**rs, "enabled": True})
    if reason is not None and not reason.startswith("the AD detector module"):
        return Check("settings", name, FAIL, f"on, but nobody's roles are read: {reason}",
                     "The check reads the detector's API as the module's client and needs Keycloak sign-in.")
    acts = ("the account is disabled until the role is back (and then enabled again by the check)"
            if s["mode"] == "enforce" else "the admin's Status tab lists them; no account is changed (monitor)")
    return Check("settings", name, OK,
                 f"on: when a person seen with a role of '{rs['gateway_client']}' that lets them in has none any more, "
                 f"{acts}")


def _lookup_setting() -> Check:
    """The on-behalf lookup, which asks the detector's API as this module's
    client: whether it is on, and whether what it needs of the module is there."""
    name = "ON_BEHALF_LOOKUP_ENABLED"
    ls = on_behalf_lookup.settings()
    if not ls["lookup"]:
        return Check("settings", name, OK,
                     "off: an application that names a person who has no account gets a 403 until they have one")
    # The module's own switch is judged above: here, what else the lookup needs.
    reason = on_behalf_lookup.unavailable_reason({**ls, "enabled": True})
    if reason is not None and not reason.startswith("the AD detector module"):
        return Check("settings", name, FAIL, f"on, but nobody is looked up: {reason}",
                     "The lookup asks the detector's API as the module's client (AD_DETECTOR_KEYCLOAK_*, AD_DETECTOR_API_URL).")
    return Check("settings", name, OK,
                 f"on: a person an application names who has no account is asked about at the detector's API, and gets "
                 f"one when listed as enabled with a role of '{ls['gateway_client']}' that lets them in "
                 "(try one name: --lookup USERNAME)")


def check_roles(s: dict[str, Any], token: str) -> list[Check]:
    """Where the role check is on: does the API's list of people say what the
    check reads? One page, read only; counts, never a name."""
    rs = ad_detector_roles.settings()
    if not rs["role_check"] or not s["api_url"] or not token:
        return []
    name = "the roles of people"
    try:
        status_code, body = ad_detector.api_call("GET", "users", token, s, limit=100)
    except ad_detector.DirectoryError as exc:
        return [Check("api", name, FAIL, str(exc)[:300])]
    people = ad_detector.people_of(body) if status_code == 200 else None
    if people is None:
        return [Check("api", name, FAIL, f"HTTP {status_code}: no list of people to read the roles from",
                      "The role check cannot work against this answer; it concludes nothing and its job fails.")]
    found = [ad_detector_roles.access_in(entry, rs["gateway_client"]) for entry in people]
    said = [entry for entry in found if entry is not None]
    if not said:
        return [Check("api", name, FAIL if people else WARN,
                      f"none of the first {len(people)} people has a list of roles in the API's answer",
                      "The role check reads each person's 'roles' there: without it nobody is suspended.")]
    with_role = sum(1 for _, _, has in said if has)
    if not with_role:
        return [Check("api", name, WARN,
                      f"none of the first {len(said)} people holds a role of '{rs['gateway_client']}' that lets a person in",
                      "If nobody at all does, the check concludes nothing: can the module's client read that client's "
                      "roles at the detector (its role_clients), and is KEYCLOAK_CLIENT_ID the client's name there?")]
    return [Check("api", name, OK,
                  f"{with_role} of the first {len(said)} people hold a role of '{rs['gateway_client']}' that lets them in")]


def check_receiving(s: dict[str, Any], url: str = "") -> list[Check]:
    out: list[Check] = []
    if ad_detector.unavailable_reason({**s, "enabled": True}) is None:
        # The gateway's own check, with the secret as it is set.
        sample = b'{"version": 1, "id": "preflight", "type": "preflight"}'
        good = ad_detector.verify(sample, ad_detector.sign(s["secret"], sample), s)
        forged = ad_detector.verify(sample, ad_detector.sign("not-the-secret-" + "0" * 16, sample), s)
        out.append(Check("receiving", "the signature check", OK if good and not forged else FAIL,
                         "a body signed with the secret is taken, one signed with another is refused"
                         if good and not forged else "the gateway's own check does not tell the two apart"))
    else:
        out.append(Check("receiving", "the signature check", SKIP, "no usable secret is set (see above)"))
    if not url:
        out.append(Check("receiving", "the address the detector posts to", SKIP,
                         "not asked: give it with --url (the full address, as in the detector's configuration)"))
        return out
    if not url.rstrip("/").endswith(ad_detector.ROUTE):
        out.append(Check("receiving", "the address the detector posts to", WARN,
                         f"it does not end in {ad_detector.ROUTE}: is it this gateway's?"))
    try:
        with _http(s) as http:
            # Wrong on purpose: the gateway refuses it before reading the body.
            resp = http.post(url, content=b"{}", headers={"X-Detector-Signature": ad_detector.PROBE_SIGNATURE, "Content-Type": "application/json"})
    except httpx.HTTPError as exc:
        return [*out, Check("receiving", "the address the detector posts to", FAIL, f"not reached: {type(exc).__name__}",
                            "Is the address right, and does this host trust its certificate (AD_DETECTOR_CA_FILE)?")]
    code = ""
    try:
        detail = resp.json().get("detail")
        code = detail.get("code", "") if isinstance(detail, dict) else ""
    except (ValueError, AttributeError):
        pass
    if resp.status_code == 401 and code == "invalid_signature":
        out.append(Check("receiving", "the address the detector posts to", OK,
                         "the gateway answered, and refused a signature that was wrong on purpose (401)"))
    elif resp.status_code == 404:
        out.append(Check("receiving", "the address the detector posts to", FAIL if s["enabled"] else TODO,
                         "404: the gateway that answered does not serve the webhook",
                         "Restart the gateway after setting AD_DETECTOR_ENABLED and the secret, and check the path."))
    elif resp.status_code in (301, 302, 303, 307, 308) or resp.status_code == 401:
        out.append(Check("receiving", "the address the detector posts to", FAIL,
                         f"HTTP {resp.status_code}, and not from the webhook: something in front asks for a sign-in",
                         f"nginx must pass {ad_detector.ROUTE} to the gateway with no oauth2-proxy in front "
                         "(the location /v1/ of deploy/llm-gateway-example.nginx.conf does)."))
    elif resp.status_code == 403:
        out.append(Check("receiving", "the address the detector posts to", WARN,
                         "403 before the gateway: an allow / deny rule in front refuses this host. That is right if "
                         "only the detector's address is allowed; it says nothing about the detector's own"))
    else:
        out.append(Check("receiving", "the address the detector posts to", FAIL,
                         f"HTTP {resp.status_code}: not the gateway's answer to a wrong signature"))
    return out


def _claims(token: str) -> dict[str, Any]:
    """A token's payload, unverified: read to name things for the admin,
    never to trust anything."""
    try:
        payload = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return data if isinstance(data, dict) else {}
    except (IndexError, ValueError):
        return {}


def check_client(s: dict[str, Any]) -> tuple[list[Check], str]:
    """The sign-in of the module's own Keycloak client. Returns the checks
    and the token ("" when there is none); the token is never part of a line."""
    missing = [name for name in ad_detector.missing_for_api(s) if name != "AD_DETECTOR_API_URL"]
    if missing:
        return [Check("client", "the directory client", SKIP,
                      "not set: " + ", ".join(missing) + ". Taking events does not need it; a resync and the API do",
                      "Set the client the detector's admin gave this gateway. Nothing is taken from the leaver "
                      "check's client (OFFBOARDING_KEYCLOAK_*): to use that one, write its values here too.")], ""
    client_id = s["client_id"]
    try:
        token = ad_detector.api_sign_in(s)
    except ad_detector.DirectoryError as exc:
        return [Check("client", f"sign-in of {client_id}", FAIL, str(exc)[:300],
                      "Check the client's secret and that Service accounts roles is on for it.")], ""
    out = [Check("client", f"sign-in of {client_id}", OK, "Keycloak gave the client an access token")]
    claims = _claims(token)
    audience = claims.get("aud")
    audiences = [audience] if isinstance(audience, str) else audience if isinstance(audience, list) else []
    if API_AUDIENCE in audiences:
        out.append(Check("client", "the token's audience", OK, f"it names {API_AUDIENCE}"))
    else:
        out.append(Check("client", "the token's audience", WARN,
                         f"{API_AUDIENCE} is not in it: the detector's API is expected to refuse the token (the next checks say)",
                         f"Add an Audience mapper to the client with Included Custom Audience {API_AUDIENCE}."))
    azp = claims.get("azp")
    if isinstance(azp, str) and azp:
        out.append(Check("client", "who the detector sees", OK,
                         f"{azp}: the detector's configuration must list a client of exactly that name, and name it "
                         "as the owner of this gateway's webhook"))
    return out, token


def check_api(s: dict[str, Any], token: str) -> list[Check]:
    if not s["api_url"]:
        return [Check("api", "AD_DETECTOR_API_URL", SKIP, "not set: the detector's API is not asked",
                      "Set it to the API's address with its version: https://<host>/directory/v1")]
    if not token:
        return [Check("api", "the detector's API", SKIP, "not asked: the client has no token (see above)")]
    out: list[Check] = []
    if not s["api_url"].startswith("https://"):
        out.append(Check("api", "AD_DETECTOR_API_URL", WARN, "not https: the client's token is sent in the clear"))
    refusals = {
        401: ("the API does not take the client's token", f"The token's audience ({API_AUDIENCE}), or the client is not listed at the detector."),
        403: ("the client may not read this", "The detector's configuration gives the client no access to it (its api list)."),
        404: ("nothing at this address", "Is AD_DETECTOR_API_URL the API's address with its version (.../directory/v1)?"),
        429: ("asked too often just now", "Run it again in a moment."),
    }
    for what, needed in (("users", True), ("groups", False), ("roles", False)):
        try:
            status_code, body = ad_detector.api_call("GET", what, token, s, limit=1)
        except ad_detector.DirectoryError as exc:
            out.append(Check("api", what, FAIL if needed else WARN, str(exc)[:300],
                             "Is the address right, and does this host trust its certificate (AD_DETECTOR_CA_FILE)?"))
            break  # not reached: the others would say the same
        if status_code == 200 and body is not None:
            out.append(Check("api", what, OK, "the API answered the client"))
        elif needed or status_code not in (401, 403):
            detail, fix = refusals.get(status_code, (f"HTTP {status_code}", ""))
            out.append(Check("api", what, WARN if status_code == 429 else FAIL if needed else WARN,
                             f"HTTP {status_code}: {detail}" if status_code in refusals else detail, fix))
        else:
            out.append(Check("api", what, OK, f"HTTP {status_code}: not readable by the client, and the gateway does not use it"))
    if s["webhook_name"]:
        out.append(Check("api", "a resync", SKIP,
                         f"not asked: it makes the detector send everybody to the webhook '{s['webhook_name']}'", _RESYNC))
    else:
        out.append(Check("api", "AD_DETECTOR_WEBHOOK_NAME", WARN, "not set: a resync cannot be asked for",
                         "Set it to this gateway's webhook as the detector's configuration names it."))
    return out


def check_database(session: Session | None) -> list[Check]:
    if session is None:
        return [Check("database", "the module's tables", SKIP, "the gateway's database was not read")]
    try:
        people = int(session.exec(select(func.count()).select_from(AdDetectorUser)).one())
        whole = session.exec(select(func.max(AdDetectorSync.completed_at)).where(AdDetectorSync.aligned == True)).one()  # noqa: E712
    except SQLAlchemyError as exc:
        return [Check("database", "the module's tables", FAIL, f"not readable: {type(exc).__name__}",
                      "Apply the migrations: uv run alembic upgrade head")]
    out = [Check("database", "the module's tables", OK, f"there; {people} people of the directory are known")]
    if whole is None:
        out.append(Check("database", "everybody sent once", TODO,
                         "no resync has been seen whole yet: only people an event named are known",
                         f"Once events arrive, ask for everybody once: {_RESYNC}"))
    else:
        out.append(Check("database", "everybody sent once", OK, f"a resync was seen whole at {whole.isoformat()}Z"))
    return out


def run(session: Session | None, *, url: str = "") -> list[Check]:
    s = ad_detector.settings()
    checks = [*check_settings(s), *check_receiving(s, url)]
    client_checks, token = check_client(s)
    return [*checks, *client_checks, *check_api(s, token), *check_roles(s, token), *check_database(session)]
