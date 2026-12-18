"""The background status check: whether the outside services the gateway is
set up to use are there, asked every few minutes by one worker, so the
admin's *Status* tab can show a light for each that means "it answered"
and not only "it is configured".

What is asked, and nothing more (each a single read; nothing is written
anywhere, no inference is run, no mail is sent, nobody is signed in):

    keycloak     the realm's signing keys (public; the read the token check
                 makes itself, ``keycloak._fetch_jwks``). Only while sign-in
                 is Keycloak. No credential is sent, so Keycloak records no
                 login for it.
    langfuse     the project the key pair belongs to (``langfuse_reader.reachable``)
    guardrails          the model list of Guardrails' judge server, as a model's *Test connection*
                 reads it (while Guardrails judges anything)
    azure:<host> each Azure endpoint's model list (not billed)
    mcp:<id>     each MCP server registered behind the MCP gateway, while
                 that is on: one request with no token, and only its status
                 line is read. A server that asks for a token is one that is
                 there; no tool is listed or called, and no token is
                 exchanged for it.
    ad-detector-api  the API of the directory's change detector, while the AD
                 detector's webhook is served and ``AD_DETECTOR_API_URL`` is
                 set: one request with no token, and only its status line is
                 read. The module's Keycloak client is not signed in for it
                 (that would be a login record every round): that its token
                 is taken is the preflight's to prove.

AWS Bedrock is not asked: its runtime has no read that is free, so its row
stays what the requests show. Mail is not asked either: the mail log says
how the last mail went. The on-prem servers have the health loop.

A service counts as not answering only when that is proven: it was not
reached, it answered with a 5xx, or it refused the gateway's key. Any other
answer (a server that does not have the path asked for) is a server that is
there, and the line says the key was not verified. A check that fails is
tried once more a moment later before it is believed, so one dropped
connection is not a red light.

Results are kept in ``status_probes``, one row per thing checked, updated in
place: every worker shows the same, and the page asks nothing itself. A row
older than a few intervals is not shown (a check that stopped says nothing
about now).

Knows no request and no router. Blocking, so only the job calls it (in a
thread); it never raises into the job loop for one service's sake, and what
it keeps of a failure is a status or an exception's type, never a text, a
URL, a body or a key.
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx
from sqlmodel import Session, select

from app.core import auth, config, keycloak, server_state
from app.core.logger import logger
from app.core.timeutil import LOCAL_TZ
from app.models.schema import StatusProbe
from app.services import ad_detector, langfuse_reader, mcp_downstream, mcp_gateway, mcp_servers
from app.services.scheduler import Job, env_seconds

JOB_NAME = "status_probe"
DEFAULT_INTERVAL_S = 300.0
TIMEOUT_S = 4.0
# A failed check is tried once more after this long before it is recorded.
RETRY_AFTER_S = 1.0
_DETAIL_MAX = 160
# A result is shown while it is at most this old (the job loops look for
# work about once a minute, so a round is never exactly on time).
_STALE_FACTOR = 3.0
_STALE_SLACK_S = 900.0

KEYCLOAK = "keycloak"
LANGFUSE = "langfuse"
GUARDRAILS_JUDGE = "guardrails"
AZURE_PREFIX = "azure:"
MCP_PREFIX = "mcp:"
AD_DETECTOR_API = "ad-detector-api"

Outcome = tuple[bool, str]
Check = Callable[[], Outcome]


def interval_seconds() -> float:
    """``STATUS_PROBE_INTERVAL_S`` (default 300). ``0`` turns the check off:
    the Status tab then shows what the settings and the requests say."""
    return env_seconds("STATUS_PROBE_INTERVAL_S", DEFAULT_INTERVAL_S)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _http(**kwargs: Any) -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_S, **kwargs)


def _answer(status: int, accepted: str) -> Outcome:
    """What an HTTP status says of the service. Only a refusal of the key
    and a 5xx prove a fault."""
    if status in (401, 403):
        return False, f"the key was refused (HTTP {status})"
    if status >= 500:
        return False, f"HTTP {status}"
    if 200 <= status < 300:
        return True, accepted
    return True, f"answered (HTTP {status}); the key was not verified"


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------

def _keycloak() -> Outcome:
    s = keycloak.settings()
    try:
        keys = keycloak._parse_jwks(keycloak._fetch_jwks(s["jwks_url"], s["ca_file"]))
    except Exception as exc:
        return False, f"the realm's signing keys were not read ({keycloak._failure_kind(exc)})"
    return True, f"{len(keys)} signing key{'' if len(keys) == 1 else 's'} read from the realm"


def _guardrails_judge(settings: dict[str, Any]) -> Outcome:
    headers = {"Authorization": f"Bearer {settings['api_key']}"} if settings.get("api_key") else {}
    with _http() as client:
        resp = client.get(f"{settings['base_url']}/models", headers=headers)
    ok, line = _answer(resp.status_code, "answered")
    model = str(settings.get("model") or "")
    if resp.status_code == 200 and model:
        try:
            served = {str(item.get("id")) for item in resp.json().get("data") or [] if isinstance(item, dict)}
        except Exception:
            served = set()
        if served and model not in served:
            return False, "answered, but the judge model is not among the models it serves"
        if served:
            return True, "answered, and serves the judge model"
    return ok, line


def _azure(url: str, api_key: str) -> Outcome:
    proxy = os.getenv("AZURE_HTTP_PROXY", "").strip()
    kwargs: dict[str, Any] = {"verify": not server_state._env_flag("AZURE_INSECURE")}
    if proxy:
        kwargs["proxy"] = proxy
    with _http(**kwargs) as client:
        resp = client.get(url, headers={"api-key": api_key})
    return _answer(resp.status_code, "answered, key accepted")


def _azure_targets() -> dict[str, Check]:
    """One check per Azure endpoint and key in use (several models usually
    share one), named by the endpoint's host."""
    from app.services.azure_proxy import _build_responses_url

    pairs: dict[tuple[str, str], None] = {}
    for _alias, entry in sorted(config.get_azure_models_snapshot().items()):
        if not isinstance(entry, dict) or not entry.get("endpoint"):
            continue
        # The model list beside the URL requests are sent to.
        url = _build_responses_url(entry).rsplit("/", 1)[0] + "/models"
        pairs.setdefault((url, str(entry.get("api_key") or "")), None)
    out: dict[str, Check] = {}
    for url, api_key in pairs:
        host = urlsplit(url).hostname or "endpoint"
        name, n = f"{AZURE_PREFIX}{host}", 1
        while name in out:   # one host with two keys
            n += 1
            name = f"{AZURE_PREFIX}{host} ({n})"
        out[name] = lambda url=url, api_key=api_key: _azure(url, api_key)
    return out


def _mcp_server(url: str) -> Outcome:
    """Whether a registered MCP server is there. Nothing is presented to it,
    so a refusal is the answer of a server that works: only no answer and a
    5xx say it does not. The body is not read (one that answered a request
    without a token might answer with a stream that never ends)."""
    with _http(verify=mcp_downstream._verify()) as client:
        with client.stream("GET", url, headers={"Accept": "application/json"}) as resp:
            status = resp.status_code
    if status >= 500:
        return False, f"HTTP {status}"
    if status in (401, 403):
        return True, f"answered, and asks for a token (HTTP {status})"
    if 200 <= status < 300:
        return True, f"answered a request that carried no token (HTTP {status}): see that it asks for one"
    return True, f"answered (HTTP {status})"


def _mcp_targets() -> dict[str, Check]:
    """One check per registered server that is in use, while the MCP gateway
    is served: with it off no request would be forwarded either."""
    if mcp_gateway.unavailable_reason() is not None:
        return {}
    return {
        f"{MCP_PREFIX}{server.id}": lambda url=server.url: _mcp_server(url)
        for server in mcp_servers.enabled()
    }


def _ad_detector_api(s: dict[str, Any]) -> Outcome:
    """Whether the API of the directory's change detector is there. Asked
    as an MCP server is: nothing is presented, so a refusal is the answer of
    an API that works, and only no answer and a 5xx say it does not. The
    body is not read."""
    with _http(verify=ad_detector.api_verify(s)) as client:
        with client.stream("GET", f"{s['api_url']}/users", params={"limit": 1}, headers={"Accept": "application/json"}) as resp:
            status = resp.status_code
    if status >= 500:
        return False, f"HTTP {status}"
    if status in (401, 403):
        return True, f"answered, and asks for a token (HTTP {status})"
    if 200 <= status < 300:
        return True, f"answered a request that carried no token (HTTP {status}): see that it asks for one"
    if status == 404:
        return True, "answered (HTTP 404): is AD_DETECTOR_API_URL the API's address with its version?"
    return True, f"answered (HTTP {status})"


def _ad_detector_targets() -> dict[str, Check]:
    """The detector's API, while the webhook is served (with it off nothing
    of the gateway asks the API) and its address is set."""
    s = ad_detector.settings()
    if ad_detector.unavailable_reason(s) is not None or not s["api_url"]:
        return {}
    return {AD_DETECTOR_API: lambda: _ad_detector_api(s)}


def targets() -> dict[str, Check]:
    """What there is to check now, by name: only what the settings switch
    on. Never raises: a setting that cannot be read costs its check."""
    out: dict[str, Check] = {}

    def add(find: Callable[[], dict[str, Check]]) -> None:
        try:
            out.update(find())
        except Exception as exc:
            logger.warning("Status check: targets not read | error={}", type(exc).__name__)

    add(lambda: {KEYCLOAK: _keycloak} if auth.sso_provider() == "keycloak" and keycloak.settings()["jwks_url"] else {})
    add(lambda: {LANGFUSE: langfuse_reader.reachable} if langfuse_reader.is_configured() else {})

    def judge() -> dict[str, Check]:
        settings = config.get_guardrails_settings()
        judging = settings.get("active") and any(settings[scope]["mode"] != "off" for scope in config.GUARDRAILS_SCOPES)
        return {GUARDRAILS_JUDGE: lambda: _guardrails_judge(settings)} if judging else {}

    add(judge)
    add(_azure_targets)
    add(_mcp_targets)
    add(_ad_detector_targets)
    return out


def _try(check: Check) -> Outcome:
    try:
        ok, line = check()
    except Exception as exc:
        # httpx's own errors stringify to a host or to nothing: the type is the news.
        return False, f"not reached ({type(exc).__name__})"
    return bool(ok), " ".join(str(line or "").split())[:_DETAIL_MAX]


def check_all() -> dict[str, Outcome]:
    """Every target's outcome. Blocking; never raises."""
    results: dict[str, Outcome] = {}
    for name, check in targets().items():
        outcome = _try(check)
        if not outcome[0]:
            time.sleep(RETRY_AFTER_S)
            outcome = _try(check)
        results[name] = outcome
    return results


# ---------------------------------------------------------------------------
# The job and what the page reads
# ---------------------------------------------------------------------------

def run(session: Session) -> str:
    """One round: ask, then write. Everything is asked before the session is
    first used, so no database connection is held while a service answers."""
    results = check_all()
    now = _utcnow()
    known = {row.name: row for row in session.exec(select(StatusProbe)).all()}
    for name, (ok, line) in results.items():
        row = known.pop(name, None)
        if row is None:
            session.add(StatusProbe(name=name, ok=ok, detail=line, checked_at=now, since=now))
            changed = not ok
        else:
            changed = row.ok != ok
            if changed:
                row.since = now
            row.ok, row.detail, row.checked_at = ok, line, now
            session.add(row)
        if changed and not ok:
            logger.warning("Status check: {} is not answering | {}", name, line)
        elif changed:
            logger.info("Status check: {} is answering again", name)
    # A service that is no longer configured has nothing to say.
    for row in known.values():
        session.delete(row)
    session.commit()
    if not results:
        return "nothing to check"
    failing = sorted(name for name, (ok, _line) in results.items() if not ok)
    return f"{len(results)} checked, " + (f"{len(failing)} not answering: {', '.join(failing)}" if failing else "all answering")


def _local(value: datetime) -> str:
    return value.replace(tzinfo=timezone.utc).astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


def fresh_results(session: Session, now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """For the admin page: per name ``{ok, detail, checked, since, s_ago}``
    (times as Asia/Taipei text). Empty while the check is off, and without
    the rows too old to say anything about now."""
    interval = interval_seconds()
    if interval <= 0:
        return {}
    now = now or _utcnow()
    oldest = max(interval * _STALE_FACTOR, interval + _STALE_SLACK_S)
    out: dict[str, dict[str, Any]] = {}
    for row in session.exec(select(StatusProbe)).all():
        s_ago = (now - row.checked_at).total_seconds()
        if s_ago > oldest:
            continue
        out[row.name] = {
            "ok": bool(row.ok), "detail": row.detail, "checked": _local(row.checked_at),
            "since": _local(row.since), "s_ago": max(s_ago, 0.0),
        }
    return out


JOB = Job(name=JOB_NAME, interval=interval_seconds, run=run, quiet=True)
