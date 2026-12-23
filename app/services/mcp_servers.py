"""The MCP servers behind the MCP gateway (beta): the admin's registry.

One file, ``mcp_servers.toml`` in ``CONFIG_DIR`` (beside ``config.toml``),
edited by hand or on the admin page's *MCP servers* card (``put``,
``set_enabled``, ``remove``, which write the same file):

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

A write from the page starts from the file as it is on disk, never from the
last good servers a worker kept: a file that does not validate is not
overwritten (the admin corrects it by hand first), so a page can never
replace a half-edited file with an older state. It is written as
``config.toml`` is: a temp file in the same directory, then ``os.replace``.
Comments in the file are not kept by a write from the page.

Knows no request, no router and no token. What it says of a broken file is
the fault and the entry's id, never a value.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import tomllib
from dataclasses import dataclass, replace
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
_KNOWN = frozenset({"url", "audience", "enabled", "title", "description", "keywords", "roles", "timeout_s", "owners"})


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
    # Accounts (usernames) that look after it: they see the entry on their
    # dashboard and run its checks there. Gives nobody the server's tools.
    owners: tuple[str, ...] = ()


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


def entry(server_id: Any, raw: Any) -> Server:
    """One server from its id and its keys as the file would hold them.
    Raises ``ValueError`` saying what is wrong: the file's own validation,
    which the admin page's form goes through too."""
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
        owners=_words(raw.get("owners", []), f"{what} owners"),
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
    return tuple(entry(server_id, raw) for server_id, raw in servers.items())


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


# ── Writing the file (the admin page's card) ──

_HEADER = (
    "# The MCP servers behind the MCP gateway (docs/mcp-gateway/downstream.md).\n"
    "# Written by the admin page (Settings -> MCP servers). Editing it by hand\n"
    "# works too and applies without a restart; comments are not kept when the\n"
    "# page saves.\n"
)
_write_lock = threading.Lock()


def _text(value: str) -> str:
    # A JSON string is a TOML basic string, but for DEL, which TOML wants escaped.
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _list(values: tuple[str, ...]) -> str:
    return "[" + ", ".join(_text(value) for value in values) + "]"


def dump(servers: tuple[Server, ...] | list[Server]) -> str:
    """The file's text for these servers, in their order. A key is written
    only where it says something (``enabled`` always: it is the switch)."""
    parts = [_HEADER]
    for server in servers:
        lines = [
            f"[servers.{server.id}]",
            f"url = {_text(server.url)}",
            f"audience = {_text(server.audience)}",
            f"enabled = {'true' if server.enabled else 'false'}",
        ]
        if server.title:
            lines.append(f"title = {_text(server.title)}")
        if server.description:
            lines.append(f"description = {_text(server.description)}")
        if server.keywords:
            lines.append(f"keywords = {_list(server.keywords)}")
        if server.roles:
            lines.append(f"roles = {_list(server.roles)}")
        if server.timeout_s != DEFAULT_TIMEOUT_S:
            lines.append(f"timeout_s = {server.timeout_s:g}")
        if server.owners:
            lines.append(f"owners = {_list(server.owners)}")
        parts.append("\n".join(lines) + "\n")
    return "\n".join(parts)


def read_file() -> tuple[Server, ...]:
    """The servers the file on disk registers now: not the last good ones a
    worker keeps. No file: none. Raises ``ValueError`` when the file cannot
    be read or does not validate."""
    _key, text = _read()
    if text is None:
        raise ValueError("the file cannot be read")
    return parse(text)


def save(servers: tuple[Server, ...] | list[Server]) -> tuple[Server, ...]:
    """Make these servers the file. Raises ``ValueError`` (nothing is
    written) unless the text written reads back as exactly these servers.
    Replaces the file atomically; every worker reads it at its next look."""
    servers = tuple(servers)
    text = dump(servers)
    if parse(text) != servers:
        raise ValueError("these servers cannot be written as they are")
    directory = SERVERS_PATH.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handle, temp = tempfile.mkstemp(dir=directory, prefix=".mcp_servers.", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(text)
            os.replace(temp, SERVERS_PATH)
        except BaseException:
            Path(temp).unlink(missing_ok=True)
            raise
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"the file could not be written ({type(exc).__name__})") from None
    return servers


def _on_disk() -> tuple[Server, ...]:
    try:
        return read_file()
    except ValueError as exc:
        raise ValueError(
            f"{SERVERS_PATH.name} as it is on disk does not validate, so the page does not overwrite it "
            f"({exc}). Correct the file by hand first."
        ) from None


def put(server_id: Any, raw: dict[str, Any], *, new: bool) -> Server:
    """Register a server (``new``) or replace the entry of ``server_id``,
    from its keys as the file would hold them; the entry as written. An
    edit that names no ``enabled`` keeps the entry's switch. Raises
    ``ValueError`` and writes nothing: a key the file would refuse, an id
    already taken, an id that is not registered, a file on disk that does
    not validate."""
    with _write_lock:
        current = _on_disk()
        found = next((one for one in current if one.id == server_id), None)
        if new and found is not None:
            raise ValueError(f"a server with the id '{server_id}' is already registered")
        if not new:
            if found is None:
                raise ValueError(f"no server '{str(server_id)[:40]}' is registered")
            raw = {"enabled": found.enabled, **raw}
        server = entry(server_id, raw)
        if new:
            if len(current) >= MAX_SERVERS:
                raise ValueError(f"more than {MAX_SERVERS} servers")
            save((*current, server))
        else:
            save(tuple(server if one.id == server_id else one for one in current))
        return server


def set_enabled(server_id: str, enabled: bool) -> Server:
    """Switch a registered server on or off; the entry as it is now."""
    with _write_lock:
        current = _on_disk()
        found = next((one for one in current if one.id == server_id), None)
        if found is None:
            raise ValueError(f"no server '{str(server_id)[:40]}' is registered")
        changed = replace(found, enabled=bool(enabled))
        save(tuple(changed if one.id == server_id else one for one in current))
        return changed


def remove(server_id: str) -> tuple[Server, ...]:
    """Take a server out of the registry; what is left."""
    with _write_lock:
        current = _on_disk()
        if not any(one.id == server_id for one in current):
            raise ValueError(f"no server '{str(server_id)[:40]}' is registered")
        return save(tuple(one for one in current if one.id != server_id))
