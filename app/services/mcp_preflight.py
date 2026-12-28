"""Checks to run before the MCP gateway (``POST /mcp``, beta) is tried with
a real client, and again whenever it does not work.

``scripts/mcp_preflight.py`` runs them and prints the result. Each check
answers one question the set-up depends on, with what to do when the answer
is no:

- **settings**: the ``MCP_*`` values, and whether the gateway would serve
  the endpoint with them (``mcp_gateway.unavailable_reason``, the gateway's
  own answer);
- **realm**: what Keycloak publishes for an MCP client and for the exchange
  (PKCE, the token-exchange grant, where a client finds its endpoints);
- **secret**: whether Keycloak accepts the gateway's client and its secret
  (``mcp_gateway.exchange`` with a made-up token: nothing is issued);
- **clients**: with the leaver check's read-only client, the Keycloak
  clients as the design wants them (the gateway's own client, which is the
  audience and asks for the exchange, and the clients people sign in with
  for MCP);
- **endpoint**: the address people will configure, asked without a
  credential: a 401 that names the sign-in metadata, never a redirect to
  the web sign-in, and metadata that names that same address and the realm;
- **token**: one person's access token for the gateway's client, claim by
  claim and then by the gateway's own checks (``keycloak.decode_for``,
  ``mcp_gateway.sign_in_refusal``);
- **roles**: which roles Keycloak says this person holds in the
  applications (``mcp_gateway.held_roles``, what the gateway asks before it
  offers a server): the token itself need not carry them;
- **exchange**: for each application named, whether Keycloak exchanges that
  token for one the application accepts (``mcp_gateway.exchange``, the call
  the gateway makes before it forwards a tool call), and what is in it;
- **servers**: the registry of the MCP servers behind the gateway
  (``mcp_servers.toml``): whether the file is in force, and each entry;
- **source**: for each registered server named, the whole way a tool call
  goes, short of calling a tool: whether this person is offered it
  (``mcp_gateway.may_use``), the exchange for its audience, and the server's
  own answer to ``initialize`` and ``tools/list`` with the exchanged token
  (``mcp_downstream.fetch_catalog``, the gateway's own two reads).

It reads and never writes: not the database, not Keycloak, not a setting,
and it never calls the endpoint with a token (a first use would create the
person's account). A registered server is asked what tools it has, and no
tool of it is ever called.

The admin's MCP gateway panel runs two parts of it, its *Sign-in check*:
``setup_for_panel`` (everything that needs no token) and ``check_token`` (a
token or its claims, pasted). The rest is the script's alone: it takes a
person's token to Keycloak and to a server, and closes the HTTP client the
gateway shares (``_read_catalog``).

A check that could not be made is ``skip`` with its reason, never ``ok``,
and what is merely not done yet is ``todo``. A token, a secret or
Keycloak's response body is never printed. The certificate and the
sign-in client's own set-up are ``scripts/keycloak_preflight.py``'s.
"""

from __future__ import annotations

import asyncio
import os
import re
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session, select

from app.core import keycloak
from app.core.util import first_text
from app.models.schema import User
from app.services import mcp_downstream, mcp_gateway, mcp_servers, offboarding
from app.services.sso_preflight import (
    FAIL,
    OK,
    SKIP,
    TODO,
    WARN,
    Check,
    _admin_get,
    _get,
    _lacks_view_clients,
    _names,
    _unverified_claims,
)

_TIMEOUT_S = 10.0
TOKEN_EXCHANGE_GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
# A token on a person's machine: minutes, not hours.
_LIFETIME_WARN_S = 15 * 60
# A subject token nobody issued: Keycloak must refuse it, and how it does
# says whether it accepted the gateway's client first.
_MADE_UP_TOKEN = "preflight.not-a-token"
_RESOURCE_METADATA = re.compile(r'resource_metadata="([^"]+)"')
_LOOPBACK = ("http://localhost", "http://127.0.0.1", "http://[::1]")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def check_settings(s: dict[str, Any]) -> list[Check]:
    out: list[Check] = []
    reason = mcp_gateway.unavailable_reason(s)
    if reason is None:
        out.append(Check("settings", "served", OK, "with these settings the gateway serves POST /mcp"))
    elif not s["enabled"]:
        out.append(Check("settings", "MCP_GATEWAY_ENABLED", TODO, "not on: the endpoint is a 404",
                         "Set MCP_GATEWAY_ENABLED=true and restart the gateway when the rest is ready"))
    # Switched on where it cannot work is a fault; not switched on yet, a step still to do.
    broken = FAIL if s["enabled"] else TODO
    if not s["issuer"]:
        out.append(Check("settings", "KEYCLOAK_ISSUER_URL", broken, "not set: there is no realm to sign in at",
                         "https://<keycloak>/realms/<realm>, exactly the tokens' iss"))
    out.append(Check("settings", "the gateway's client", OK,
                     f"{s['client_id']} (KEYCLOAK_CLIENT_ID): a caller's token must be issued for it, and it "
                     "asks Keycloak for the exchange. MCP has no client of its own"))
    retired = os.getenv("MCP_KEYCLOAK_CLIENT_ID", "").strip()
    if retired and retired != s["client_id"]:
        out.append(Check("settings", "MCP_KEYCLOAK_CLIENT_ID", WARN,
                         f"{retired}: no longer read",
                         f"Remove it. Tokens must now be issued for {s['client_id']}: change the Audience mapper "
                         f"of the MCP client scope to {s['client_id']}, and put that client's secret in "
                         "KEYCLOAK_CLIENT_SECRET"))
    if reason is not None and s["enabled"] and not any(c.status == FAIL for c in out):
        # A reason this module does not name yet: the gateway's own words.
        out.append(Check("settings", "served", FAIL, f"not served: {reason}", "The gateway logs the same at startup"))
    if s["client_secret"]:
        out.append(Check("settings", "KEYCLOAK_CLIENT_SECRET", OK, "set"))
    else:
        out.append(Check("settings", "KEYCLOAK_CLIENT_SECRET", TODO, "not set: people can connect, no token can be exchanged",
                         f"Clients → {s['client_id']} → Credentials → Client secret, into .env "
                         "(the value oauth2-proxy has as OAUTH2_CLIENT_SECRET)"))
    if os.getenv(mcp_gateway.RETIRED_SECRET, "").strip():
        out.append(Check("settings", mcp_gateway.RETIRED_SECRET, WARN, "set, but no longer read",
                         f"The secret is KEYCLOAK_CLIENT_SECRET now, beside KEYCLOAK_CLIENT_ID, and it is "
                         f"{s['client_id']}'s: a secret of a client MCP had of its own is not it. Remove this line"))
    if s["allowed_clients"]:
        out.append(Check("settings", "MCP_ALLOWED_CLIENTS", OK, ", ".join(s["allowed_clients"])))
    else:
        out.append(Check("settings", "MCP_ALLOWED_CLIENTS", WARN,
                         "not set: any client of the realm whose tokens name the gateway's client may bring a person",
                         "Name the clients people sign in with, for example MCP_ALLOWED_CLIENTS=llm_gateway_tools"))
    named = os.getenv("MCP_CLIENT_NAME", "").strip()
    if named and named != s["client_name"]:
        out.append(Check("settings", "MCP_CLIENT_NAME", WARN,
                         f"{named[:60]!r} is not a name a client takes: the dashboard says {s['client_name']}",
                         "Letters, digits, - and _ (no two _ together), starting with a letter or digit, 32 at most"))
    url = s["public_url"]
    if not url:
        out.append(Check("settings", "MCP_PUBLIC_URL", WARN, "not set: the address is taken from each request",
                         "Set it to the address people configure (https://<gateway>/mcp): a client refuses "
                         "metadata that names another address than the one it connected to"))
    elif not url.startswith("https://"):
        out.append(Check("settings", "MCP_PUBLIC_URL", WARN, f"{url} is not https",
                         "A token travels in every request; clients also expect https outside localhost"))
    else:
        out.append(Check("settings", "MCP_PUBLIC_URL", OK, url))
    if s["token_url"]:
        out.append(Check("settings", "token endpoint", OK, s["token_url"]))
    return out


# ---------------------------------------------------------------------------
# What the realm publishes
# ---------------------------------------------------------------------------

def metadata_addresses(issuer: str) -> list[tuple[str, str]]:
    """Where an MCP client looks for the authorization server's endpoints,
    in the order the specification gives for an issuer with a path."""
    parts = urlsplit(issuer)
    origin, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
    return [
        ("RFC 8414", f"{origin}/.well-known/oauth-authorization-server{path}"),
        ("OpenID, before the path", f"{origin}/.well-known/openid-configuration{path}"),
        ("OpenID, after the path", f"{issuer}/.well-known/openid-configuration"),
    ]


def _document(url: str, ca_file: str) -> dict | None:
    try:
        resp = _get(url, ca_file)
        doc = resp.json() if resp.status_code == 200 else None
    except Exception:
        return None
    return doc if isinstance(doc, dict) and doc.get("token_endpoint") else None


def check_realm(s: dict[str, Any]) -> list[Check]:
    """What Keycloak publishes of itself: found where a client looks, with
    PKCE and the token-exchange grant in it."""
    issuer, ca_file = s["issuer"], s["ca_file"]
    found = [(label, url, doc) for label, url in metadata_addresses(issuer) if (doc := _document(url, ca_file))]
    if not found:
        return [Check("realm", "authorization server metadata", FAIL,
                      "none of the addresses a client tries answered: " + ", ".join(u for _, u in metadata_addresses(issuer)),
                      "Keycloak not reachable or its certificate not trusted from here: run scripts/keycloak_preflight.py")]
    out: list[Check] = []
    labels = [label for label, _, _ in found]
    if labels == ["OpenID, after the path"]:
        out.append(Check("realm", "authorization server metadata", WARN,
                         f"only at {found[0][1]}",
                         "Current MCP clients try it. One that only knows RFC 8414 needs the address given by hand "
                         "(Claude Code: oauth.authServerMetadataUrl); Keycloak 26.4+ serves the RFC 8414 address too"))
    else:
        out.append(Check("realm", "authorization server metadata", OK, "found at: " + "; ".join(labels)))
    doc = found[-1][2]
    methods = doc.get("code_challenge_methods_supported") or []
    out.append(Check("realm", "PKCE", OK if "S256" in methods else FAIL,
                     "S256 is offered" if "S256" in methods else f"S256 is not among {methods or '(none)'}",
                     "" if "S256" in methods else "A public client signs in with PKCE (S256) only"))
    grants = doc.get("grant_types_supported") or []
    if TOKEN_EXCHANGE_GRANT in grants:
        out.append(Check("realm", "token exchange", OK, "the realm offers the token-exchange grant"))
    else:
        out.append(Check("realm", "token exchange", WARN, "the realm does not list the token-exchange grant",
                         "Standard token exchange needs Keycloak 26.2 or later with the feature on; "
                         "the secret and exchange checks below say whether it works"))
    published = str(doc.get("token_endpoint") or "")
    if published and published != s["token_url"]:
        out.append(Check("realm", "token endpoint address", WARN,
                         f"the realm publishes {published}; the gateway will call {s['token_url']}",
                         "Fine when that is the same realm at an internal address (KEYCLOAK_JWKS_URL, "
                         "MCP_KEYCLOAK_TOKEN_URL); otherwise remove the override"))
    return out


# ---------------------------------------------------------------------------
# The gateway's client and its secret
# ---------------------------------------------------------------------------

def check_secret(s: dict[str, Any]) -> list[Check]:
    """Does Keycloak accept the gateway's client and secret. Asked with a
    made-up subject token, so nothing can be issued: a refusal of the
    *client* (HTTP 401) is the secret's, any other refusal is the token's
    and means the client itself was accepted."""
    if not s["client_secret"]:
        return [Check("secret", "the gateway's client", SKIP, "KEYCLOAK_CLIENT_SECRET is not set")]
    result = mcp_gateway.exchange(_MADE_UP_TOKEN, s["client_id"])
    error, description = str(result.get("error") or ""), str(result.get("error_description") or "")
    said = f"{error}: {description}" if description else error
    if result.get("ok"):
        return [Check("secret", "the gateway's client", FAIL, "Keycloak exchanged a made-up token",
                      "That must never happen: look at what answers at the token endpoint")]
    if error == "unreachable":
        return [Check("secret", "the gateway's client", FAIL, description,
                      "The gateway host must reach the token endpoint: run scripts/keycloak_preflight.py")]
    if result.get("status") == 401 or error == "invalid_client":
        return [Check("secret", "the gateway's client", FAIL, f"Keycloak refused the client ({said})",
                      f"KEYCLOAK_CLIENT_SECRET must be the current secret of {s['client_id']} "
                      "(KEYCLOAK_CLIENT_ID), which must be a confidential client")]
    hint = mcp_gateway.exchange_hint(error, description)
    if hint and "token exchange" in hint.lower():
        return [Check("secret", "the gateway's client", WARN,
                      f"the client and its secret were accepted, but: {said}", hint)]
    return [Check("secret", "the gateway's client", OK,
                  f"Keycloak accepted the client and its secret, and refused the made-up token as it must ({said})")]


# ---------------------------------------------------------------------------
# The Keycloak clients (Admin API, the leaver check's read-only client)
# ---------------------------------------------------------------------------

def _client(http: httpx.Client, base: str, auth_headers: dict[str, str], client_id: str) -> tuple[dict | None, Check | None]:
    status, found = _admin_get(http, f"{base}/clients", auth_headers, clientId=client_id)
    if status == 403 or (status == 200 and found == [] and _lacks_view_clients(http, base, auth_headers)):
        return None, Check("clients", f"client {client_id}", SKIP, "the checking client may not read clients",
                           "Give it realm-management → view-clients for the preflight (the leaver check does not need it)")
    if status != 200 or not isinstance(found, list):
        return None, Check("clients", f"client {client_id}", SKIP, f"clients not read: HTTP {status}")
    if not found or not isinstance(found[0], dict):
        return None, Check("clients", f"client {client_id}", FAIL, "no such client in the realm",
                           "Create it (docs/mcp-gateway/keycloak.md), or correct the setting that names it")
    return found[0], None


def _flows_on(client: dict) -> list[str]:
    names = {"standardFlowEnabled": "Standard flow", "implicitFlowEnabled": "Implicit flow",
             "directAccessGrantsEnabled": "Direct access grants", "serviceAccountsEnabled": "Service accounts roles"}
    return [label for key, label in names.items() if client.get(key)]


def check_gateway_client(client: dict, client_id: str) -> list[Check]:
    """The gateway's own client, as far as MCP needs it: confidential (it
    asks for the exchange with its secret) and standard token exchange on.
    Its sign-in set-up is ``scripts/keycloak_preflight.py``'s."""
    out: list[Check] = []
    problems = []
    if client.get("enabled") is False:
        problems.append("it is disabled")
    if client.get("publicClient"):
        problems.append("Client authentication is off (it needs a secret to ask for an exchange)")
    out.append(Check("clients", f"client {client_id}", FAIL if problems else OK,
                     "; ".join(problems) if problems else "enabled, confidential"))
    attributes = client.get("attributes") if isinstance(client.get("attributes"), dict) else {}
    if str(attributes.get("standard.token.exchange.enabled", "")).lower() == "true":
        out.append(Check("clients", f"{client_id}: token exchange", OK, "Standard Token Exchange is on"))
    else:
        out.append(Check("clients", f"{client_id}: token exchange", WARN, "not seen as on",
                         "Capability config → Standard Token Exchange: On (Keycloak 26.2+). "
                         "The exchange check with a real token is the proof either way"))
    # What this client can see is what the gateway learns of a person's roles
    # and what an exchanged token carries.
    unseen = []
    if client.get("fullScopeAllowed") is False:
        unseen.append("Full scope allowed is off")
    scopes = client.get("defaultClientScopes")
    if isinstance(scopes, list) and "roles" not in scopes:
        unseen.append("the built-in 'roles' scope is not a default")
    if unseen:
        out.append(Check("clients", f"{client_id}: the applications' roles", WARN, "; ".join(unseen),
                         "The gateway then sees only the roles mapped to this client one by one, and a person with a "
                         "role in another application is not offered it. Turn Full scope allowed on, and keep 'roles' "
                         "a default scope of this client (not of the clients people's programs sign in with)"))
    elif client.get("fullScopeAllowed") and isinstance(scopes, list):
        out.append(Check("clients", f"{client_id}: the applications' roles", OK,
                         "Full scope allowed is on and 'roles' is a default scope: it sees every application's roles"))
    return out


def check_sign_in_client(client: dict, client_id: str) -> list[Check]:
    """A client people sign in with for MCP: what would put too much into
    its tokens, and, when it is a public client, what a program on a
    person's machine needs."""
    out: list[Check] = []
    if client.get("enabled") is False:
        return [Check("clients", f"client {client_id}", FAIL, "it is disabled")]
    public = bool(client.get("publicClient"))
    out.append(Check("clients", f"client {client_id}", OK,
                     "enabled, public (no secret: a program on a person's machine)" if public
                     else "enabled, confidential (a server-side application)"))
    if client.get("standardFlowEnabled") is False:
        out.append(Check("clients", f"{client_id}: standard flow", FAIL, "off",
                         "The browser sign-in is how a person signs in: turn it on"))
    risky = [f for f in _flows_on(client) if f in ("Implicit flow", "Direct access grants")]
    if risky:
        out.append(Check("clients", f"{client_id}: other flows", WARN, "on: " + ", ".join(risky), "Turn them off"))
    uris = [u for u in client.get("redirectUris") or [] if isinstance(u, str)]
    if any(u.strip() in ("*", "/*") for u in uris):
        out.append(Check("clients", f"{client_id}: redirect URI wildcard", WARN, "any address is allowed",
                         "Name the callback URLs: a wildcard lets another site receive the sign-in"))
    if public:
        attributes = client.get("attributes") if isinstance(client.get("attributes"), dict) else {}
        pkce = str(attributes.get("pkce.code.challenge.method", ""))
        out.append(Check("clients", f"{client_id}: PKCE", OK if pkce == "S256" else WARN,
                         "S256 is required" if pkce == "S256" else "not required by the client",
                         "" if pkce == "S256" else "Advanced → Proof Key for Code Exchange Code Challenge Method: S256"))
        loopback = [u for u in uris if u.startswith(_LOOPBACK)]
        out.append(Check("clients", f"{client_id}: redirect URIs", OK if loopback else WARN,
                         _names(loopback, 4) if loopback else f"no loopback address among: {_names(uris, 4) or '(none)'}",
                         "" if loopback else "A program on a person's machine receives the sign-in at "
                                             "http://localhost/callback and http://127.0.0.1/callback"))
    if client.get("fullScopeAllowed"):
        out.append(Check("clients", f"{client_id}: full scope", WARN, "Full scope allowed is on",
                         "Every role the person holds goes into the token. Turn it off (Client scopes → the "
                         "dedicated scope → Scope) so the token carries only what the MCP client scope maps"))
    scopes = client.get("defaultClientScopes")
    if not isinstance(scopes, list):
        out.append(Check("clients", f"{client_id}: default scopes", SKIP, "not in what Keycloak returned"))
    elif "roles" in scopes:
        out.append(Check("clients", f"{client_id}: default scopes", WARN, "the built-in 'roles' scope is a default",
                         "Its audience mapper names every client the person holds a role in, so the person's own "
                         "token could be taken straight to those applications, past the gateway. Remove it from "
                         "this client and let the MCP client scope name the gateway's client only; the token "
                         "check below shows what the aud really is"))
    else:
        out.append(Check("clients", f"{client_id}: default scopes", OK, ", ".join(str(x) for x in scopes) or "(none)"))
    return out


def check_clients(http: httpx.Client, base: str, auth_headers: dict[str, str], s: dict[str, Any]) -> list[Check]:
    client, problem = _client(http, base, auth_headers, s["client_id"])
    if problem is not None and problem.status == SKIP:
        return [problem]
    out = [problem] if problem is not None else check_gateway_client(client or {}, s["client_id"])
    if not s["allowed_clients"]:
        out.append(Check("clients", "the clients people sign in with", SKIP,
                         "MCP_ALLOWED_CLIENTS is not set, so they are not known here"))
    for client_id in s["allowed_clients"]:
        client, problem = _client(http, base, auth_headers, client_id)
        out += [problem] if problem is not None else check_sign_in_client(client or {}, client_id)
    return out


# ---------------------------------------------------------------------------
# The endpoint as a client meets it, without a credential
# ---------------------------------------------------------------------------

def _probe(method: str, url: str, **kwargs: Any) -> httpx.Response:
    """One request to the gateway's public address, redirects not followed,
    trusting what this host trusts."""
    return httpx.request(
        method, url, timeout=_TIMEOUT_S, follow_redirects=False, verify=ssl.create_default_context(), **kwargs,
    )


def _unreached(name: str, url: str, exc: Exception) -> Check:
    if isinstance(exc, (ssl.SSLError, httpx.ConnectError)) and "CERTIFICATE" in str(exc).upper():
        return Check("endpoint", name, SKIP, f"{url}: its certificate is not trusted from this host",
                     "Try from a person's machine: curl -si -X POST <the address> must show a 401")
    return Check("endpoint", name, FAIL, f"{url} not reached: {type(exc).__name__}",
                 "Give the address people will configure with --url, from a host that can reach it")


def check_endpoint(url: str, s: dict[str, Any]) -> list[Check]:
    """``url`` is the address a person configures in their MCP client. No
    token is sent: a first authenticated use would create an account."""
    url = url.rstrip("/")
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    try:
        resp = _probe("POST", url, json=ping)
    except Exception as exc:
        return [_unreached("without a token", url, exc)]
    if resp.status_code in (301, 302, 303, 307, 308):
        return [Check("endpoint", "without a token", FAIL,
                      f"HTTP {resp.status_code}: a redirect, to {resp.headers.get('location', '?')[:120]}",
                      "nginx sends the path to the web sign-in. It needs its own `location = /mcp` with no "
                      "oauth2-proxy in front (deploy/llm-gateway-example.nginx.conf): an MCP client must get a 401")]
    if resp.status_code == 404:
        return [Check("endpoint", "without a token", FAIL, "HTTP 404: nothing is served there",
                      "The running gateway does not serve it: MCP_GATEWAY_ENABLED and a restart, or the proxy "
                      "passes another path. The gateway's startup log says which")]
    if resp.status_code != 401:
        return [Check("endpoint", "without a token", FAIL, f"HTTP {resp.status_code}, expected 401")]
    out = [Check("endpoint", "without a token", OK, "401, not a redirect")]
    named = _RESOURCE_METADATA.search(resp.headers.get("www-authenticate", ""))
    if named is None:
        return out + [Check("endpoint", "where to sign in", FAIL, "the 401 has no WWW-Authenticate resource_metadata",
                            "The proxy must pass the gateway's WWW-Authenticate header through unchanged")]
    metadata = named.group(1)
    if urlsplit(metadata)[:2] != urlsplit(url)[:2]:
        out.append(Check("endpoint", "where to sign in", WARN, f"the 401 names {metadata}, another host than {url}",
                         "Set MCP_PUBLIC_URL to the address people configure"))
    try:
        doc_resp = _probe("GET", metadata)
        doc = doc_resp.json() if doc_resp.status_code == 200 else None
    except Exception as exc:
        return out + [_unreached("sign-in metadata", metadata, exc)]
    if not isinstance(doc, dict):
        return out + [Check("endpoint", "sign-in metadata", FAIL, f"{metadata} answered HTTP {doc_resp.status_code}",
                            "nginx needs `location ^~ /.well-known/oauth-protected-resource` with no oauth2-proxy in front")]
    resource = str(doc.get("resource") or "").rstrip("/")
    out.append(Check("endpoint", "sign-in metadata: resource", OK if resource == url else FAIL,
                     resource if resource == url else f"{resource or '(none)'}, but people connect to {url}",
                     "" if resource == url else f"Set MCP_PUBLIC_URL={url}: a client refuses metadata for another address"))
    servers = doc.get("authorization_servers")
    out.append(Check("endpoint", "sign-in metadata: realm", OK if servers == [s["issuer"]] else FAIL,
                     f"sign in at {s['issuer']}" if servers == [s["issuer"]] else f"{servers!r}, expected [{s['issuer']!r}]",
                     "" if servers == [s["issuer"]] else "The running gateway has another KEYCLOAK_ISSUER_URL than this shell"))
    return out


# ---------------------------------------------------------------------------
# A real token for the gateway's client
# ---------------------------------------------------------------------------

def _payload(claims: dict, kc: dict[str, str]) -> dict:
    """The claims in the shape ``keycloak.decode_for`` returns, for a JSON
    payload that has no signature to verify."""
    return {
        "sub": first_text(claims.get(kc["username_claim"])),
        "client": first_text(claims.get("azp")),
        "audiences": keycloak._audiences(claims),
        "roles": keycloak._client_roles(claims),
    }


def _account(session: Session, username: str) -> Check:
    """What the sign-in would find here under that name (``auth._sync_user``
    creates a person's account, refuses a service account's name; a disabled
    account is a 403)."""
    try:
        account = session.exec(select(User).where(User.username == username)).first()
    except SQLAlchemyError as exc:
        return Check("token", "the account here", SKIP, f"the gateway's database was not read: {type(exc).__name__}")
    if account is None:
        return Check("token", "the account here", OK,
                     f"no account named {username} yet: the first use creates it, as a first visit to the dashboard does")
    if account.is_service_account:
        return Check("token", "the account here", FAIL,
                     f"{username} is a service account: the sign-in is refused (403)", "Rename the service account")
    if account.is_disabled:
        return Check("token", "the account here", FAIL, f"{username} is disabled here: 403",
                     "An admin enables the account")
    return Check("token", "the account here", OK, f"{username} exists")


def check_token(text: str, s: dict[str, Any], session: Session | None = None) -> tuple[list[Check], str]:
    """One person's access token for the gateway's client (or the JSON of
    Clients → Client scopes → Evaluate). Returns the checks and, when the
    gateway would let the token in, the token itself for the exchange."""
    claims, signed = _unverified_claims(text)
    if claims is None:
        return [Check("token", "token", FAIL, "neither an access token nor a JSON payload",
                      "Pass the access token (three parts separated by dots), or the JSON from Clients → Client scopes → Evaluate")], ""
    kc = keycloak.settings()
    out: list[Check] = []
    seen = _payload(claims, kc)
    audience = sign_in = s["client_id"]  # one client: the audience is the gateway's own

    if claims.get("iss") != s["issuer"]:
        out.append(Check("token", "iss", FAIL, f"{claims.get('iss')!r}, expected {s['issuer']!r}",
                         "KEYCLOAK_ISSUER_URL must be exactly this value"))
    if claims.get("typ") != "Bearer":
        out.append(Check("token", "typ", FAIL, f"{claims.get('typ')!r}: not an access token",
                         "The MCP client must send the access token, not the ID token"))

    others = [a for a in seen["audiences"] if a != audience]
    if not keycloak._issued_for(claims, audience):
        out.append(Check("token", "aud", FAIL,
                         f"{seen['audiences'] or '(none)'}: {audience} is not in it, and is not the azp either",
                         f"The client scope given to the signing-in client needs an Audience mapper: Included Client "
                         f"Audience = {audience}, Add to access token On"))
    elif others:
        out.append(Check("token", "aud", WARN, f"{seen['audiences']}: it also names {', '.join(others)}",
                         "The person's own token could be taken straight to those applications, past the gateway. "
                         "Remove the 'roles' scope from the signing-in client so aud is the gateway's client only"))
    elif audience in seen["audiences"]:
        out.append(Check("token", "aud", OK, f"{audience} and nothing else"))
    else:
        out.append(Check("token", "aud", OK, f"issued to {audience} itself (its azp)"))

    client = seen["client"]
    if not client:
        out.append(Check("token", "azp", WARN, "missing: the program that signed the person in is not named"))
    elif s["allowed_clients"] and client not in s["allowed_clients"]:
        out.append(Check("token", "azp", FAIL, f"{client} is not in MCP_ALLOWED_CLIENTS ({', '.join(s['allowed_clients'])})",
                         "Add it, or sign in with a client that is named: the gateway answers 403"))
    else:
        out.append(Check("token", "azp", OK, f"signed in through {client}"
                         + ("" if s["allowed_clients"] else " (MCP_ALLOWED_CLIENTS is not set: any client passes)")))

    if not seen["sub"]:
        out.append(Check("token", kc["username_claim"], FAIL, "missing: nothing names the account",
                         "Add the built-in 'profile' scope's username mapper to the MCP client scope"))
    else:
        out.append(Check("token", kc["username_claim"], OK, seen["sub"]))

    own = seen["roles"].get(sign_in, [])
    # Which roles let a person in is the site's lists (KEYCLOAK_*_ROLES),
    # read as the endpoint reads them (``keycloak.access_of``).
    lists = keycloak.role_settings()
    counted = [r for key in ("user", "subsidiary", "admin") for r in lists[key]]
    if mcp_gateway.GATEWAY_ROLES & set(keycloak.access_of(own, lists)[0]):
        out.append(Check("token", "a role that lets the person in", OK, f"roles of {sign_in}: {', '.join(sorted(own))}"))
    else:
        out.append(Check("token", "a role that lets the person in", FAIL,
                         f"no {' or '.join(counted)} role of {sign_in} in resource_access" + (f" (it has: {', '.join(own)})" if own else ""),
                         f"The gateway answers 403 and makes no account. Either the person lacks the role, or the MCP "
                         f"client scope does not map it: Client scopes → the scope → Scope → add {sign_in}'s {' and '.join(counted)}"))

    apps = {c: r for c, r in seen["roles"].items() if c != sign_in and r}
    out.append(Check("token", "application roles", OK, (
        "; ".join(f"{c}: {', '.join(r)}" for c, r in sorted(apps.items())) if apps else "none"
    ) + " (not needed: the gateway asks Keycloak which roles the person holds)"))

    issued, expires = claims.get("iat"), claims.get("exp")
    if isinstance(issued, (int, float)) and isinstance(expires, (int, float)):
        life = int(expires - issued)
        out.append(Check("token", "lifetime", WARN if life > _LIFETIME_WARN_S else OK, f"{life} s",
                         "This token sits on a person's machine: keep the access token to minutes "
                         "(the client renews it by itself)" if life > _LIFETIME_WARN_S else ""))

    if isinstance(expires, (int, float)) and expires < time.time():
        out.append(Check("token", "exp", FAIL, f"expired {int(time.time() - expires)} s ago",
                         "Take a fresh one and run this straight away: an access token lives minutes"))

    by_claims = mcp_gateway.sign_in_refusal(seen, s)
    accepted = ""
    if not signed:
        out.append(Check("token", "the gateway's own check", SKIP,
                         "a JSON payload has no signature to check"
                         + (f"; by its claims the gateway would refuse it ({by_claims})" if by_claims else
                            "; by its claims the gateway would let it in"),
                         "Claims only. A real access token is the full test, and the only one that can be exchanged"))
    else:
        # The endpoint's own two steps, in its order: the token, then who may come in.
        payload = keycloak.decode_for(text.strip(), audience)
        refused = mcp_gateway.sign_in_refusal(payload, s) if payload is not None else None
        if payload is None:
            out.append(Check("token", "the gateway's own check", FAIL, "keycloak.decode_for refuses it: a 401",
                             "For what the lines above say; if they say nothing, it is not signed by a key "
                             "this realm publishes (scripts/keycloak_preflight.py reads the keys)"))
        elif refused is not None:
            out.append(Check("token", "the gateway's own check", FAIL, f"verified, then refused: a 403 ({refused})",
                             "For what the lines above say"))
        else:
            out.append(Check("token", "the gateway's own check", OK, f"let in as {payload['sub']}"))
            accepted = text.strip()

    if seen["sub"] and session is not None:
        out.append(_account(session, seen["sub"]))
    return out, accepted


# ---------------------------------------------------------------------------
# The person's roles in the applications, as Keycloak says
# ---------------------------------------------------------------------------

def check_roles(token: str, s: dict[str, Any]) -> tuple[list[Check], dict[str, list[str]] | None]:
    """Which roles Keycloak says the person holds in the applications, asked
    as the gateway asks. Returns the check and the roles (None: no answer)."""
    name = "the person's roles in the applications"
    if not s["client_secret"]:
        return [Check("roles", name, SKIP, "KEYCLOAK_CLIENT_SECRET is not set")], None
    held = mcp_gateway.held_roles(token)
    if held.roles is None:
        said = f"{held.error}: {held.error_description}" if held.error_description else held.error
        return [Check("roles", name, FAIL, f"Keycloak did not say ({said})",
                      mcp_gateway.exchange_hint(held.error, held.error_description)
                      or "The person is offered no application until it does; the secret check says whether the "
                         "gateway's client is accepted")], None
    apps = mcp_gateway.application_roles(held.roles, s["client_id"])
    if apps:
        return [Check("roles", name, OK, "; ".join(f"{c}: {', '.join(r)}" for c, r in sorted(apps.items())))], held.roles
    return [Check("roles", name, WARN, "none: the person will find no application's tools",
                  "Give the person a role in the application's client. If they hold one, the gateway's client cannot "
                  "see it: it needs Full scope allowed On and the built-in 'roles' scope as a default")], held.roles


# ---------------------------------------------------------------------------
# The exchange: the token an application would be sent
# ---------------------------------------------------------------------------

def check_exchange(token: str, application: str, s: dict[str, Any], username: str) -> list[Check]:
    """Ask Keycloak, as the gateway does before it forwards a tool call, for
    a token ``application`` accepts for this person, and read what is in it.
    Nothing is sent to the application, and no token is shown."""
    import jwt  # noqa: PLC0415

    name = f"for {application}"
    result = mcp_gateway.exchange(token, application)
    if not result.get("ok"):
        error, description = str(result.get("error") or ""), str(result.get("error_description") or "")
        return [Check("exchange", name, FAIL, f"not exchanged ({error}: {description})" if description else f"not exchanged ({error})",
                      mcp_gateway.exchange_hint(error, description) or "See Keycloak's words above; the secret check says whether the client itself is accepted")]
    try:
        claims = jwt.decode(result["access_token"], options={"verify_signature": False})
    except jwt.PyJWTError:
        return [Check("exchange", name, FAIL, "what Keycloak returned is not a token")]
    kc = keycloak.settings()
    out = [Check("exchange", name, OK, "Keycloak exchanged the person's token")]
    audiences = keycloak._audiences(claims)
    if audiences == [application]:
        out.append(Check("exchange", f"{name}: aud", OK, f"{application} and nothing else"))
    elif application in audiences:
        out.append(Check("exchange", f"{name}: aud", WARN, f"{audiences}: more than the application asked for",
                         "The application could pass this token on to the others. Keep the gateway's client's "
                         "scopes to what each exchange needs"))
    else:
        out.append(Check("exchange", f"{name}: aud", FAIL, f"{audiences or '(none)'}: {application} is not in it",
                         "The application will refuse the token"))
    issued_to = first_text(claims.get("azp"))
    out.append(Check("exchange", f"{name}: azp", OK if issued_to == s["client_id"] else WARN,
                     f"issued to {issued_to or '(nobody)'}"
                     + (": the application must accept a token by its aud, not require azp to be itself"
                        if issued_to == s["client_id"] else f", expected {s['client_id']}")))
    person = first_text(claims.get(kc["username_claim"]))
    out.append(Check("exchange", f"{name}: the person", OK if person == username else FAIL,
                     person if person == username else f"{person or '(nobody)'}, but the token was {username}'s",
                     "" if person == username else "The application would see another person, or none"))
    roles = keycloak._client_roles(claims)
    there = roles.get(application, [])
    out.append(Check("exchange", f"{name}: roles there", OK if there else WARN,
                     ", ".join(there) if there else "none in the token",
                     "" if there else "The application will know who it is, but not what they may do: "
                                      "the gateway's client must be able to see the application's roles "
                                      "(Full scope allowed On, 'roles' a default scope)"))
    extra = sorted(c for c, r in roles.items() if c != application and r)
    if extra:
        out.append(Check("exchange", f"{name}: other roles", WARN, f"it also carries roles of: {', '.join(extra)}",
                         "An application is told the person's roles elsewhere, the gateway's included. "
                         "Not a fault of the exchange, but more than the application needs"))
    return out


# ---------------------------------------------------------------------------
# The servers behind the gateway: the registry, and one server end to end
# ---------------------------------------------------------------------------

def _plain_http(url: str) -> bool:
    return url.startswith("http://") and not url.startswith(_LOOPBACK)


def check_registry() -> list[Check]:
    """The registry file as the gateway reads it (``mcp_servers.load``): in
    force or not, and one line per server."""
    state = mcp_servers.status()
    if state["error"]:
        kept = f"; the {state['servers']} server(s) read before it broke stay in force" if state["servers"] else ""
        return [Check("servers", "the registry file", FAIL, f"{state['path']}: {state['error']}{kept}",
                      "Correct the entry it names. A file with one bad entry is refused whole, so that a typo "
                      "never registers half of what was meant")]
    if not state["exists"]:
        return [Check("servers", "the registry file", OK,
                      f"none at {state['path']}: no server is behind the gateway, which serves its own tools only",
                      "To put one behind it, copy mcp_servers.toml.example there (docs/mcp-gateway/downstream.md)")]
    servers = mcp_servers.load()
    out = [Check("servers", "the registry file", OK,
                 f"{state['path']}: {state['servers']} registered, {state['enabled']} switched on")]
    audiences: dict[str, list[str]] = {}
    for server in servers:
        audiences.setdefault(server.audience, []).append(server.id)
        who = f"a role of {server.audience}" + (f" among {', '.join(server.roles)}" if server.roles else "")
        detail = f"{server.url}, token for {server.audience}, offered to people with {who}"
        if not server.enabled:
            out.append(Check("servers", server.id, WARN, f"switched off (enabled = false). {detail}",
                             "Nobody is offered it. --source checks it all the same, which is how to try a "
                             "server before it is switched on"))
        elif _plain_http(server.url):
            out.append(Check("servers", server.id, WARN, detail,
                             "Plain http://: the exchanged token and what the tools return cross the network "
                             "unencrypted. Use https:// unless the server is on this host"))
        else:
            out.append(Check("servers", server.id, OK, detail))
    for audience, ids in audiences.items():
        if len(ids) > 1:
            out.append(Check("servers", f"audience {audience}", WARN, f"shared by {', '.join(ids)}",
                             "Each of them is sent a token the others accept too. Fine for two endpoints of one "
                             "application; two applications should each have a Keycloak client"))
    return out


_SOURCE_FIXES = {
    mcp_downstream.UNREACHABLE: "Is the address in the registry right, and reachable from this host (DNS, firewall, "
                                "the certificate: MCP_CA_FILE names the CA of an internal one)?",
    mcp_downstream.TIMEOUT: f"The gateway gives a server {mcp_downstream.CATALOG_TIMEOUT_S:g} s to say what tools it has",
    mcp_downstream.BAD_STATUS: "The address must be the server's MCP endpoint itself (often it ends in /mcp), "
                               "not a page that redirects",
    mcp_downstream.EVENT_STREAM: "The gateway takes one JSON body per request. Switch the server's SDK to JSON "
                                 "responses (docs/mcp-gateway/downstream.md)",
    mcp_downstream.UNAUTHORIZED: "The server must accept a token whose aud is the registry's audience, signed by "
                                 "this realm, and must not require azp to be itself (the exchange check shows "
                                 "what is in the token: --exchange <audience>)",
    mcp_downstream.FORBIDDEN: "The server knew the token and refused the person: what role does it ask for?",
    mcp_downstream.TOO_LARGE: f"A tool list above {mcp_downstream.MAX_RESPONSE_BYTES // 1000} kB a page: "
                              "the server must page it (nextCursor)",
}


def _read_catalog(server: mcp_servers.Server, token: str) -> mcp_downstream.Catalog:
    """The gateway's own two reads of a server, from a script: a loop for
    the one call, and the client closed with it."""
    async def read() -> mcp_downstream.Catalog:
        try:
            return await mcp_downstream.fetch_catalog(server, token)
        finally:
            await mcp_downstream.aclose()
    return asyncio.run(read())


def check_source(token: str, server_id: str, roles: dict[str, list[str]]) -> list[Check]:
    """One registered server the whole way a tool call goes, short of the
    call: is this person offered it, does Keycloak exchange their token for
    its audience, and does the server answer the gateway's two reads with
    that token. No tool is called, and no token is shown."""
    name = f"{server_id}"
    server = mcp_servers.get(server_id)
    if server is None:
        known = ", ".join(s.id for s in mcp_servers.load()) or "none"
        return [Check("source", name, FAIL, f"not in the registry (registered: {known})",
                      "--source takes the id of a [servers.<id>] entry of mcp_servers.toml")]
    out = []
    if not server.enabled:
        out.append(Check("source", f"{name}: switched on", WARN, "no (enabled = false): checked all the same",
                         "Set enabled = true once the lines below are ok; the gateway reads the file again by itself"))
    held = roles.get(server.audience) or []
    if not mcp_gateway.may_use(server, roles):
        wanted = f"one of {', '.join(server.roles)}" if server.roles else "any role"
        return out + [Check(
            "source", f"{name}: this person", FAIL,
            f"holds {', '.join(held) if held else 'no role'} of {server.audience}, and the registry asks for {wanted}",
            "The gateway does not offer them this server, and answers as if it did not exist. Give the person "
            f"a role of the client {server.audience} in Keycloak; the gateway sees it within "
            f"{mcp_gateway.ROLES_TTL_S:g} s. The server was asked nothing")]
    out.append(Check("source", f"{name}: this person", OK, f"is offered it ({', '.join(held)} of {server.audience})"))

    result = mcp_gateway.exchange(token, server.audience)
    if not result.get("ok"):
        error, description = str(result.get("error") or ""), str(result.get("error_description") or "")
        return out + [Check("source", f"{name}: the exchange", FAIL,
                            f"not exchanged ({error}: {description})" if description else f"not exchanged ({error})",
                            mcp_gateway.exchange_hint(error, description) or f"--exchange {server.audience} says more of it")]
    out.append(Check("source", f"{name}: the exchange", OK, f"Keycloak gave a token for {server.audience}"))

    try:
        catalog = _read_catalog(server, result["access_token"])
    except mcp_downstream.Failure as failure:
        words = mcp_downstream.KIND_WORDS.get(failure.kind, failure.kind)
        return out + [Check("source", f"{name}: the server", FAIL, f"{server.url}: {words}",
                            _SOURCE_FIXES.get(failure.kind, "See the server's own log for this request"))]
    except Exception as exc:
        return out + [Check("source", f"{name}: the server", FAIL, f"{server.url}: {type(exc).__name__}")]

    count = len(catalog.tools)
    if not count:
        out.append(Check("source", f"{name}: the server", WARN, "answered, and lists no tool for this person",
                         "A server may list by role: is that what this person should see?"))
    else:
        names = ", ".join(tool.name for tool in catalog.tools[:8]) + (", ..." if count > 8 else "")
        out.append(Check("source", f"{name}: the server", OK, f"answered with {count} tool(s): {names}"))
    if catalog.dropped:
        out.append(Check("source", f"{name}: tools left out", WARN,
                         f"{catalog.dropped} of what it listed cannot be offered",
                         "A tool needs a name of letters, digits, _ . - (at most 100 characters) that no other "
                         "tool of the server has, and an input schema that is not enormous; at most "
                         f"{mcp_downstream.MAX_TOOLS} tools a server"))
    bare = [tool.name for tool in catalog.tools if not tool.description]
    if bare:
        out.append(Check("source", f"{name}: descriptions", WARN,
                         f"{len(bare)} tool(s) say nothing of what they do: {', '.join(bare[:8])}",
                         "A tool is found by its name and description: one without is found by its name alone"))
    title = server.title or catalog.title or server.id
    description = server.description or catalog.description
    out.append(Check(
        "source", f"{name}: what a model is told", OK if description else WARN,
        f"{title}: {description}" if description else f"{title}, and nothing of what is in it",
        "" if description else "Give it a description (and keywords) in the registry, or have the server say it in "
                                "its instructions: it is what a model picks a data source by"))
    return out


# ---------------------------------------------------------------------------
# All of it
# ---------------------------------------------------------------------------

def check_setup(s: dict[str, Any], url: str = "") -> list[Check]:
    """What the sign-in and the exchange depend on, without anyone's token:
    the settings, the realm, the secret, the Keycloak clients, the endpoint
    as people reach it."""
    checks = check_settings(s)
    if not s["issuer"]:
        return checks
    checks += check_realm(s)
    checks += check_secret(s)

    ob = offboarding.settings()
    missing = offboarding.missing_settings(ob)
    if missing:
        checks.append(Check("clients", "Keycloak's clients", SKIP, "not set: " + ", ".join(missing),
                            "The client checks read Keycloak with the leaver check's read-only client "
                            "(plus realm-management → view-clients). The token check does not need it"))
    else:
        try:
            with offboarding._http(ob) as http:
                headers = offboarding.sign_in(http, ob)
                checks += check_clients(http, offboarding.admin_url(ob["realm_url"]), headers, s)
        except (offboarding.OffboardingError, httpx.HTTPError) as exc:
            checks.append(Check("clients", "Keycloak's clients", SKIP, f"not read: {type(exc).__name__}"))

    url = url or s["public_url"]
    if url:
        checks += check_endpoint(url, s)
    else:
        checks.append(Check("endpoint", "the address people configure", SKIP, "not given",
                            "Pass --url https://<gateway>/mcp (or set MCP_PUBLIC_URL): the check that nginx "
                            "answers a 401 and not the web sign-in"))
    return checks


class Busy(Exception):
    """This worker is already running the checks."""


# The panel's run: a thread of its own, one run at a time. The checks wait
# for Keycloak, and must not do it on the threads that authenticate requests.
_PANEL_WAIT_S = 60.0
_panel_threads = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-check")
_panel_running = False


def _panel_done(_future: Any) -> None:
    global _panel_running
    _panel_running = False


async def setup_for_panel() -> list[Check]:
    """``check_setup`` for the admin's *Sign-in check*. Raises ``Busy``
    while a run is under way; one that takes over ``_PANEL_WAIT_S`` is said
    to, and ends by its own timeouts."""
    global _panel_running
    if _panel_running:
        raise Busy
    _panel_running = True
    try:
        future = asyncio.get_running_loop().run_in_executor(_panel_threads, lambda: check_setup(mcp_gateway.settings()))
    except BaseException:
        _panel_running = False
        raise
    future.add_done_callback(_panel_done)
    try:
        return await asyncio.wait_for(asyncio.shield(future), _PANEL_WAIT_S)
    except asyncio.TimeoutError:
        return [Check("realm", "the checks", FAIL, f"not finished after {_PANEL_WAIT_S:g} s",
                      "Keycloak or the gateway's public address answers very slowly from this host")]


def run(
    session: Session | None = None, *, token_text: str = "", applications: list[str] | None = None, url: str = "",
    sources: list[str] | None = None,
) -> list[Check]:
    """Every check that can be made from here, in the order they depend on
    each other. Reads only."""
    s = mcp_gateway.settings()
    checks = check_setup(s, url)
    if not s["issuer"]:
        return checks
    checks += check_registry()

    applications = applications or []
    sources = sources or []
    roles: dict[str, list[str]] | None = None
    if not token_text:
        checks.append(Check(
            "token", "a real access token", SKIP, "none given",
            "The one end-to-end test: sign in with the MCP client (docs/mcp-gateway/keycloak.md) and pass "
            "the access token with --token FILE; add --exchange <application> to see what that application would "
            "be sent, and --source <id> to ask a registered server for its tools with it",
        ))
        return checks
    token_checks, accepted = check_token(token_text, s, session)
    checks += token_checks
    if accepted:
        role_checks, roles = check_roles(accepted, s)
        checks += role_checks
    if not applications:
        checks.append(Check("exchange", "an application", SKIP, "none named",
                            "Add --exchange <the application's Keycloak client id>, once for each"))
    elif not accepted:
        checks.append(Check("exchange", "an application", SKIP,
                            "the token is not one the gateway lets in, so nothing was asked of Keycloak"))
    else:
        claims, _ = _unverified_claims(accepted)
        username = first_text((claims or {}).get(keycloak.settings()["username_claim"]))
        for application in applications:
            checks += check_exchange(accepted, application, s, username)

    if not sources:
        if mcp_servers.load():
            checks.append(Check("source", "a registered server", SKIP, "none named",
                                "Add --source <id of a [servers.<id>] entry>, once for each: the exchange and the "
                                "server's own answer, with this person's token"))
    elif not accepted:
        checks.append(Check("source", "a registered server", SKIP,
                            "the token is not one the gateway lets in, so nothing was asked of Keycloak or of a server"))
    elif roles is None:
        checks.append(Check("source", "a registered server", SKIP,
                            "Keycloak did not say which roles the person holds, so no server was asked"))
    else:
        for source in sources:
            checks += check_source(accepted, source, roles)
    return checks
