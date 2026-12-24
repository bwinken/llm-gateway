"""
Small helpers with more than one user and no subject of their own. Nothing
here imports from the app.
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import Request


def pid_alive(pid: int) -> bool:
    """Whether ``pid`` exists on this host. Unknown → True, so what belonged
    to a process (a lease, a metrics directory) is only ever cleared on proof."""
    if os.name != "posix":
        # On Windows os.kill(pid, 0) would *terminate* the process
        # (signal 0 is CTRL_C_EVENT there) — never probe.
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # PermissionError: exists but belongs to someone else
        return True
    return True


def first_text(value: Any) -> str:
    """A Keycloak claim or user attribute as text: a multivalued one is a
    list, and its first value counts. Anything but text is empty."""
    if isinstance(value, list):
        value = value[0] if value else ""
    return value.strip() if isinstance(value, str) else ""


def wants_json(request: Request) -> bool:
    """True when the caller asked for a JSON reply (``Accept:
    application/json``): a script on the page, which then updates in place.
    A plain form submit gets the POST → 303 → page round trip."""
    return "application/json" in (request.headers.get("accept") or "").lower()
