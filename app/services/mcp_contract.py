"""Whether a registered MCP server keeps to the contract the gateway gives its
team (``docs/mcp-gateway/downstream.md``, *要求*): an admin's *Check contract*
on the MCP servers card.

*Test connection* (``mcp_gateway.try_source``) says whether the server works
for the gateway today. This says whether it is built as asked, point by point
under the contract's own numbers, which finds what works today and breaks
later: a server that takes a request without a token, or that needs an
``initialize`` before anything else.

Asked, all of them reads (``mcp_downstream.ask``: ``initialize`` and
``tools/list``, never ``tools/call``, since a tool may write):

- ``tools/list`` without a token, which it must refuse with a 401;
- the same with a token whose signature is spoilt (2), likewise;
- ``tools/list`` with the token Keycloak exchanged for the admin, before any
  ``initialize`` (4);
- ``initialize``, then ``tools/list`` to its last page, as the gateway reads
  its catalogue.

What no read can show is said, never passed over: ``MANUAL`` names each such
point as something to ask the team. Keeps nothing, and no token, address or
exception's text is in what it returns.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from app.services import mcp_downstream, mcp_gateway, mcp_servers
from app.services.mcp_downstream import Asked

# The whole check, however many pages the server has.
TOTAL_S = 40.0
# A read that takes longer than this is near the gateway's limit.
SLOW_S = mcp_downstream.CATALOG_TIMEOUT_S / 2
_NAMED = 8
_CJK = re.compile(r"[㐀-鿿]")

# The contract's points, by its numbers.
POINTS = {
    1: "Remote MCP over Streamable HTTP",
    2: "Checks the Keycloak token",
    3: "Decides for itself what data a person may see",
    4: "Stateless",
    5: "Tools only, the same list for everyone",
    6: "Takes connections from the gateway only",
    7: "Says what it is and what its tools do",
    8: "Answers in time",
    9: "Checks the arguments itself",
    10: "Tool names stay",
    11: "One JSON answer per request",
    12: "Says when nothing was found or access is missing",
    13: "Short results",
    14: "Tool names and their number",
}

# What a check from here cannot see: (point, what to ask the team).
MANUAL = (
    (2, "That a token of another application (its aud is not this server's) and an expired one are a 401, and that azp "
        "is not required to be the server itself."),
    (3, "Two people with different rights get different data from the same tool."),
    (5, "Two people are listed the same tools: this check saw the list of one."),
    (6, "The network lets only the gateway's hosts connect: try the address from another machine."),
    (9, "A call with a wrong argument is a tool error that names the field."),
    (10, "The gateway's admin is told before a tool is renamed or taken out."),
    (12, "A record the person may not see is a tool error (isError) that says so, not an empty success."),
    (13, "A broad question is paged or refused with a hint to narrow it, and stays under 1 MB."),
)

_FIX_401 = ("Every request must carry a token the server verifies (signature, issuer, expiry, its own client in aud); "
            "one that does not is an HTTP 401.")


def _listed(names: list[str]) -> str:
    shown = ", ".join(names[:_NAMED])
    return shown + (f" and {len(names) - _NAMED} more" if len(names) > _NAMED else "")


def _words(asked: Asked) -> str:
    said = mcp_downstream.KIND_WORDS.get(asked.kind, asked.kind)
    return said + (f" ({asked.error})" if asked.error else "") + (f": {asked.message}" if asked.message else "")


def _spoilt(token: str) -> str:
    """The token with another signature: everything it says is right, and
    nobody signed it. "" when it has no signature to spoil."""
    head, dot, signature = token.rpartition(".")
    if not dot or not signature:
        return ""
    return f"{head}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}"


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


class _Check:
    def __init__(self, server: mcp_servers.Server) -> None:
        self.server = server
        self.steps: list[dict[str, Any]] = []
        self.slowest = 0.0
        self.complete = False

    def say(self, point: int, state: str, text: str, fix: str = "") -> None:
        self.steps.append({"point": point, "title": POINTS[point], "state": state, "text": text,
                           **({"fix": fix} if fix else {})})

    async def ask(self, token: str, method: str, params: dict | None = None) -> Asked:
        asked = await mcp_downstream.ask(self.server, token, method, params)
        self.slowest = max(self.slowest, asked.seconds)
        return asked

    def _no_answer(self, asked: Asked) -> bool:
        """Said, when there was no answer to go by."""
        if asked.kind == mcp_downstream.TIMEOUT:
            self.say(8, "fail", f"No answer within {mcp_downstream.CATALOG_TIMEOUT_S:g} s.")
        elif asked.kind == mcp_downstream.UNREACHABLE:
            self.say(1, "fail", f"The address was not reached ({asked.error}).",
                     "The url of the entry, the network path from this host, the certificate (MCP_CA_FILE names a company CA).")
        else:
            return False
        return True

    def refusal(self, asked: Asked, of: str) -> None:
        """How it answered a request it must refuse."""
        if asked.status == 401:
            self.say(2, "ok", f"Refuses {of} (HTTP 401).")
        elif asked.status == 200 and asked.kind != mcp_downstream.RPC_ERROR:
            self.say(2, "fail", f"Answered {of}, which it must refuse.", _FIX_401)
        else:
            self.say(2, "warn", f"Did not serve {of}, but answered HTTP {asked.status} and not 401.",
                     "The gateway asks Keycloak for a new token only on a 401: with any other answer an expired token stays a failure.")

    def broken(self, asked: Asked, what: str) -> None:
        """A read with a good token that did not work, under the point it breaks."""
        if self._no_answer(asked):
            return
        kind = asked.kind
        if kind == mcp_downstream.UNAUTHORIZED:
            self.say(2, "fail", "Refused the token Keycloak issued for it (HTTP 401).",
                     f"It must accept a token of this realm whose aud is '{self.server.audience}', and must not require azp to be itself.")
        elif kind in (mcp_downstream.EVENT_STREAM, mcp_downstream.NOT_JSON):
            self.say(11, "fail", f"{what}: {_words(asked)}.", "Switch its SDK to JSON responses (for the Python SDK: json_response).")
        else:
            self.say(1, "fail", f"{what}: {_words(asked)}.", "The server's own log for this request says why.")

    async def without_a_good_token(self) -> bool:
        asked = await self.ask("", "tools/list")
        if self._no_answer(asked):
            return False
        self.refusal(asked, "a request without a token")
        return True

    async def with_a_token(self, token: str) -> None:
        spoilt = _spoilt(token)
        if spoilt:
            asked = await self.ask(spoilt, "tools/list")
            if self._no_answer(asked):
                return
            self.refusal(asked, "a token with a wrong signature")

        first = await self.ask(token, "tools/list")
        if first.result is None and first.kind in (
            mcp_downstream.UNREACHABLE, mcp_downstream.TIMEOUT, mcp_downstream.UNAUTHORIZED,
            mcp_downstream.EVENT_STREAM, mcp_downstream.NOT_JSON,
        ):
            return self.broken(first, "tools/list")
        info = await self.ask(token, "initialize", mcp_downstream.initialize_params())
        if info.result is None:
            return self.broken(info, "initialize")
        items, last = await self.pages(token)
        if last.result is None:
            if first.result is not None or last.kind != first.kind:
                return self.broken(last, "tools/list")
            # Refused both times: a session it wants is the usual reason.
            if info.session:
                self.say(4, "fail", f"tools/list was refused, and initialize opened a session (Mcp-Session-Id): {_words(last)}.",
                         "The gateway keeps no session. Switch its SDK to stateless HTTP (for the Python SDK: stateless_http).")
                return None
            return self.broken(last, "tools/list")

        self.say(1, "ok", "Answers initialize and tools/list at the registered address.")
        self.say(11, "ok", "Each answer was one JSON body.")
        self.stateless(first, info)
        self.identity(info.result)
        self.tools(items, first)
        self.describes(info.result, items)
        self.complete = True

    async def pages(self, token: str) -> tuple[list[Any], Asked]:
        """Every listed item as it came, and the last answer."""
        items: list[Any] = []
        cursor: Any = ""
        asked = Asked()
        for _page in range(mcp_downstream.MAX_PAGES):
            asked = await self.ask(token, "tools/list", {"cursor": cursor} if cursor else {})
            if asked.result is None:
                return items, asked
            page = asked.result.get("tools")
            if not isinstance(page, list):
                return items, Asked(asked.status, None, mcp_downstream.BAD_ANSWER)
            items += page
            cursor = asked.result.get("nextCursor")
            if not isinstance(cursor, str) or not cursor or len(items) > mcp_downstream.MAX_TOOLS:
                return items, asked
        self.say(14, "warn", f"The tool list goes on after {mcp_downstream.MAX_PAGES} pages: the gateway reads no further.")
        return items, asked

    def stateless(self, first: Asked, info: Asked) -> None:
        if first.result is None:
            self.say(4, "fail", f"Refused a tools/list that no initialize came before, and took one after it: {_words(first)}.",
                     "Each request must stand alone: two of one person can come from two workers of the gateway.")
        elif info.session:
            self.say(4, "warn", "Works without a session, but opens one (Mcp-Session-Id), which the gateway never sends back or closes.",
                     "Switch its SDK to stateless HTTP, or the sessions pile up in the server.")
        else:
            self.say(4, "ok", "Lists its tools without an initialize before, and opens no session.")

    def identity(self, info: dict) -> None:
        version = info.get("protocolVersion")
        if version != mcp_downstream.PROTOCOL_VERSION:
            self.say(1, "warn", f"Answers protocol version {_text(version)[:40] or '(none)'}; the gateway speaks {mcp_downstream.PROTOCOL_VERSION}.",
                     "It works as long as the server accepts that version's header on the requests that follow. Update its SDK.")
        capabilities = info.get("capabilities")
        if not isinstance(capabilities, dict) or "tools" not in capabilities:
            self.say(5, "warn", "initialize does not announce tools among its capabilities.")
            return
        others = [name for name in ("resources", "prompts") if name in capabilities]
        self.say(5, "ok", "Offers tools." + (
            f" It also announces {' and '.join(others)} (many SDKs always do): the gateway passes on tools only." if others else ""))

    def tools(self, items: list[Any], first: Asked) -> None:
        names = [item["name"] for item in items if isinstance(item, dict) and isinstance(item.get("name"), str)]
        faults = 0
        for item in items:
            fault = mcp_downstream.tool_fault(item)
            if fault:
                faults += 1
                if faults <= _NAMED:
                    name = _text(item.get("name"))[:60] if isinstance(item, dict) else ""
                    self.say(14, "fail", f"Left out by the gateway: {name or 'a tool without a name'}: {fault}.")
        twice = sorted({name[:100] for name in names if names.count(name) > 1})
        if twice:
            self.say(14, "fail", f"Listed more than once: {_listed(twice)}.", "The gateway takes the first of each name.")
        if len(items) > mcp_downstream.MAX_TOOLS:
            self.say(14, "fail", f"Lists more than {mcp_downstream.MAX_TOOLS} tools: the gateway takes no more.")
        if not items:
            self.say(14, "warn", "Lists no tool.", "A server that lists by role breaks point 5: everyone must be listed the same.")
        elif not (faults or twice or len(items) > mcp_downstream.MAX_TOOLS):
            self.say(14, "ok", f"{len(items)} tool{'' if len(items) == 1 else 's'}, every name usable.")
        again = first.result.get("tools") if first.result else None
        if isinstance(again, list) and not first.result.get("nextCursor"):
            before = {item.get("name") for item in again if isinstance(item, dict) and isinstance(item.get("name"), str)}
            if before != set(names):
                self.say(5, "fail", "Listed other tools a moment later, to the same person.",
                         "The gateway keeps one list for everyone, for ten minutes.")

    def describes(self, info: dict, items: list[Any]) -> None:
        own = info.get("serverInfo") if isinstance(info.get("serverInfo"), dict) else {}
        said = True
        if not (self.server.title or _text(own.get("title"))):
            said = False
            self.say(7, "warn", "No title: neither serverInfo.title nor the registry gives one.")
        about = self.server.description or _text(info.get("instructions"))
        if not about:
            said = False
            self.say(7, "warn", "Says nothing of what data it has: no instructions, and no description in the registry.",
                     "One or two sentences: what is here, and which questions belong here. A model picks a source by it.")
        tools = [item for item in items if not mcp_downstream.tool_fault(item)]
        bare = [tool["name"] for tool in tools if not _text(tool.get("description"))]
        if bare:
            said = False
            self.say(7, "fail", f"No description: {_listed(bare)}.", "A model finds a tool by searching the descriptions.")
        words = " ".join([about, *self.server.keywords, *(_text(tool.get("description")) for tool in tools)])
        if tools and not _CJK.search(words):
            said = False
            self.say(7, "warn", "No Chinese in any description or keyword: a question asked in Chinese may find none of its tools.",
                     "Use the words people use, in both languages, or add keywords to the entry.")
        if said:
            self.say(7, "ok", "It and all its tools are described, with Chinese words to search by. Read them yourself all the same.")
        loose = [tool["name"] for tool in tools
                 if not isinstance(tool.get("inputSchema"), dict) or tool["inputSchema"].get("type") != "object"]
        if loose:
            self.say(9, "warn", f"No input schema of type object: {_listed(loose)}.", "A model learns the arguments from it.")
        unsaid = [tool["name"] for tool in tools if tool["name"] not in loose and any(
            not (isinstance(field, dict) and _text(field.get("description")))
            for field in _fields(tool["inputSchema"]))]
        if unsaid:
            self.say(9, "warn", f"Arguments without a description: {_listed(unsaid)}.",
                     "Say what each one holds and its format: the client does not check them for the model.")


def _fields(schema: dict) -> list[Any]:
    properties = schema.get("properties")
    return list(properties.values()) if isinstance(properties, dict) else []


async def check(server: mcp_servers.Server, caller: mcp_gateway.Caller | None, why_not: str = "") -> dict[str, Any]:
    """The contract, point by point, for one registered server, switched on
    or not: ``steps`` of ``{point, title, state, text[, fix]}`` (``ok`` /
    ``warn`` / ``fail``), ``access`` (the steps ``role`` and ``exchange`` of
    ``mcp_gateway.token_to_try``: without a token only the first request is
    made), ``manual`` (what to ask the team), ``ok`` (nothing failed) and
    ``complete`` (everything a read can show was looked at). Never raises."""
    run = _Check(server)
    access: list[dict[str, str]] = []

    async def go() -> None:
        if not await run.without_a_good_token():
            return
        token, how = await mcp_gateway.token_to_try(server, caller, why_not)
        access.extend(how)
        if token:
            await run.with_a_token(token)

    try:
        await asyncio.wait_for(go(), TOTAL_S)
    except asyncio.TimeoutError:
        run.say(8, "fail", f"The check was not finished after {TOTAL_S:g} s.")
    except Exception as exc:
        run.say(1, "fail", f"The check stopped at an answer it could not read ({type(exc).__name__}).")
        run.complete = False
    if run.complete:
        if run.slowest > SLOW_S:
            run.say(8, "warn", f"The slowest answer took {run.slowest:.1f} s; the gateway waits {mcp_downstream.CATALOG_TIMEOUT_S:g} s for each.")
        else:
            run.say(8, "ok", f"Each answer came within {max(run.slowest, 0.1):.1f} s. How long its tools take was not tried.")
        if server.url.startswith("http://"):
            run.say(1, "warn", "Plain http://: the token and the data cross the network unencrypted.")
    return {
        "id": server.id,
        "ok": not any(step["state"] == "fail" for step in (*run.steps, *access)),
        "complete": run.complete,
        "access": access,
        "steps": sorted(run.steps, key=lambda step: step["point"]),
        "manual": [{"point": point, "title": POINTS[point], "text": text} for point, text in MANUAL],
    }
