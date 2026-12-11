"""The MCP servers behind the MCP gateway (beta): the admin's registry.

One file, ``mcp_servers.toml`` in ``CONFIG_DIR`` (beside ``config.toml``),
edited by hand:

    [servers.app-a]
    url      = "https://app-a.company.com/mcp"
    audience = "app-a"

``url`` and ``audience`` are required. The id (``app-a``) is the prefix of
the server's tools as a client sees them (``app-a__search_orders``); the
audience is the application's Keycloak client id: who the exchanged token is
for, and the client a person must hold a role in to find and call the tools.

The address of a server comes from this file and from nowhere else: the
gateway never connects to an address a client, a model or a tool result
named. The file holds no secret: what the gateway presents to a server is
the token Keycloak exchanged for the person.

Read like ``client_settings.json``: every reader goes through ``load``,
which reads the file again when it changed (each worker by itself) and keeps
the last good servers when the file cannot be read or one entry is wrong, so
a bad edit never empties the registry. No file: no server, and the gateway
has its own diagnostic tools only. There is no example fallback: an example
server must never be connected to.

Knows no request, no router and no token. What it says of a broken file is
the fault and the entry's id, never a value.
"""

from __future__ import annotations

import re
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from app.core import config
from app.core.logger import logger

SERVERS_PATH: Path = config._config_dir() / "mcp_servers.toml"

# The id is the prefix of a tool's name, so it is short and has no ``_``
# (two of them are the separator).
_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
RESERVED_IDS = frozenset({"gateway"})
MAX_SERVERS = 200
DEFAULT_TIMEOUT_S = 60.0
MIN_TIMEOUT_S = 1.0
# Below the proxy's 300 s and a client's own tool timeout, so a slow tool
# ends as an error a model can read and not as a dropped connection.
MAX_TIMEOUT_S = 240.0
_TITLE_MAX = 80
_DESCRIPTION_MAX = 300
_KEYWORDS_MAX = 30
_WORD_MAX = 60
_NAME_MAX = 200
_KNOWN = frozenset({"url", "audience", "enabled", "title", "description", "keywords", "roles", "timeout_s"})


@dataclass(frozen=True)
class Server:
    """One registered MCP server."""

    id: str
    url: str
    audience: str
    enabled: bool = True
    # Empty: what the server says of itself at ``initialize``.
    title: str = ""
    description: str = ""
    keywords: tuple[str, ...] = ()
    # Empty: any role of the application's client. Else one of these.
    roles: tuple[str, ...] = ()
    timeout_s: float = DEFAULT_TIMEOUT_S


def _line(value: Any, what: str, limit: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    text = " ".join(value.split())
    if len(text) > limit:
        raise ValueError(f"{what} is longer than {limit} characters")
    return text


def _words(value: Any, what: str) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > _KEYWORDS_MAX:
        raise ValueError(f"{what} must be a list of at most {_KEYWORDS_MAX} entries")
    words = [_line(item, f"an entry of {what}", _WORD_MAX) for item in value]
    if not all(words):
        raise ValueError(f"{what} has an empty entry")
    return tuple(dict.fromkeys(words))


def _url(value: Any, what: str) -> str:
    text = _line(value, what, 500)
    try:
        parts = urlsplit(text)
        host, _port = parts.hostname, parts.port
    except ValueError:
        raise ValueError(f"{what} is not a URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError(f"{what} must be an http:// or https:// address")
    if parts.username or parts.password:
        raise ValueError(f"{what} must not carry a user or a password")
    if parts.fragment:
        raise ValueError(f"{what} must not have a fragment")
    return text


def _server(server_id: Any, raw: Any) -> Server:
    if not isinstance(server_id, str) or not _ID.fullmatch(server_id):
        raise ValueError(
            "a server's id must be 1 to 32 lower-case letters, digits or '-', starting with a letter or a digit"
        )
    what = f"[servers.{server_id}]"
    if server_id in RESERVED_IDS:
        raise ValueError(f"{what}: this id is the gateway's own")
    if not isinstance(raw, dict):
        raise ValueError(f"{what} must be a table")
    unknown = sorted(set(raw) - _KNOWN)
    if unknown:
        # A misspelt ``roles`` would open a server to everyone with any role.
        raise ValueError(f"{what}: unknown key {', '.join(unknown)}")
    for key in ("url", "audience"):
        if key not in raw:
            raise ValueError(f"{what}: '{key}' is required")
    audience = _line(raw["audience"], f"{what} audience", _NAME_MAX)
    if not audience:
        raise ValueError(f"{what}: 'audience' is empty")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError(f"{what}: 'enabled' must be true or false")
    timeout = raw.get("timeout_s", DEFAULT_TIMEOUT_S)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not MIN_TIMEOUT_S <= timeout <= MAX_TIMEOUT_S:
        raise ValueError(f"{what}: 'timeout_s' must be a number from {MIN_TIMEOUT_S:g} to {MAX_TIMEOUT_S:g}")
    roles = _words(raw.get("roles", []), f"{what} roles")
    if "roles" in raw and not roles:
        # An empty list reads as "nobody" and would mean "any role".
        raise ValueError(f"{what}: 'roles' is empty; leave it out for any role of the application")
    return Server(
        id=server_id,
        url=_url(raw["url"], f"{what} url"),
        audience=audience,
        enabled=enabled,
        title=_line(raw.get("title", ""), f"{what} title", _TITLE_MAX),
        description=_line(raw.get("description", ""), f"{what} description", _DESCRIPTION_MAX),
        keywords=_words(raw.get("keywords", []), f"{what} keywords"),
        roles=roles,
        timeout_s=float(timeout),
    )


def parse(text: str) -> tuple[Server, ...]:
    """The servers ``text`` registers, in the file's order. Raises
    ``ValueError`` saying what is wrong: one bad entry refuses the file."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"not valid TOML ({exc})") from None
    servers = data.get("servers", {})
    if not isinstance(servers, dict):
        raise ValueError("'servers' must be a table: [servers.<id>]")
    if len(servers) > MAX_SERVERS:
        raise ValueError(f"more than {MAX_SERVERS} servers")
    return tuple(_server(server_id, raw) for server_id, raw in servers.items())


# ── The file in force, per worker ──

_lock = threading.Lock()
_loaded_key: tuple | None = None
_loaded: tuple[Server, ...] = ()
_error: str = ""


def _read() -> tuple[tuple, str | None]:
    path = SERVERS_PATH
    try:
        stat = path.stat()
        return (str(path), stat.st_mtime_ns, stat.st_size), path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return (str(path), "missing"), ""
    except OSError as exc:
        return (str(path), type(exc).__name__), None


def load() -> tuple[Server, ...]:
    """The servers in force. Never raises: a file that cannot be read or does
    not validate leaves the last good servers in place (none before the
    first good read) and is reported by ``status``. No file: no server."""
    global _loaded_key, _loaded, _error
    key, text = _read()
    if key == _loaded_key:
        return _loaded
    with _lock:
        if key == _loaded_key:
            return _loaded
        try:
            if text is None:
                raise ValueError("the file cannot be read")
            _loaded, _error = parse(text), ""
        except ValueError as exc:
            _error = str(exc)
            logger.warning("MCP servers file ignored | path={} error={}", key[0], exc)
        _loaded_key = key
        return _loaded


def enabled() -> tuple[Server, ...]:
    """The servers that are switched on."""
    return tuple(server for server in load() if server.enabled)


def get(server_id: str) -> Server | None:
    return next((server for server in load() if server.id == server_id), None)


def reset_cache() -> None:
    """Forget what was read (tests)."""
    global _loaded_key, _loaded, _error
    with _lock:
        _loaded_key, _loaded, _error = None, (), ""


def status() -> dict[str, Any]:
    """The file for the admin page: where it is, whether there is one, the
    fault that keeps it out of force, how many servers are registered."""
    servers = load()
    return {
        "path": str(SERVERS_PATH),
        "exists": SERVERS_PATH.exists(),
        "error": _error,
        "servers": len(servers),
        "enabled": sum(1 for server in servers if server.enabled),
    }
