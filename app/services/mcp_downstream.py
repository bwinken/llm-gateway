"""What the MCP gateway (beta) sends to a registered MCP server, and what it
keeps of the answers. The registry is ``mcp_servers``; who may use which
server, and what a client is told, is ``mcp_gateway``'s.

Three requests reach a server, each a POST of one JSON-RPC message to the
address the admin registered, carrying the token Keycloak exchanged for the
person (its audience is that application; the person's own token never
leaves the gateway):

    initialize    when the server's catalogue is fetched (about every ten
    tools/list    minutes per worker, with the token of whoever searched)
    tools/call    each call of one of its tools, with the caller's token

Per worker, in memory:

- the exchanged tokens, per person and application, until shortly before
  they expire (bounded; dropped when a server refuses one);
- each server's catalogue (its tools, and what it says of itself), shared by
  everyone who may use it; one that cannot be refreshed stays in use;
- per server: how many calls are in flight (a full server is not queued
  for), how many failed in a row (after a few it is left alone for a
  moment), and how the last fetch and the last call went, for the admin's
  *Status* tab.

A call is sent once: never again after a timeout (the tool may have run),
and a second time only when the server refused the token (a 401: it ran
nothing). Everything that goes wrong is an ``Outcome`` with a kind, never an
exception: what a model is told is the gateway's sentence for that kind.

Servers have a client and a connection pool of their own, so a slow one
takes nothing from the model API. Knows no request, no router, no account
and no billing; never logs a token, an argument, a result, an address or an
exception's text.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import ssl
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from app.core.api_versions import GATEWAY_VERSION
from app.core.logger import logger
from app.services.mcp_servers import Server

PROTOCOL_VERSION = "2025-11-25"
CLIENT_NAME = "llm-gateway"

# The catalogue.
CATALOG_TTL_S = 600.0
# A server whose catalogue could not be fetched is not asked again this soon.
CATALOG_RETRY_S = 30.0
CATALOG_TIMEOUT_S = 5.0
# One server's whole fetch (the exchange, ``initialize``, every page).
CATALOG_TOTAL_S = 20.0
# One search waits this long for catalogues, however many are due; what is
# still being fetched then is there for the next search.
LOAD_BUDGET_S = 10.0
LOAD_CONCURRENCY = 4
MAX_TOOLS = 300
MAX_PAGES = 10
_TOOL_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,100}")
_TOOL_TITLE_MAX = 120
_TOOL_DESCRIPTION_MAX = 2000
_TOOL_SCHEMA_MAX = 20_000
_SOURCE_TITLE_MAX = 80
_SOURCE_DESCRIPTION_MAX = 300

# A call.
MAX_RESPONSE_BYTES = 1_000_000
PER_SERVER_CALLS = 8
BREAKER_FAILURES = 5
BREAKER_PAUSE_S = 30.0
_CONNECT_TIMEOUT_S = 5.0
_MESSAGE_MAX = 300

# The exchanged tokens.
TOKEN_MARGIN_S = 30.0
TOKEN_CACHE_MAX = 2000

# Why something did not work. What the server said of itself:
UNREACHABLE = "unreachable"          # no connection (refused, DNS, TLS)
TIMEOUT = "timeout"
SERVER_ERROR = "server_error"        # a 5xx
BAD_STATUS = "bad_status"            # any other status that is not 200
UNAUTHORIZED = "unauthorized"        # a 401: the token was not accepted
FORBIDDEN = "forbidden"              # a 403
NOT_JSON = "not_json"
EVENT_STREAM = "event_stream"        # it answered with a stream, not one JSON body
BAD_ANSWER = "bad_answer"            # JSON, but not a JSON-RPC answer
TOO_LARGE = "too_large"
RPC_ERROR = "rpc_error"              # its own JSON-RPC error (no such tool, ...)
# What the gateway decided before asking it:
PAUSED = "paused"
BUSY = "busy"
# Keycloak, not the server:
EXCHANGE_REFUSED = "exchange_refused"
EXCHANGE_UNAVAILABLE = "exchange_unavailable"

# The failures that say the server itself is not working.
_BREAKING = frozenset({UNREACHABLE, TIMEOUT, SERVER_ERROR, BAD_STATUS, NOT_JSON, EVENT_STREAM, BAD_ANSWER})
# The ones that say nothing of it.
_NOT_THE_SERVER = frozenset({PAUSED, BUSY, EXCHANGE_REFUSED, EXCHANGE_UNAVAILABLE})
# An exchange that failed for a reason that is not about the person.
_EXCHANGE_TEMPORARY = frozenset({"unreachable", "busy", "timeout", "not_configured"})


# What a failure of a server means, in words for an admin (the Status tab
# and the preflight say the same of the same kind).
KIND_WORDS = {
    UNREACHABLE: "it was not reached",
    TIMEOUT: "it did not answer in time",
    SERVER_ERROR: "it answered with a 5xx",
    BAD_STATUS: "it answered with a status other than 200 (is the address its MCP endpoint?)",
    NOT_JSON: "its answer was not JSON",
    EVENT_STREAM: "it answered with an event stream: it must answer one JSON body "
                                 "(its SDK's JSON-response option)",
    BAD_ANSWER: "its answer was not a JSON-RPC answer",
    UNAUTHORIZED: "it refused the exchanged token (HTTP 401): the audience in the registry, "
                                 "or how the server checks the token's aud",
    FORBIDDEN: "it refused the request (HTTP 403)",
    RPC_ERROR: "it answered with a protocol error of its own",
    TOO_LARGE: "its answer was too large to pass on",
}


@dataclass(frozen=True)
class Person:
    """Who a request to a server is made for. ``token`` is the person's own
    and is only ever handed to ``exchange``, which returns
    ``{"ok", "access_token", "expires_in"}`` or ``{"ok": False, "error"}``."""

    username: str
    token: str = field(repr=False)
    exchange: Callable[[str, str], Awaitable[dict[str, Any]]] = field(repr=False)


@dataclass(frozen=True)
class RemoteTool:
    name: str            # the server's own name, without the gateway's prefix
    title: str
    description: str
    input_schema: dict
    read_only: bool


@dataclass(frozen=True)
class Catalog:
    key: tuple[str, str]             # the (url, audience) it was fetched from
    tools: tuple[RemoteTool, ...]
    title: str                       # what the server says of itself
    description: str
    fetched_at: float                # time.monotonic()
    dropped: int = 0                 # tools left out (a name or schema the gateway does not take)


@dataclass(frozen=True)
class Outcome:
    """How a call went. ``result``: the server's own ``tools/call`` result
    when there is one. ``kind``: "" or why not. ``error``: a status or an
    exception's type, for the log. ``message``: the server's own JSON-RPC
    error text, bounded."""

    result: dict | None = None
    kind: str = ""
    error: str = ""
    message: str = ""


class Failure(Exception):
    def __init__(self, kind: str, error: str = "", message: str = "") -> None:
        super().__init__(kind)
        self.kind, self.error, self.message = kind, error, message


@dataclass
class _State:
    in_flight: int = 0
    failures: int = 0
    paused_until: float = 0.0
    last_call: tuple[float, str] | None = None
    last_fetch: tuple[float, str] | None = None
    retry_fetch_at: float = 0.0


_client: httpx.AsyncClient | None = None
_tokens: dict[tuple[str, str], tuple[str, float]] = {}
_catalogs: dict[str, Catalog] = {}
_states: dict[str, _State] = {}
_fetching: dict[str, asyncio.Future] = {}
_ids = itertools.count(1)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def _verify() -> Any:
    """The CAs a server's certificate is checked against: the usual ones,
    plus the company's when a file names it (``MCP_CA_FILE``, else the one
    given for Keycloak)."""
    ca_file = os.getenv("MCP_CA_FILE", "").strip() or os.getenv("KEYCLOAK_CA_FILE", "").strip()
    if not ca_file:
        return True
    context = ssl.create_default_context()
    context.load_verify_locations(cafile=ca_file)
    return context


def _http() -> httpx.AsyncClient:
    """The client for the registered servers: its own pool, no redirects (an
    address comes from the registry and from nowhere else)."""
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            verify=_verify(),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=16),
            follow_redirects=False,
        )
    return _client


async def aclose() -> None:
    """Close the client (the lifespan's shutdown)."""
    global _client
    client, _client = _client, None
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass


def _request(method: str, params: dict) -> dict:
    return {"jsonrpc": "2.0", "id": next(_ids), "method": method, "params": params}


async def _exchange_bytes(server: Server, token: str, payload: dict, timeout_s: float) -> tuple[int, str, bytes, bool]:
    """The status, the content type, the body, and whether the answer opened
    a session (``Mcp-Session-Id``). ``token`` "" sends none (``ask``)."""
    headers = {
        **({"Authorization": f"Bearer {token}"} if token else {}),
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    timeout = httpx.Timeout(timeout_s, connect=min(_CONNECT_TIMEOUT_S, timeout_s))
    async with _http().stream("POST", server.url, json=payload, headers=headers, timeout=timeout) as resp:
        kind = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        session = "mcp-session-id" in resp.headers
        if resp.status_code != 200 or kind != "application/json":
            return resp.status_code, kind, b"", session   # the body is of no use, and may never end
        body = bytearray()
        async for chunk in resp.aiter_bytes():
            body += chunk
            if len(body) > MAX_RESPONSE_BYTES:
                raise Failure(TOO_LARGE)
        return resp.status_code, kind, bytes(body), session


async def _send(server: Server, token: str, payload: dict, timeout_s: float) -> tuple[int, str, bytes, bool]:
    """``_exchange_bytes``, bounded as a whole (not each read); no answer at
    all is a ``Failure``."""
    try:
        return await asyncio.wait_for(_exchange_bytes(server, token, payload, timeout_s), timeout_s)
    except Failure:
        raise
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        raise Failure(TIMEOUT, type(exc).__name__) from None
    except Exception as exc:
        # An httpx error's text is a host or nothing: its type is the news.
        raise Failure(UNREACHABLE, type(exc).__name__) from None


def _result(payload: dict, status: int, kind: str, body: bytes) -> dict:
    """The JSON-RPC ``result`` in an answer. Raises ``Failure``."""
    if status == 401:
        raise Failure(UNAUTHORIZED, "http_401")
    if status == 403:
        raise Failure(FORBIDDEN, "http_403")
    if status >= 500:
        raise Failure(SERVER_ERROR, f"http_{status}")
    if status != 200:
        raise Failure(BAD_STATUS, f"http_{status}")
    if kind == "text/event-stream":
        raise Failure(EVENT_STREAM)
    if kind != "application/json":
        raise Failure(NOT_JSON)
    try:
        answer = json.loads(body)
    except ValueError:
        raise Failure(NOT_JSON) from None
    if not isinstance(answer, dict) or answer.get("jsonrpc") != "2.0" or answer.get("id", payload["id"]) != payload["id"]:
        raise Failure(BAD_ANSWER)
    error = answer.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        text = error.get("message")
        raise Failure(
            RPC_ERROR, f"rpc_{code}" if isinstance(code, int) and not isinstance(code, bool) else "rpc",
            " ".join(text.split())[:_MESSAGE_MAX] if isinstance(text, str) else "",
        )
    result = answer.get("result")
    if not isinstance(result, dict):
        raise Failure(BAD_ANSWER)
    return result


async def _post(server: Server, token: str, payload: dict, timeout_s: float) -> dict:
    """One JSON-RPC request to a server: its ``result``. Raises ``Failure``.
    ``timeout_s`` bounds the whole exchange, not each read."""
    status, kind, body, _session = await _send(server, token, payload, timeout_s)
    return _result(payload, status, kind, body)


@dataclass(frozen=True)
class Asked:
    """How a server answered one read (``ask``): its ``result``, or the
    ``kind`` of failure. ``status`` 0: no answer."""

    status: int = 0
    result: dict | None = None
    kind: str = ""
    error: str = ""
    message: str = ""
    session: bool = False      # the answer carried an Mcp-Session-Id
    seconds: float = 0.0


# The reads a check may ask: never ``tools/call`` (a tool may write).
_READS = frozenset({"initialize", "tools/list"})


async def ask(server: Server, token: str, method: str, params: dict | None = None) -> Asked:
    """One read of a server, told whole: what the contract check
    (``mcp_contract``) goes by. ``token`` "" asks without one. Nothing is
    remembered, and a failed read is an answer, never an exception."""
    if method not in _READS:
        raise ValueError(f"{method} is not a read")
    payload = _request(method, params or {})
    began = time.monotonic()
    status, session = 0, False
    try:
        status, kind, body, session = await _send(server, token, payload, CATALOG_TIMEOUT_S)
        result = _result(payload, status, kind, body)
    except Failure as failure:
        return Asked(status, None, failure.kind, failure.error, failure.message, session, time.monotonic() - began)
    return Asked(status, result, session=session, seconds=time.monotonic() - began)


def initialize_params() -> dict:
    """What the gateway says of itself in ``initialize``."""
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {},
        "clientInfo": {"name": CLIENT_NAME, "version": GATEWAY_VERSION},
    }


async def reach(server: Server) -> int:
    """Whether the server's address answers: one ``GET`` that carries no
    token and names nobody, of which only the status is read (a body might
    be a stream that never ends). The status; raises ``Failure`` when there
    was none. For an admin's *Test connection*; nothing is remembered."""
    timeout = httpx.Timeout(CATALOG_TIMEOUT_S, connect=_CONNECT_TIMEOUT_S)

    async def ask() -> int:
        async with _http().stream("GET", server.url, headers={"Accept": "application/json"}, timeout=timeout) as resp:
            return resp.status_code

    try:
        return await asyncio.wait_for(ask(), CATALOG_TIMEOUT_S)
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        raise Failure(TIMEOUT, type(exc).__name__) from None
    except Exception as exc:
        raise Failure(UNREACHABLE, type(exc).__name__) from None


# ---------------------------------------------------------------------------
# The exchanged tokens
# ---------------------------------------------------------------------------

async def token_for(person: Person, audience: str, *, fresh: bool = False) -> str:
    """The token ``audience`` accepts for ``person``: the one kept, else a
    new one from Keycloak. ``fresh``: the kept one was refused. Raises
    ``Failure``; a failed exchange is not remembered."""
    key = (person.username, audience)
    now = time.monotonic()
    kept = _tokens.get(key)
    if kept is not None and not fresh and kept[1] > now:
        return kept[0]
    _tokens.pop(key, None)
    try:
        result = await person.exchange(person.token, audience)
    except Exception as exc:
        raise Failure(EXCHANGE_UNAVAILABLE, type(exc).__name__) from None
    token = result.get("access_token") if isinstance(result, dict) and result.get("ok") else None
    if not isinstance(token, str) or not token:
        error = str((result or {}).get("error") or "")[:80] if isinstance(result, dict) else ""
        temporary = error in _EXCHANGE_TEMPORARY or error.startswith("http_")
        raise Failure(EXCHANGE_UNAVAILABLE if temporary else EXCHANGE_REFUSED, error)
    expires_in = result.get("expires_in")
    keep = (expires_in if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool) else 0) - TOKEN_MARGIN_S
    if keep > 0:
        if len(_tokens) >= TOKEN_CACHE_MAX:
            for stale in [k for k, (_t, until) in _tokens.items() if until <= now]:
                del _tokens[stale]
            while len(_tokens) >= TOKEN_CACHE_MAX:
                del _tokens[next(iter(_tokens))]   # the oldest kept
        _tokens[key] = (token, now + keep)
    return token


# ---------------------------------------------------------------------------
# Per server: the breaker and what is remembered
# ---------------------------------------------------------------------------

def _state(server_id: str) -> _State:
    state = _states.get(server_id)
    if state is None:
        state = _states[server_id] = _State()
    return state


def paused(server_id: str) -> bool:
    """Whether the server is being left alone after failing repeatedly."""
    state = _states.get(server_id)
    return state is not None and state.paused_until > time.monotonic()


def _admit(state: _State) -> bool:
    now = time.monotonic()
    if state.paused_until > now:
        return False
    if state.failures >= BREAKER_FAILURES:
        # The pause is over and this request is the one that tries: the
        # others stay out until it is known how it went.
        state.paused_until = now + BREAKER_PAUSE_S
    return True


def _count(server_id: str, state: _State, kind: str) -> None:
    if kind in _NOT_THE_SERVER:
        return
    if kind not in _BREAKING:
        # It answered (a result, a refusal of the token, its own error).
        state.failures, state.paused_until = 0, 0.0
        return
    state.failures += 1
    if state.failures >= BREAKER_FAILURES:
        if state.failures == BREAKER_FAILURES:
            logger.warning("MCP source paused | source={} failures={} last={}", server_id, state.failures, kind)
        state.paused_until = time.monotonic() + BREAKER_PAUSE_S


# ---------------------------------------------------------------------------
# The catalogue
# ---------------------------------------------------------------------------

def _one_line(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def tool_fault(item: Any) -> str:
    """Why the gateway leaves a listed tool out, in words; "" when it does not."""
    if not isinstance(item, dict):
        return "not an object"
    name = item.get("name")
    if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
        return "a name that is not 1 to 100 letters, digits, _ . or -"
    schema = item.get("inputSchema")
    try:
        if isinstance(schema, dict) and len(json.dumps(schema)) > _TOOL_SCHEMA_MAX:
            return f"an input schema over {_TOOL_SCHEMA_MAX // 1000} kB"
    except (TypeError, ValueError):
        return "an input schema that is not JSON"
    return ""


def _remote_tool(item: Any) -> RemoteTool | None:
    if tool_fault(item):
        return None
    name = item["name"]
    schema = item.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {"type": "object"}
    annotations = item.get("annotations")
    description = item.get("description")
    if isinstance(description, str) and len(description) > _TOOL_DESCRIPTION_MAX:
        description = description[: _TOOL_DESCRIPTION_MAX - 1] + "…"
    return RemoteTool(
        name=name,
        title=_one_line(item.get("title"), _TOOL_TITLE_MAX)
        or (_one_line(annotations.get("title"), _TOOL_TITLE_MAX) if isinstance(annotations, dict) else ""),
        description=description.strip() if isinstance(description, str) else "",
        input_schema=schema,
        # Only a server that says a tool reads is believed to: the hint a
        # client shows before a call must not understate what it can do.
        read_only=isinstance(annotations, dict) and annotations.get("readOnlyHint") is True,
    )


async def fetch_catalog(server: Server, token: str) -> Catalog:
    """Ask a server what it is and what tools it has (``initialize``, then
    ``tools/list`` to its last page, bounded). Raises ``Failure``. Two reads:
    nothing is called."""
    info = await _post(server, token, _request("initialize", initialize_params()), CATALOG_TIMEOUT_S)
    tools: dict[str, RemoteTool] = {}
    dropped = 0
    cursor = ""
    for _page in range(MAX_PAGES):
        page = await _post(server, token, _request("tools/list", {"cursor": cursor} if cursor else {}), CATALOG_TIMEOUT_S)
        items = page.get("tools")
        if not isinstance(items, list):
            raise Failure(BAD_ANSWER)
        for item in items:
            tool = _remote_tool(item)
            if tool is None or tool.name in tools or len(tools) >= MAX_TOOLS:
                dropped += 1
            else:
                tools[tool.name] = tool
        cursor = page.get("nextCursor")
        if not isinstance(cursor, str) or not cursor or len(tools) >= MAX_TOOLS:
            break
    server_info = info.get("serverInfo")
    server_info = server_info if isinstance(server_info, dict) else {}
    return Catalog(
        key=(server.url, server.audience),
        tools=tuple(tools.values()),
        title=_one_line(server_info.get("title"), _SOURCE_TITLE_MAX) or _one_line(server_info.get("name"), _SOURCE_TITLE_MAX),
        description=_one_line(info.get("instructions"), _SOURCE_DESCRIPTION_MAX),
        fetched_at=time.monotonic(),
        dropped=dropped,
    )


def catalog(server: Server) -> Catalog | None:
    """The catalogue this worker has of the server as it is registered now,
    fresh or not. None: not fetched yet."""
    kept = _catalogs.get(server.id)
    return kept if kept is not None and kept.key == (server.url, server.audience) else None


def _due(server: Server) -> bool:
    kept = catalog(server)
    now = time.monotonic()
    if kept is not None and now - kept.fetched_at < CATALOG_TTL_S:
        return False
    state = _states.get(server.id)
    return state is None or (state.retry_fetch_at <= now and state.paused_until <= now)


async def _fetch_as(server: Server, person: Person) -> Catalog:
    return await fetch_catalog(server, await token_for(person, server.audience))


async def _fetch_and_keep(server: Server, person: Person, gate: asyncio.Semaphore) -> None:
    """Fetch one catalogue and keep it. Never raises."""
    state = _state(server.id)
    async with gate:
        if not _admit(state):
            return
        try:
            kept = await asyncio.wait_for(_fetch_as(server, person), CATALOG_TOTAL_S)
        except Failure as failure:
            kind, error = failure.kind, failure.error
        except asyncio.TimeoutError:
            kind, error = TIMEOUT, "TimeoutError"
        except Exception as exc:   # a bug here must not take a search down
            kind, error = BAD_ANSWER, type(exc).__name__
        else:
            _catalogs[server.id] = kept
            state.last_fetch = (time.monotonic(), "")
            _count(server.id, state, "")
            logger.info("MCP catalogue loaded | source={} tools={} dropped={}", server.id, len(kept.tools), kept.dropped)
            return
    _count(server.id, state, kind)
    if kind in _NOT_THE_SERVER:
        # About this person or about Keycloak: the next search tries again.
        logger.info("MCP catalogue not loaded | source={} kind={} error={}", server.id, kind, error or "-")
        return
    state.last_fetch = (time.monotonic(), kind)
    state.retry_fetch_at = time.monotonic() + CATALOG_RETRY_S
    logger.warning("MCP catalogue not loaded | source={} kind={} error={}", server.id, kind, error or "-")


def _fetch(server: Server, person: Person, gate: asyncio.Semaphore) -> asyncio.Future:
    """The fetch of a server's catalogue that is under way, else a new one:
    everyone who searches meanwhile waits for the same one."""
    loop = asyncio.get_running_loop()
    running = _fetching.get(server.id)
    if running is not None and not running.done() and running.get_loop() is loop:
        return running
    task = loop.create_task(_fetch_and_keep(server, person, gate))
    _fetching[server.id] = task

    def done(finished: asyncio.Future, server_id: str = server.id) -> None:
        if _fetching.get(server_id) is finished:
            del _fetching[server_id]

    task.add_done_callback(done)
    return task


async def load(servers: list[Server] | tuple[Server, ...], person: Person) -> list[str]:
    """See that this worker has a catalogue of each server, fetching the
    ones it lacks or whose time is up with ``person``'s token. Returns the
    ids it still has none of. Never raises, and waits ``LOAD_BUDGET_S`` at
    most: a fetch that takes longer goes on and is there for the next one."""
    try:
        due = [server for server in servers if _due(server)]
        if due:
            gate = asyncio.Semaphore(LOAD_CONCURRENCY)
            await asyncio.wait([_fetch(server, person, gate) for server in due], timeout=LOAD_BUDGET_S)
    except Exception as exc:
        logger.error("MCP catalogues not loaded | error={}", type(exc).__name__)
    return [server.id for server in servers if catalog(server) is None]


def expire(server: Server) -> None:
    """The catalogue may be out of date (the server did not know a tool it
    listed): fetch it again at the next search."""
    kept = catalog(server)
    if kept is not None:
        _catalogs[server.id] = Catalog(
            key=kept.key, tools=kept.tools, title=kept.title, description=kept.description,
            fetched_at=kept.fetched_at - CATALOG_TTL_S, dropped=kept.dropped,
        )


# ---------------------------------------------------------------------------
# A call
# ---------------------------------------------------------------------------

async def call(server: Server, tool_name: str, arguments: dict, person: Person) -> Outcome:
    """Call one of a server's tools as ``person``. ``tool_name`` is the
    server's own; ``arguments`` go as they came. Never raises."""
    state = _state(server.id)
    if not _admit(state):
        return Outcome(kind=PAUSED)
    if state.in_flight >= PER_SERVER_CALLS:
        return Outcome(kind=BUSY)
    state.in_flight += 1
    try:
        payload = _request("tools/call", {"name": tool_name, "arguments": arguments})
        try:
            token = await token_for(person, server.audience)
            try:
                result = await _post(server, token, payload, server.timeout_s)
            except Failure as failure:
                if failure.kind != UNAUTHORIZED:
                    raise
                # The server ran nothing. The kept token may be the reason
                # (it was issued before something changed): one new one.
                token = await token_for(person, server.audience, fresh=True)
                result = await _post(server, token, payload, server.timeout_s)
            outcome = Outcome(result=result)
        except Failure as failure:
            outcome = Outcome(kind=failure.kind, error=failure.error, message=failure.message)
        except Exception as exc:
            outcome = Outcome(kind=BAD_ANSWER, error=type(exc).__name__)
    finally:
        state.in_flight -= 1
    if outcome.kind == UNAUTHORIZED:
        _tokens.pop((person.username, server.audience), None)
    if outcome.kind == RPC_ERROR:
        expire(server)
    _count(server.id, state, outcome.kind)
    if outcome.kind not in _NOT_THE_SERVER:
        state.last_call = (time.monotonic(), outcome.kind)
    return outcome


# ---------------------------------------------------------------------------
# For the admin page, and the tests
# ---------------------------------------------------------------------------

def status() -> dict[str, dict[str, Any]]:
    """Per server id, what this worker knows of it: ``tools`` (None: no
    catalogue yet), ``catalog_s_ago``, ``dropped``, ``title`` and
    ``description`` as the server gave them, ``fetch`` and ``call`` as
    ``{s_ago, kind}`` (kind "" when it went well; absent: none yet),
    ``paused_s`` (seconds it is still left alone) and ``failures``. Kinds
    and times only. Asks nothing and never raises."""
    now = time.monotonic()
    out: dict[str, dict[str, Any]] = {}
    for server_id in set(_states) | set(_catalogs):
        kept = _catalogs.get(server_id)
        state = _states.get(server_id) or _State()
        entry: dict[str, Any] = {
            "tools": len(kept.tools) if kept else None,
            "catalog_s_ago": max(0.0, now - kept.fetched_at) if kept else None,
            "dropped": kept.dropped if kept else 0,
            "title": kept.title if kept else "",
            "description": kept.description if kept else "",
            "key": kept.key if kept else None,
            "paused_s": max(0.0, state.paused_until - now),
            "failures": state.failures,
        }
        for name, last in (("fetch", state.last_fetch), ("call", state.last_call)):
            if last is not None:
                entry[name] = {"s_ago": max(0.0, now - last[0]), "kind": last[1]}
        out[server_id] = entry
    return out


def reset() -> None:
    """Forget everything a worker remembers (tests)."""
    global _client
    _client = None
    _tokens.clear()
    _catalogs.clear()
    _states.clear()
    _fetching.clear()
