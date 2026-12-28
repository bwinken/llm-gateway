"""What a person's dashboard says of the MCP gateway (beta), as data: how to
connect, which applications' tools they are offered, and the registered
servers they look after.

Only while the MCP gateway is served (``mcp_gateway.unavailable_reason``):
otherwise ``for_dashboard`` is None and the page does not mention it.

Two different questions, never mixed:

- *what may this person use* is ``mcp_gateway.servers_for``, by the roles
  their web sign-in's token carries: it is issued to the gateway's own
  client, so they are what Keycloak would answer that client
  (``mcp_gateway.held_roles``), as of the sign-in. An application they hold no role in is not
  named here either.
- *what does this person look after* is the registry's ``owners`` (an admin
  assigns it). It lets them see that entry and run its two checks with their
  own sign-in (``owned``), and gives nothing else: not the tools, not a role
  in the application, not a change to the entry or its switch.

Reads what the worker has; asks no server and exchanges no token. Knows no
request and no template: it is handed the ``Authorization`` header's text.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from app.core import keycloak
from app.core.logger import logger
from app.services import mcp_gateway, mcp_servers

# The realm's public client for the tools on people's machines
# (docs/mcp-gateway/keycloak.md), where MCP_ALLOWED_CLIENTS names no other.
TOOLS_CLIENT = "llm_gateway_tools"


def signed_in_caller(authorization: str | None) -> tuple[mcp_gateway.Caller | None, str]:
    """The person signed in to a page, as the MCP gateway would see them:
    their own sign-in's token, read by the endpoint's own check
    (``keycloak.decode_for``). None with the reason where there is no such
    token. Blocking (the realm's keys may be read over HTTP): never called
    on the event loop."""
    s = mcp_gateway.settings()
    reason = mcp_gateway.unavailable_reason(s)
    if reason is not None:
        return None, f"The MCP gateway is not served here ({reason}), so only the address was asked."
    scheme, _, token = (authorization or "").partition(" ")
    token = token.strip()
    payload = keycloak.decode_for(token, s["client_id"]) if scheme.lower() == "bearer" and token else None
    if payload is None:
        return None, "Your sign-in's token could not be read as one of the gateway's client, so only the address was asked."
    return mcp_gateway.caller_from(payload, token), ""


def tools_client(s: dict[str, Any]) -> str:
    """The Keycloak client a person's program signs in with."""
    allowed = [name for name in s["allowed_clients"] if name != s["client_id"]]
    return allowed[0] if allowed and TOOLS_CLIENT not in allowed else TOOLS_CLIENT


def owned(username: str, server_id: str) -> mcp_servers.Server | None:
    """The registered server ``server_id`` when ``username`` looks after it
    and the MCP gateway is served. None otherwise, whatever the reason: a
    person is not told of a server that is not theirs."""
    if not mcp_gateway.is_enabled():
        return None
    server = mcp_servers.get(server_id)
    return server if server is not None and username in server.owners else None


def for_dashboard(username: str, authorization: str | None, base_url: str) -> dict[str, Any] | None:
    """The dashboard's *MCP* section, or None when it has none. Never raises:
    a beta must not be able to take the dashboard down."""
    try:
        s = mcp_gateway.settings()
        if mcp_gateway.unavailable_reason(s) is not None:
            return None
        caller, _why_not = signed_in_caller(authorization)
        # Only a token issued to the gateway's client says what the person
        # holds in the applications; a page does not wait for Keycloak.
        caller = replace(caller, applications=caller.roles) if caller and caller.client == s["client_id"] else None
        offered = [mcp_gateway.source_of(server) for server in mcp_gateway.servers_for(caller)] if caller else []
        return {
            "url": mcp_gateway.resource_url(base_url, s),
            "client": tools_client(s),
            "name": s["client_name"],
            # Whether the token said what the person may use; False is "not known", not "nothing".
            "known": caller is not None,
            "sources": [{"id": one.id, "title": one.title, "description": one.description} for one in offered],
            "owned": [
                {"id": server.id, "title": server.title, "url": server.url, "audience": server.audience,
                 "roles": ", ".join(server.roles), "enabled": server.enabled}
                for server in mcp_servers.load() if username in server.owners
            ],
        }
    except Exception as exc:
        logger.warning("Dashboard: MCP section left out | user={} error={}", username, type(exc).__name__)
        return None


class Busy(Exception):
    """A check of this server is already running on this worker."""


_checking: set[str] = set()


@contextmanager
def one_check(server_id: str) -> Iterator[None]:
    """One owner's check of a server at a time on a worker (``Busy``
    otherwise): a check is several requests to the application and an
    exchange at Keycloak, and the button is a person's, not an admin's."""
    if server_id in _checking:
        raise Busy
    _checking.add(server_id)
    try:
        yield
    finally:
        _checking.discard(server_id)
