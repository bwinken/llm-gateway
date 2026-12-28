#!/usr/bin/env python3
"""Check what the MCP gateway (``POST /mcp``, beta) depends on.

Run it on the gateway host with the ``MCP_*`` and ``KEYCLOAK_*`` settings in
``.env`` (the secret for the exchange is ``KEYCLOAK_CLIENT_SECRET``), before a real client is tried and again whenever one does not get
through. Nothing is written (not the database, not Keycloak, not a setting),
the endpoint is never called with a token, and no tool of a server is ever
called. It reads:

- the settings, and whether the gateway would serve the endpoint with them;
- what the realm publishes for an MCP client (where its endpoints are found,
  PKCE, the token-exchange grant);
- whether Keycloak accepts the gateway's client and its secret;
- with the leaver check's client (``OFFBOARDING_KEYCLOAK_*`` plus
  ``view-clients``): the gateway's client and the clients people sign in with;
- the address people will configure (``--url``, or ``MCP_PUBLIC_URL``),
  without a credential: a 401 that names the sign-in metadata, not a
  redirect to the web sign-in;
- with ``--token``: one person's access token for the gateway's client (MCP
  has no client of its own), claim by claim and by the gateway's own check;
- with it, which roles Keycloak says that person holds in the applications,
  asked as the gateway asks (the token need not carry them);
- with ``--exchange``: whether Keycloak exchanges that token for one the
  named application accepts, and what is in it;
- the registry of the MCP servers behind the gateway (``mcp_servers.toml``);
- with ``--source``: one registered server the whole way a tool call goes,
  short of calling a tool: whether that person is offered it, the exchange,
  and the server's own answer to ``initialize`` and ``tools/list`` with the
  exchanged token. A server that is switched off (``enabled = false``) is
  checked all the same: that is how to try one before people are offered it.

Usage:
    uv run python scripts/mcp_preflight.py
    uv run python scripts/mcp_preflight.py --url https://gateway.example.com/mcp
    uv run python scripts/mcp_preflight.py --token token.txt        # or: --token -   (read from stdin)
    uv run python scripts/mcp_preflight.py --token token.txt --exchange app-a --exchange app-b
    uv run python scripts/mcp_preflight.py --token token.txt --source orders   # a [servers.orders] entry

``--token`` takes a file holding an access token a person got by signing in
with the MCP client, or the JSON that the admin console shows under Clients
→ Client scopes → Evaluate → Generated access token (claims only: it cannot
be exchanged). Give it as a file or on stdin, never as an argument: a token
on the command line stays in the shell's history. No token is printed.

Keycloak's certificate and how the gateway's client signs people in are
``scripts/keycloak_preflight.py``'s.

Exit status: 0 when nothing failed, 1 otherwise.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlmodel import Session  # noqa: E402

from app.core.database import engine  # noqa: E402
from app.services import mcp_preflight as preflight  # noqa: E402

_MARK = {
    preflight.OK: "  ok  ", preflight.WARN: " WARN ", preflight.FAIL: " FAIL ",
    preflight.SKIP: " skip ", preflight.TODO: " todo ",
}
_AREAS = {
    "settings": "Settings (.env)",
    "realm": "What the realm publishes",
    "secret": "The gateway's client and its secret",
    "clients": "The Keycloak clients",
    "endpoint": "The endpoint, without a credential",
    "token": "A real token",
    "roles": "The person's roles in the applications, as Keycloak says",
    "exchange": "The exchange for an application",
    "servers": "The MCP servers behind the gateway (mcp_servers.toml)",
    "source": "A registered server, as far as its tool list",
}


def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight for the MCP gateway (beta). Reads only.")
    parser.add_argument("--token", metavar="FILE",
                        help="A file with one person's access token for the gateway's client, or the JSON payload "
                             "from Evaluate ('-' = stdin).")
    parser.add_argument("--exchange", metavar="CLIENT_ID", action="append", default=[],
                        help="An application's Keycloak client id: ask Keycloak for the token it would be sent "
                             "(needs --token with a real token). May be given several times.")
    parser.add_argument("--source", metavar="ID", action="append", default=[],
                        help="The id of a server in mcp_servers.toml: exchange the token for its audience and ask "
                             "the server what tools it has (needs --token with a real token; no tool is called). "
                             "May be given several times.")
    parser.add_argument("--url", metavar="URL", default="",
                        help="The address people configure in their MCP client (default: MCP_PUBLIC_URL).")
    args = parser.parse_args()

    token_text = ""
    if args.token:
        try:
            token_text = sys.stdin.read() if args.token == "-" else Path(args.token).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"--token: {exc}")
            return 1

    # The one database read is the token's account, and it says so itself
    # when the database cannot be reached: the rest does not depend on it.
    with Session(engine) as session:
        checks = preflight.run(session, token_text=token_text, applications=args.exchange, url=args.url,
                               sources=args.source)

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
