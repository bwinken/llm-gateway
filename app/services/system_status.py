"""What the admin's *Status* tab shows: everything the gateway depends on,
and whether each looks right, in one place.

One card per kind of dependency (the on-prem servers, the cloud backends,
the database, the background jobs, the outside services, Keycloak), one row
per thing, and each row a state. The MCP gateway's cards (its sign-in and
token exchange, the servers registered behind it) are ``MCP_CARDS``, drawn the
same way on the admin's MCP gateway panel (``/admin/mcp``), not on the tab:

    ok          working, as far as the gateway has seen
    attention   something to fix or to look at
    idle        on, and nothing has used it yet: not the same as working
    off         not switched on

**The page asks nothing.** Opening it probes no server, signs in nowhere and
sends no mail: a probe at every page load would be one more thing a slow
downstream can hold up, and a page does not read Keycloak's Admin API. A row
is put together from what is already known:

- what the settings ask for (``.env``, ``config.toml``),
- what is recorded in the database (``scheduled_jobs``, the rollup's
  watermark, today's ``usage_logs``, the mail log, and ``status_probes``:
  what the background status check last heard from Keycloak, Langfuse, Guardrails'
  judge and each Azure endpoint), which is the same on every worker,
  and
- what the worker that renders the page has seen itself (its health check,
  its last request to each backend, its last call to Guardrails' judge, its signing keys):
  another worker may have seen something else.

The asking is ``status_probe``'s, a job one worker runs every few minutes:
one read per service, nothing written to any. Where it has an answer, a row
is green or red by that answer; where it has none (the check is off, or the
service is one it does not ask: Bedrock, mail), the row is as before.

So a row can say "nothing has used this yet", and it names where the proof
from end to end is (a *Test connection* button, a script). ``problems`` are
the rows whose trouble is the same on every worker; only those go to the
page's *Needs attention*, which would otherwise change with whichever worker
answered.

Knows no request and no router. It never raises: a row that cannot be put
together says so and spares the others, and it holds no secret.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import func, text
from sqlmodel import Session, select

from app.core import api_token, auth, config, keycloak, server_state
from app.core.logger import logger
from app.core.timeutil import LOCAL_TZ, local_day_start_utc
from app.models.schema import ClientMailLog, ScheduledJob, UsageLog
from app.services import (
    ad_detector,
    ad_detector_roles,
    billing,
    client_settings,
    guardrails,
    langfuse_reader,
    mailer,
    mcp_downstream,
    mcp_gateway,
    mcp_servers,
    metrics,
    offboarding,
    on_behalf_lookup,
    status_probe,
    usage_rollup,
)
from app.services.scheduler import Job

OK = "ok"
ATTENTION = "attention"
IDLE = "idle"
OFF = "off"

# The job loops look for work about once a minute (``scheduler.TICK_S``), so
# a job is only called late well past its interval.
_LATE_FACTOR = 3.0
_LATE_SLACK_S = 900.0
# Closed days the rollup may be behind before it is worth a look: one is
# ordinary (a day is rolled 15 minutes after it ends).
_ROLLUP_BEHIND_DAYS = 2
# Share of this worker's database connections in use that is worth a look.
_POOL_BUSY = 0.8
_MAIL_LOOK_BACK = 3
_DETAIL_MAX = 220
_ALIASES_SHOWN = 8


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def ago(seconds: float | None) -> str:
    if seconds is None:
        return ""
    if seconds < 90:
        return f"{int(seconds)} s ago"
    if seconds < 5400:
        return f"{int(seconds // 60)} min ago"
    return f"{int(seconds // 3600)} h ago"


def _every(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:g} s"
    if seconds < 3600:
        return f"{seconds / 60:g} min"
    if seconds < 172800:
        return f"{seconds / 3600:g} h"
    return f"{seconds / 86400:g} days"


def _local(value: Any) -> str:
    """A naive-UTC timestamp of the database as Asia/Taipei text."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return ""
    if not isinstance(value, datetime):
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _short(value: Any) -> str:
    out = " ".join(str(value or "").split())
    return out if len(out) <= _DETAIL_MAX else out[: _DETAIL_MAX - 1] + "…"


def _row(row_id: str, name: str, check: str = "") -> dict[str, Any]:
    """A row, off until its builder says otherwise. ``check`` is where the
    proof from end to end is; ``problems`` what goes to *Needs attention*."""
    return {"id": row_id, "name": name, "state": OFF, "label": "Off", "lines": [], "check": check, "problems": []}


def _set(row: dict[str, Any], state: str, label: str, *lines: str) -> dict[str, Any]:
    row["state"], row["label"] = state, label
    row["lines"].extend(line for line in lines if line)
    return row


def _unreadable(row_id: str, name: str, exc: Exception) -> dict[str, Any]:
    return _set(_row(row_id, name), ATTENTION, "Not read", f"This row could not be put together ({type(exc).__name__}).")


def _rows(builders: tuple[tuple[str, str, Callable[..., dict[str, Any]]], ...], *args: Any) -> list[dict[str, Any]]:
    """Each row from its builder; one that raises says so and spares the rest."""
    rows = []
    for row_id, name, build_row in builders:
        try:
            rows.append(build_row(*args))
        except Exception as exc:
            logger.warning("Status row failed | row={} error={}", row_id, type(exc).__name__)
            rows.append(_unreadable(row_id, name, exc))
    return rows


def _probes(known: dict) -> dict[str, dict[str, Any]]:
    """What the background status check last found (``status_probe``), by
    name: the same on every worker. Empty while it is off or not run yet."""
    return known.get("probes") or {}


def _not_answering(row: dict[str, Any], what: str, probe: dict[str, Any], *lines: str) -> dict[str, Any]:
    """A row whose service the status check could not reach: to look at, and
    for *Needs attention* (the check's record is every worker's)."""
    _set(row, ATTENTION, "Not answering", *lines,
         f"The status check, last at {probe['checked']}: {probe['detail']}. Not answering since {probe['since']}.")
    row["problems"].append(f"{what} is not answering since {probe['since']}: {probe['detail']}")
    return row


def _answering(probe: dict[str, Any]) -> str:
    return f"The status check, last at {probe['checked']}: {probe['detail']}."


# ---------------------------------------------------------------------------
# On-prem servers
# ---------------------------------------------------------------------------

def servers_card(session: Session, known: dict) -> dict[str, Any]:
    """One row per on-prem server (a base URL), from this worker's health
    check. A server that is down is already under *Needs attention* by its
    models, so nothing is added there."""
    by_url: dict[str, list[str]] = {}
    for alias, route in config.get_model_routing_snapshot().items():
        url = route.get("base_url") if isinstance(route, dict) else None
        if url:
            by_url.setdefault(str(url), []).append(alias)
    checked = server_state.all_health()
    rows = []
    for number, url in enumerate(sorted(by_url), start=1):
        row = _row(f"server-{number}", url, "Models → one of its models → Test connection")
        aliases = sorted(by_url[url])
        more = len(aliases) - _ALIASES_SHOWN
        models = "Models: " + ", ".join(aliases[:_ALIASES_SHOWN]) + (f" and {more} more" if more > 0 else "")
        if url not in checked:
            _set(row, IDLE, "Not checked yet", models, "This worker's health check has not reached it yet (it looks every 30 s).")
        elif checked[url]:
            load = server_state.get_metrics(url)
            _set(row, OK, "Up", models,
                 f"{load.get('running', 0)} running, {load.get('waiting', 0)} waiting." if load
                 else "Its /metrics did not answer, so its load is not known.")
        else:
            _set(row, ATTENTION, "Down", models,
                 "This worker's health check does not reach it: requests for its models go to their stand-in, or fail.")
        rows.append(row)
    return {
        "rows": rows,
        "empty": "No on-prem model is configured.",
        "note": "Each worker checks every server itself, every 30 seconds, and marks one down after two failed checks in a row.",
    }


# ---------------------------------------------------------------------------
# Cloud backends
# ---------------------------------------------------------------------------

def _served_today(session: Session) -> dict[str, tuple[int, str]]:
    """Per backend: the requests billed today (local day) and when the last
    one was. Today only, so it may read ``usage_logs``."""
    found = session.exec(
        select(UsageLog.backend, func.count(UsageLog.id), func.max(UsageLog.created_at))
        .where(UsageLog.created_at >= local_day_start_utc())
        .group_by(UsageLog.backend)
    ).all()
    return {str(backend): (int(count or 0), _local(last)) for backend, count, last in found}


def _failure_text(seen: dict[str, Any]) -> str:
    return f"{seen['status']}: {seen['kind']}" if seen["kind"] else f"HTTP {seen['status']}"


def _cloud_row(
    row_id: str, name: str, backend: str, models: dict, today: dict, seen: dict, check: str,
    probes: dict | None = None,
) -> dict[str, Any]:
    """``probes``: the status check's results for this backend's endpoints
    (Azure's; Bedrock has no read that is free, so it has none)."""
    row = _row(row_id, name, check)
    if not models:
        return _set(row, OFF, "Not configured", "No model of this backend is in config.toml.")
    probes = probes or {}
    count, last = today.get(backend, (0, ""))
    mine = seen.get(backend) or {}
    configured = f"{len(models)} model{'' if len(models) == 1 else 's'} configured."
    served = (
        f"{count} request{'' if count == 1 else 's'} served today, the last at {last}." if count
        else "No request has been served today."
    )
    failed = mine.get("failed_s_ago")
    # The downstream not answering as a service does (a connection that
    # failed, a 5xx), as opposed to it refusing one request (a 4xx).
    broken = failed is not None and (bool(mine.get("kind")) or int(mine.get("status") or 0) >= 500)
    down = {target: probe for target, probe in sorted(probes.items()) if not probe["ok"]}
    if down:
        _set(row, ATTENTION, "Not answering", configured, served)
        for target, probe in down.items():
            host = target.split(":", 1)[-1]
            row["lines"].append(f"The status check, last at {probe['checked']}: {host}: {probe['detail']}. "
                                f"Not answering since {probe['since']}.")
            row["problems"].append(f"{name} ({host}) is not answering since {probe['since']}: {probe['detail']}")
        return row
    checked = "; ".join(
        f"{target.split(':', 1)[-1]}: {probe['detail']}" for target, probe in sorted(probes.items())
    )
    checked = f"The status check, last at {next(iter(probes.values()))['checked']}: {checked}." if probes else ""
    if broken:
        return _set(
            row, ATTENTION, "Last request failed", configured, served,
            f"This worker's last request to it failed {ago(failed)} ({_failure_text(mine)}).", checked,
        )
    refused = (
        f"This worker's last request to it was refused {ago(failed)} ({_failure_text(mine)}): "
        "the service answered, so that is a limit or the request itself, not the connection."
        if failed is not None else ""
    )
    if count or mine.get("served_s_ago") is not None or probes:
        return _set(row, OK, "OK", configured, served, refused, checked)
    return _set(row, IDLE, "Not used today", configured, served, refused,
                "Nothing has been seen working today, and the status check does not ask this backend.")


def cloud_card(session: Session, known: dict) -> dict[str, Any]:
    today = _served_today(session)
    seen = billing.outcomes()
    azure = {name: probe for name, probe in _probes(known).items() if name.startswith(status_probe.AZURE_PREFIX)}
    return {
        "rows": _rows((
            ("azure", "Azure OpenAI", lambda: _cloud_row(
                "azure", "Azure OpenAI", "azure", config.get_azure_models_snapshot(), today, seen,
                "uv run python scripts/azure_latency_probe.py", azure)),
            ("bedrock", "AWS Bedrock", lambda: _cloud_row(
                "bedrock", "AWS Bedrock", "bedrock", config.get_bedrock_models_snapshot(), today, seen,
                "One request to an AWS model, from an account with AWS access")),
        )),
        "note": "What is known of a cloud backend is the requests it served today (every worker's), how this "
                "worker's last one went and, for Azure, the status check's read of each endpoint's model list. "
                "AWS Bedrock has no read that is free, so it is not asked.",
    }


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def _engine_of(session: Session) -> Any:
    bind = session.get_bind()
    return getattr(bind, "engine", bind)


def _connection_row(session: Session) -> dict[str, Any]:
    row = _row("db-connection", "Connection", "GET /readyz")
    engine = _engine_of(session)
    session.exec(select(1)).first()
    lines = [f"{engine.dialect.name}: this page was read from it."]
    state, label = OK, "Reachable"
    pool = engine.pool
    try:
        in_use = int(pool.checkedout())
        size = int(pool.size()) + max(int(getattr(pool, "_max_overflow", 0) or 0), 0)
    except Exception:
        in_use = size = 0   # a pool that does not count (SQLite in the tests)
    if size > 0:
        lines.append(f"This worker has {in_use} of its {size} connections in use.")
        if in_use >= size * _POOL_BUSY:
            state, label = ATTENTION, "Pool nearly full"
            lines.append("A request that finds none free waits, then fails: look for what is holding them (a long query, a stuck job).")
    return _set(row, state, label, *lines)


_code_revisions: tuple[frozenset[str], frozenset[str]] | None = None


def _revisions_of_the_code() -> tuple[frozenset[str], frozenset[str]]:
    """(heads, every revision) of the migrations this code ships. Read once:
    the files do not change while the gateway runs."""
    global _code_revisions
    if _code_revisions is None:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        root = Path(__file__).resolve().parents[2]
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "alembic"))
        script = ScriptDirectory.from_config(cfg)
        _code_revisions = (
            frozenset(script.get_heads()),
            frozenset(rev.revision for rev in script.walk_revisions()),
        )
    return _code_revisions


def _schema_row(session: Session) -> dict[str, Any]:
    row = _row("db-schema", "Schema (migrations)", "uv run alembic current")
    try:
        # A connection of its own: a failed statement must not end the
        # transaction the rest of the page reads in.
        with _engine_of(session).connect() as conn:
            found = frozenset(str(r[0]) for r in conn.execute(text("SELECT version_num FROM alembic_version")).all())
    except Exception:
        return _set(row, IDLE, "Not known", "The database has no migration record to read (a database not made by alembic).")
    try:
        heads, known = _revisions_of_the_code()
    except Exception as exc:
        return _set(row, IDLE, "Not known",
                    f"The database is at {', '.join(sorted(found)) or 'no revision'}; "
                    f"the migrations this code ships could not be read ({type(exc).__name__}).")
    at = ", ".join(sorted(found)) or "no revision"
    if found == heads:
        return _set(row, OK, "Up to date", f"The database is at {at}, the newest migration this code ships.")
    if found and not found <= known:
        _set(row, ATTENTION, "Newer than the code",
             f"The database is at {at}, a migration this code does not have: it was upgraded for a newer release. "
             "Restart the gateway on that release.")
        row["problems"].append(f"The database schema ({at}) is newer than the running code: restart the gateway on the new release")
        return row
    _set(row, ATTENTION, "Behind the code",
         f"The database is at {at}; this code expects {', '.join(sorted(heads))}. "
         "Run alembic upgrade head, then restart: pages and jobs that need the new tables fail until then.")
    row["problems"].append(f"The database schema is behind the running code (at {at}): run alembic upgrade head")
    return row


def database_card(session: Session, known: dict) -> dict[str, Any]:
    return {
        "rows": _rows((
            ("db-connection", "Connection", lambda: _connection_row(session)),
            ("db-schema", "Schema (migrations)", lambda: _schema_row(session)),
        )),
    }


# ---------------------------------------------------------------------------
# Background jobs
# ---------------------------------------------------------------------------

_JOB_LABELS = {
    "anomaly_scan": "Anomaly scan",
    "usage_log_retention": "Usage-log retention",
    "client_rule_mail": "Mail (client rules, model changes, replaced keys)",
    "weekly_reports": "Weekly reports",
    "offboarding": "Leaver and department check",
    "unused_keys": "Unused API keys",
    "cloud_overflow": "Peak overflow",
    "status_probe": "Status check (outside services)",
    "ad_detector_roles": "AD detector: role check",
}
# Jobs whose failed run the page's *Needs attention* already says, from the
# same row of ``scheduled_jobs`` (``offboarding.status``, ``unused_keys.status``).
_SAID_ELSEWHERE = frozenset({"offboarding", "unused_keys"})


def jobs() -> tuple[Job, ...]:
    """Every in-gateway periodic job: the ones the lifespan starts a loop
    for (``app/main.py``). A new job is added here in the same change
    (``tests/test_system_status.py`` fails otherwise)."""
    from app.services import ad_detector_roles, client_mail, overflow, unused_keys, weekly_reports
    from app.services.anomaly_scan import SCAN_JOB
    from app.services.usage_retention import RETENTION_JOB

    return (
        SCAN_JOB, RETENTION_JOB, client_mail.MAIL_JOB, weekly_reports.JOB, offboarding.JOB, unused_keys.JOB,
        overflow.JOB, status_probe.JOB, ad_detector_roles.JOB,
    )


def _job_row(session: Session, job: Job, now: datetime) -> dict[str, Any]:
    name = _JOB_LABELS.get(job.name, job.name)
    row = _row(f"job-{job.name}", name, f"The gateway's log: \"Scheduled job {job.name}\"")
    interval = float(job.interval())
    if interval <= 0:
        return _set(row, OFF, "Off", "Not running: it is switched off, or the setting that turns it on is not set.")
    record = session.get(ScheduledJob, job.name)
    every = f"Due every {_every(interval)}."
    if record is None or record.last_started_at is None:
        return _set(row, IDLE, "Not run yet", every, "No worker has run it yet (the first run is within a minute or two of a start).")
    started = _local(record.last_started_at)
    late_after = max(interval * _LATE_FACTOR, interval + _LATE_SLACK_S)
    if (now - record.last_started_at).total_seconds() > late_after:
        _set(row, ATTENTION, "Not running", every,
             f"It last started at {started} and no worker has taken it since: is the gateway's job loop alive?")
        row["problems"].append(f"Background job '{name}' has not run since {started} (due every {_every(interval)})")
        return row
    if record.last_status == "error":
        _set(row, ATTENTION, "Last run failed", every,
             f"The run that started at {started} failed: {_short(record.last_detail) or 'no detail'}")
        if job.name not in _SAID_ELSEWHERE:
            row["problems"].append(f"Background job '{name}' failed at {_local(record.last_finished_at) or started}")
        return row
    if record.last_status == "running":
        return _set(row, OK, "Running", every, f"Started at {started}.")
    return _set(row, OK, "OK", every,
                f"Last run at {_local(record.last_finished_at) or started}"
                + (f": {_short(record.last_detail)}" if record.last_detail else "."))


def _rollup_row(session: Session) -> dict[str, Any]:
    row = _row("job-usage-rollup", "Daily usage rollup (usage_daily)", "uv run python scripts/rollup_usage_daily.py")
    interval = usage_rollup.interval_seconds()
    through = usage_rollup.rolled_through(session)
    through_text = f"Rolled up through {through.isoformat()}." if through else "Nothing is rolled up yet."
    pending = usage_rollup.pending_days(session)
    waiting = f"{len(pending)} closed day{'' if len(pending) == 1 else 's'} waiting" + (
        f" ({pending[0].isoformat()} to {pending[-1].isoformat()})." if len(pending) > 1
        else f" ({pending[0].isoformat()})." if pending else "."
    )
    if interval <= 0:
        return _set(row, OFF, "Off", through_text,
                    "USAGE_ROLLUP_INTERVAL_S is 0: reports read usage_logs for every day after that, "
                    "which stays correct and gets slower as days pile up.")
    if len(pending) >= _ROLLUP_BEHIND_DAYS:
        _set(row, ATTENTION, "Behind", through_text, waiting,
             "Reports stay correct (they read usage_logs for those days) and get slower.")
        row["problems"].append(f"The daily usage rollup is {len(pending)} days behind")
        return row
    return _set(row, OK, "OK", through_text, waiting if pending else "No closed day is waiting.")


def jobs_card(session: Session, known: dict) -> dict[str, Any]:
    now = _utcnow()
    builders: list[tuple[str, str, Callable[[], dict[str, Any]]]] = [
        ("job-usage-rollup", "Daily usage rollup (usage_daily)", lambda: _rollup_row(session)),
    ]
    for job in jobs():
        builders.append((f"job-{job.name}", _JOB_LABELS.get(job.name, job.name),
                         lambda job=job: _job_row(session, job, now)))
    return {
        "rows": _rows(tuple(builders)),
        "note": "A job runs inside the gateway, on whichever worker claims it; what is shown is its record in the "
                "database, the same on every worker. Times in Asia/Taipei.",
    }


# ---------------------------------------------------------------------------
# Outside services and files
# ---------------------------------------------------------------------------

def _langfuse_row(probe: dict | None = None) -> dict[str, Any]:
    row = _row("langfuse", "Langfuse (traces)", "Langfuse → Tracing: a request of the last minutes")
    names = ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")
    present = [name for name in names if os.getenv(name)]
    if not present:
        return _set(row, OFF, "Off", "Not configured (LANGFUSE_* in .env): nothing is recorded there.")
    monitoring = langfuse_reader.monitoring()
    if not monitoring["on"]:
        missing = [name for name in names if name not in present]
        if missing:
            return _set(row, ATTENTION, "Not set", f"Set in part only: {', '.join(missing)} is missing, so nothing is recorded.")
        return _set(row, OFF, "Off", monitoring["reason"])
    recording = f"Recording to {langfuse_reader.host()}, sample rate {langfuse_reader.sample_rate():g}."
    if probe and not probe["ok"]:
        return _not_answering(row, "Langfuse", probe, recording,
                              "Requests are served all the same; their records are lost meanwhile.")
    background = ("A record is sent in the background and a failed one is in the gateway's log only: "
                  "that each one arrives is not seen from here.")
    if probe:
        return _set(row, OK, "Answering", recording, _answering(probe), background)
    return _set(row, IDLE, "On, not verified", recording, background)


def _mail_row(session: Session) -> dict[str, Any]:
    row = _row("mail", "Mail (Exchange)", "Clients → Client rules → Send test mail")
    status = mailer.status()
    if not status["enabled"]:
        if len(status["missing"]) >= 5:
            return _set(row, OFF, "Off", "Not configured (EXCHANGE_* and COMPANY_EMAIL_DOMAIN in .env): no mail is sent.")
        return _set(row, ATTENTION, "Not set", "Set in part only, so no mail is sent. Missing: " + ", ".join(status["missing"]) + ".")
    recent = session.exec(select(ClientMailLog).order_by(ClientMailLog.id.desc()).limit(_MAIL_LOOK_BACK)).all()  # type: ignore[union-attr]
    server = f"Sending as {status['sender']} through {status['server']}."
    if not recent:
        return _set(row, IDLE, "Nothing sent yet", server, "No mail has been tried yet, so it has not been seen working.")
    newest = recent[0]
    if newest.ok:
        return _set(row, OK, "OK", server, f"The last mail was sent at {_local(newest.created_at)}.")
    _set(row, ATTENTION, "Last mail failed", server,
         f"The last mail, at {_local(newest.created_at)}, was not sent: {_short(newest.error) or 'no detail'}")
    if len(recent) >= _MAIL_LOOK_BACK and not any(entry.ok for entry in recent):
        # One address that bounces is not the mail server being down.
        row["problems"].append(f"The last {len(recent)} mails were not sent: see Clients → Mail log")
    return row


def _guardrails_row(probe: dict | None = None) -> dict[str, Any]:
    """Guardrails' judge model: its settings, whether the status check found its
    server answering (a read of its model list: that it is there and serves
    the model, not that it judges) and how this worker's last call to it
    went."""
    row = _row("guardrails", "Guardrails (judge model)", "Security → Guardrails → Try a text")
    settings = config.get_guardrails_settings()
    problem = config.guardrails_file_problem()
    if problem:
        # The settings in force are not the file's: say so before anything else.
        return _set(
            row, ATTENTION, "guardrails.toml cannot be read",
            f"{config.GUARDRAILS_PATH.name} as it is on disk does not parse ({problem}). This worker keeps the settings "
            "it read before, or the defaults (Guardrails off) if it started with the file like this; a worker that "
            "restarts loses them. Fix the file or remove it.",
        )
    if not settings.get("active"):
        return _set(row, OFF, "Off",
                    "Enabled without a base URL or a model: nothing is judged." if settings.get("enabled")
                    else "Not enabled: nothing is judged.")
    on = [scope for scope in config.GUARDRAILS_SCOPES if guardrails.judges(settings, scope)]
    if not on:
        return _set(row, OFF, "Off", "Enabled, but both groups are Off in every scope (or have no policy and no category there): nothing is judged.")
    closed = [scope for scope in on if settings[scope]["mode"] == "block" and settings[scope]["on_failure"] == "closed"]
    # Per scope, what each group asking there is set to: "input_cloud (DLP block, Conduct monitor)".
    mode = (f"Judging with {settings.get('model')}: " + ", ".join(
        f"{scope} (" + ", ".join(
            f"{config.GUARDRAILS_GROUP_TITLES[group]} {settings[group][scope]['mode']}" for group in settings[scope]["groups"]
        ) + ")" for scope in on) + ".")
    unjudged = (
        f"While the judge does not answer, {', '.join(closed)} "
        f"{'refuses' if len(closed) == 1 else 'refuse'} its traffic (fails closed); the other scopes serve theirs unjudged."
        if closed else "Requests are served all the same, unjudged: every scope that is on fails open."
    )
    if probe and not probe["ok"]:
        return _not_answering(row, "The Guardrails judge", probe, mode, unjudged)
    checked = _answering(probe) if probe else ""
    last = guardrails.last_call()
    if last["s_ago"] is None:
        if probe:
            return _set(row, OK, "Answering", mode, checked, "This worker has judged nothing yet.")
        return _set(row, IDLE, "On, not used yet", mode, "This worker has judged nothing yet.")
    if last["judged"]:
        return _set(row, OK, "OK", mode, f"The judge answered this worker's last call {ago(last['s_ago'])}.", checked)
    return _set(
        row, ATTENTION, "Judge not judging", mode,
        f"This worker's last call to the judge gave no verdict {ago(last['s_ago'])} "
        f"({last['status']}{': ' + last['detail'] if last['detail'] else ''}). " + unjudged, checked,
    )


def _ad_detector_row(session: Session) -> dict[str, Any]:
    """Changes in the directory, posted by its change detector: whether the
    webhook is served and what the events taken so far say (the database's
    records: nothing here asks the detector anything)."""
    row = _row("ad-detector", "AD detector (directory change events)", "uv run python scripts/ad_detector_preflight.py")
    st = ad_detector.status(session)
    if not st["asked"]:
        return _set(row, OFF, "Off",
                    f"AD_DETECTOR_ENABLED is not on: POST {ad_detector.ROUTE} answers 404, and a person who left is "
                    "found by the hourly leaver check alone.")
    if st["reason"]:
        _set(row, ATTENTION, "Cannot work", f"AD_DETECTOR_ENABLED is on but the webhook is not served: {st['reason']}.")
        row["problems"].append(f"The AD detector is on but its webhook is not served: {st['reason']}")
        return row
    row["lines"].append(
        f"POST {ad_detector.ROUTE} is served. A person the directory reports disabled or deleted is "
        + ("disabled here by the gateway (AD_DETECTOR_MODE=enforce)" if st["mode"] == "enforce"
           else "marked for an admin to disable (AD_DETECTOR_MODE=monitor)")
        + "; a department that changed there is written here."
    )
    resync = "the AD detector page's button (/admin/ad-detector), or uv run python scripts/ad_detector_resync.py"
    look: list[str] = []
    if st["mode_invalid"]:
        look.append("AD_DETECTOR_MODE is neither monitor nor enforce: it is taken as monitor, so accounts are "
                    "marked and never disabled by an event.")
    if st["removed_at"]:
        look.append(f"The detector said at {_local(st['removed_at'])} that this gateway's webhook was removed there: "
                    "no event arrives until it is added again.")
    elif st["off_since"]:
        look.append(f"The detector said at {_local(st['off_since'])} that this gateway's webhook was switched off there: "
                    "no event arrives, and what happens meanwhile is not sent later.")
    elif st["gap"]:
        look.append(f"The webhook was switched off at the detector until {_local(st['gap']['until'])}: what happened "
                    f"meanwhile was not sent. Ask for everybody again: {resync}")
    sync = st["sync"]
    if sync and sync["completed_at"] and not sync["aligned"]:
        look.append(f"The last resync ({_local(sync['completed_at'])}) was not seen whole: {sync['users_seen']} of "
                    f"{sync['users_total']} people. Nothing was concluded from it; ask again: {resync}")
    for entry in st["renamed"][:_ALIASES_SHOWN]:
        look.append(f"{entry['from']} was renamed {entry['to']} in the directory: the account still carries the old "
                    "name, and the person's next sign-in makes a new one.")
    if len(st["renamed"]) > _ALIASES_SHOWN:
        look.append(f"... and {len(st['renamed']) - _ALIASES_SHOWN} more renamed people.")
    refused = _refused_lines(st, row, look)
    _role_check_lines(session, row, look)
    if sync and sync["aligned"] and not look:
        row["lines"].append(
            f"The last resync was seen whole at {_local(sync['completed_at'])}: {sync['users_seen']} people"
            + (f"; {sync['absent']} the gateway knew were not in it and were taken as deleted." if sync["absent"] else ".")
        )
    if look:
        _set(row, ATTENTION, "Deliveries refused" if refused else "To look at", *look)
        # Records of the database, the same on every worker.
        row["problems"].extend(f"AD detector: {line}" for line in look)
        return row
    if st["last_event_at"] is None:
        if st["refused"]:
            return _set(row, IDLE, "On, no event yet", "No event of the detector's has been taken yet.")
        return _set(row, IDLE, "On, no event yet",
                    "No event has arrived yet, so it has not been seen working. A delivery the gateway refuses is "
                    "said here within a minute, so none has reached it: is this gateway's webhook in the "
                    "detector's configuration, with this address? The preflight's --url tries the address.")
    return _set(row, OK, "OK", f"The last event was taken at {_local(st['last_event_at'])}; "
                               f"{st['people']} people of the directory are known.")


# Why a delivery was not taken, and what to do about it, by the kind counted
# (``ad_detector.note_refusal``). A sentence each: nothing of a delivery is kept.
_REFUSED = {
    ad_detector.BAD_SIGNATURE: (
        "the signature does not match",
        "The detector signs with another secret than AD_DETECTOR_WEBHOOK_SECRET (or something in between rewrites "
        "the body). Its events wait there and are sent again once the two agree."),
    ad_detector.UNSUPPORTED_VERSION: (
        "signed, in an event format this gateway does not read",
        "The detector sends a newer format: its events wait there, each behind the first, until the gateway reads it."),
    ad_detector.NOT_AN_EVENT: (
        "signed, and not an event the gateway can read",
        "The gateway's log names what was missing (AD detector | refused). The detector sends it again, and every "
        "later event waits behind it."),
    ad_detector.TOO_LARGE: (
        "larger than the gateway takes for one event",
        "A batch of a resync, most likely: the detector sends it again and the rest waits behind it."),
    ad_detector.FAILED: (
        "the gateway failed while taking it",
        "The gateway's log has the error. The detector sends it again."),
}


def _times(count: int) -> str:
    return "1 delivery was" if count == 1 else f"{count} deliveries were"


def _refused_lines(st: dict[str, Any], row: dict[str, Any], look: list[str]) -> bool:
    """What was refused lately and not followed by an event taken
    (``ad_detector.refusals``): the reason nothing arrives, said where the
    admin looks. Whether any of it is to look at."""
    found = False
    for entry in st["refused"]:
        when = f"since {_local(entry['since'])}, the last at {_local(entry['last_at'])}"
        if entry["kind"] in _REFUSED:
            why, fix = _REFUSED[entry["kind"]]
            look.append(f"{_times(entry['count'])} refused {when}: {why}. {fix}")
            found = True
        elif entry["kind"] == ad_detector.PROBE:
            row["lines"].append(f"The preflight's request (a signature wrong on purpose) reached this gateway at "
                                f"{_local(entry['last_at'])}: the address it was given leads here.")
        elif entry["kind"] == ad_detector.NO_SIGNATURE:
            row["lines"].append(f"{_times(entry['count'])} refused {when} for carrying no signature: not the "
                                "detector's, which signs everything it sends.")
    return found


def _ad_detector_api_row(session: Session, probe: dict | None = None) -> dict[str, Any]:
    """The other direction: the detector's API, which the gateway asks (a
    resync, the role check). The settings, what the status check heard (one
    request without a token) and the role check's own record: nothing here
    signs in or asks the detector anything."""
    row = _row("ad-detector-api", "AD detector (its API)", "uv run python scripts/ad_detector_preflight.py")
    s = ad_detector.settings()
    if ad_detector.unavailable_reason(s) is not None:
        return _set(row, OFF, "Off", "The AD detector's webhook is not served, so nothing of the gateway asks its API.")
    roles = ad_detector_roles.status(session)
    missing = ad_detector.missing_for_api(s)
    if len(missing) == 4:
        return _set(row, OFF, "Not set",
                    "AD_DETECTOR_API_URL and the module's Keycloak client (AD_DETECTOR_KEYCLOAK_*) are not set. Events "
                    "are taken without them; asking for everybody again (a resync) and the role check need them.")
    if missing:
        _set(row, ATTENTION, "Set in part",
             f"Not set: {', '.join(missing)}. No resync can be asked for and nobody's roles are read until they are.")
        if not (roles["asked"] and roles["reason"]):   # the role check's line says it already
            row["problems"].append(f"AD detector: its API is set in part only ({', '.join(missing)} missing)")
        return row
    row["lines"].append(
        f"Asked as the Keycloak client '{s['client_id']}', for a resync"
        + (f" of the webhook '{s['webhook_name']}'" if s["webhook_name"] else "")
        + (" and by the role check." if roles["asked"] and not roles["reason"] else "; the role check is off.")
    )
    if not s["webhook_name"]:
        row["lines"].append("AD_DETECTOR_WEBHOOK_NAME is not set: a resync cannot be asked for.")
    if roles["asked"] and not roles["reason"] and roles["read_at"]:
        token = (f"With the client's token: the role check last read everybody at {_local(roles['read_at'])}, so "
                 "the sign-in and the API's answer to it worked then.")
    elif roles["asked"] and not roles["reason"]:
        token = ("With the client's token: the role check has not read yet, or its last read failed "
                 "(Background jobs → AD detector: role check says which).")
    else:
        token = ("The status check carries no token, so the client's sign-in and what the API answers to it are "
                 "not seen from here: the preflight signs in and reads one person.")
    if probe and not probe["ok"]:
        return _not_answering(row, "The AD detector's API", probe, token,
                              "If the detector itself is down, no event arrives either; what happens in the "
                              "directory meanwhile is found by the hourly leaver check.")
    if probe:
        return _set(row, OK, "Answering", _answering(probe), token)
    return _set(row, IDLE, "On, not verified", token)


def _names(names: list[str]) -> str:
    shown = ", ".join(names[:_ALIASES_SHOWN])
    return shown + (f" and {len(names) - _ALIASES_SHOWN} more" if len(names) > _ALIASES_SHOWN else "")


def _role_check_lines(session: Session, row: dict[str, Any], look: list[str]) -> None:
    """The role check's part of the AD detector's row (``ad_detector_roles``:
    a person who lost the gateway's role is suspended until it is back),
    from its records. Nothing while it is not asked for."""
    st = ad_detector_roles.status(session)
    if not st["asked"]:
        return
    if st["reason"]:
        look.append(f"AD_DETECTOR_ROLE_CHECK_ENABLED is on but nobody's roles are read: {st['reason']}.")
        return
    acts = ("suspended until they have one again" if st["mode"] == "enforce"
            else "listed here for an admin (AD_DETECTOR_MODE=monitor)")
    seen = (f"last read at {_local(st['read_at'])}, {st['known']} people known" if st["read_at"]
            else "not read yet, or the last read failed (Background jobs → AD detector: role check)")
    row["lines"].append(f"Role check: a person who lost every role of '{st['client']}' that lets them in is {acts}; {seen}.")
    if st["suspended"]:
        row["lines"].append(f"Suspended while without a role, and enabled again by the check when it is back: "
                            f"{_names(st['suspended'])}.")
    if st["waiting"] and st["mode"] == "enforce":
        row["lines"].append(f"Without a role and due to be suspended at the check's next run: {_names(st['waiting'])}.")
    elif st["waiting"]:
        look.append(f"{len(st['waiting'])} people lost every role of '{st['client']}' that lets them in and their key "
                    f"still works: {_names(st['waiting'])}. Disable the account, give the role back, or let the check "
                    "do it (AD_DETECTOR_MODE=enforce).")


def _config_row() -> dict[str, Any]:
    row = _row("config", "config.toml", "Models: the models listed there are the file's")
    path = config._active_config_path()
    if path == config._EXAMPLE_CONFIG_PATH:
        return _set(row, ATTENTION, "The example file",
                    f"{config._CONFIG_PATH} does not exist, so the gateway is running on {path.name}: "
                    "its models are examples. Copy it to config.toml before serving real traffic.")
    return _set(row, OK, "OK", f"Read from {path}.")


def _client_settings_row() -> dict[str, Any]:
    row = _row("client-settings", "client_settings.json", "Clients → Client setup")
    status = client_settings.status()
    if status.get("error"):
        _set(row, ATTENTION, "Not readable",
             f"The file is not in force: {_short(status['error'])}",
             "GET /v1/settings keeps answering with the last fields that were good.")
        row["problems"].append("client_settings.json cannot be read: see Clients → Client setup")
        return row
    fields = f"{status['fields']} field{'' if status['fields'] == 1 else 's'} offered by GET /v1/settings."
    if status.get("customized"):
        return _set(row, OK, "OK", f"Read from {status['path']}.", fields)
    return _set(row, OK, "The example file", "No client_settings.json yet: the example's fields are served.", fields)


def _metrics_row() -> dict[str, Any]:
    row = _row("metrics", "Prometheus metrics", "GET /metrics")
    if not metrics.enabled():
        return _set(row, OFF, "Off", "METRICS_ENABLED is not on: GET /metrics answers 404.")
    return _set(row, OK, "On", "Served at GET /metrics, summed over the workers.")


def ad_detector_rows(session: Session) -> list[dict[str, Any]]:
    """The AD detector's two rows as the Status tab draws them (what the
    detector posts, and the detector's API), for the admin's AD detector
    page: the same records and the same words in both places. Asks nothing:
    the API's row is what the status check last heard. Never raises."""
    try:
        probes = status_probe.fresh_results(session)
    except Exception as exc:   # e.g. before `alembic upgrade`
        logger.warning("Status check results not read | error={}", type(exc).__name__)
        try:
            session.rollback()
        except Exception:
            pass
        probes = {}
    rows = _rows((
        ("ad-detector", "AD detector (directory change events)", lambda: _ad_detector_row(session)),
        ("ad-detector-api", "AD detector (its API)",
         lambda: _ad_detector_api_row(session, probes.get(status_probe.AD_DETECTOR_API))),
    ))
    for row in rows:
        row["tip"] = _tip(row)
    return rows


def services_card(session: Session, known: dict) -> dict[str, Any]:
    probes = _probes(known)
    return {
        "rows": _rows((
            ("langfuse", "Langfuse (traces)", lambda: _langfuse_row(probes.get(status_probe.LANGFUSE))),
            ("mail", "Mail (Exchange)", lambda: _mail_row(session)),
            ("guardrails", "Guardrails (judge model)", lambda: _guardrails_row(probes.get(status_probe.GUARDRAILS_JUDGE))),
            ("ad-detector", "AD detector (directory change events)", lambda: _ad_detector_row(session)),
            ("ad-detector-api", "AD detector (its API)",
             lambda: _ad_detector_api_row(session, probes.get(status_probe.AD_DETECTOR_API))),
            ("config", "config.toml", _config_row),
            ("client-settings", "client_settings.json", _client_settings_row),
            ("metrics", "Prometheus metrics", _metrics_row),
        )),
    }


# ---------------------------------------------------------------------------
# Keycloak
# ---------------------------------------------------------------------------
# The script that proves each of these rows is named by the template, by the
# row's id: the preflights are scripts, and nothing of one runs in the gateway.

def _kc_sign_in(leavers: dict, probe: dict | None = None) -> dict[str, Any]:
    row = _row("sign-in", "Sign-in (token check)")
    provider = auth.sso_provider()
    if provider != "keycloak":
        return _set(row, OFF, "AuthCenter" if provider == "authcenter" else provider,
                    "Sign-in is AuthCenter's (SSO_PROVIDER): no Keycloak token is checked.")
    kc = keycloak.settings()
    row["lines"].append(f"Realm {kc['issuer'] or '(KEYCLOAK_ISSUER_URL is not set)'} · client {kc['client_id']}")
    roles = keycloak.role_settings()
    row["lines"].append(
        "Roles of the client: admin = " + (", ".join(roles["admin"]) or "none")
        + " · users (parent company) = " + (", ".join(roles["user"]) or "none")
        + " · users (subsidiary) = " + (", ".join(roles["subsidiary"]) or "none")
    )
    keys = keycloak.keys_status()
    mine_failed = (
        f"This worker's last read of the realm's signing keys failed {ago(keys['failed_s_ago'])} ({keys['error'] or 'error'}). "
        + (f"The {keys['known']} read {ago(keys['read_s_ago'])} are still used."
           if keys["known"] else "It knows no key: it can verify no token until a read works.")
    ) if keys["failed_s_ago"] is not None else ""
    mine_read = (
        f"This worker read {keys['known']} signing key{'' if keys['known'] == 1 else 's'} from the realm {ago(keys['read_s_ago'])}."
        if keys["known"] else "This worker has not read the realm's signing keys yet: it does at the first token it checks."
    )
    if probe and not probe["ok"]:
        _not_answering(
            row, "Keycloak", probe,
            mine_failed or (mine_read + (" A token signed with one of them is still accepted." if keys["known"] else "")),
        )
    elif probe and (keys["failed_s_ago"] is None or probe["s_ago"] < keys["failed_s_ago"]):
        # The check's read is every worker's news, and newer than this worker's own failed one.
        _set(row, OK, "Answering", _answering(probe), mine_read if not mine_failed else
             "This worker's own last read failed before that; it reads again at the next key it does not know.")
    elif mine_failed:
        _set(row, ATTENTION, "Keys not read", mine_failed)
    elif keys["known"]:
        _set(row, OK, "OK", mine_read)
    else:
        _set(row, IDLE, "Not read yet", mine_read)
    for problem in roles["problems"]:
        row["state"], row["label"] = ATTENTION, "Role lists"
        row["problems"].append(f"Keycloak role lists: {problem}")
    return row


def _kc_directory(leavers: dict) -> dict[str, Any]:
    row = _row("directory", "Directory client (leaver check, on-behalf lookup)")
    s = offboarding.settings()
    mode = s["mode"]
    lookup_on = bool(on_behalf_lookup.settings()["enabled"])
    if mode == "off" and not lookup_on:
        return _set(row, OFF, "Not used",
                    "Neither the leaver check (OFFBOARDING_MODE) nor the on-behalf lookup is on: nothing reads Keycloak's users.")
    missing = offboarding.missing_settings(s)
    if missing:
        return _set(row, ATTENTION, "Not set", "Not set in .env: " + ", ".join(missing) + ".")
    row["lines"].append(f"Client {s['client_id']} at {s['realm_url']}")
    if mode == "off":
        return _set(row, IDLE, "Lookup only",
                    "The leaver check is off; only the on-behalf lookup reads with this client (the next row).")
    problem, checked = leavers.get("problem") or "", leavers.get("checked_label") or ""
    if problem:
        return _set(row, ATTENTION, "Check failing",
                    f"The leaver check ({mode}) is not working{', last tried ' + checked if checked else ''}: {problem}")
    if checked:
        return _set(row, OK, "OK", f"The leaver check ({mode}) last read Keycloak's users at {checked}.")
    return _set(row, IDLE, "No check yet", f"The leaver check is on ({mode}) and has not run yet.")


def _kc_lookup(leavers: dict) -> dict[str, Any]:
    row = _row("lookup", "On-behalf lookup")
    st = on_behalf_lookup.status()
    if not st["asked"]:
        return _set(row, OFF, "Off",
                    "ON_BEHALF_LOOKUP_ENABLED is not on: an application naming a user who has no account gets a 403.")
    if st["reason"]:
        _set(row, ATTENTION, "Cannot work", f"ON_BEHALF_LOOKUP_ENABLED is on but nobody is looked up: {st['reason']}.")
        row["problems"].append(f"On-behalf lookup is on but cannot work: {st['reason']}")
        return row
    if st["failed_s_ago"] is not None:
        return _set(
            row, ATTENTION, "Last read failed",
            f"This worker's last lookup failed {ago(st['failed_s_ago'])}: {st['failure']}."
            + (" It tries none for a moment; a request naming a user without an account gets a 503 meanwhile."
               if st["paused"] else ""),
        )
    if st["answered_s_ago"] is not None:
        return _set(row, OK, "OK", f"Keycloak answered this worker's last lookup {ago(st['answered_s_ago'])}.")
    return _set(row, IDLE, "On, not used yet",
                "On. This worker has looked nobody up yet: it does when an application names a user who has no account.")


def _kc_api_tokens(leavers: dict) -> dict[str, Any]:
    row = _row("api-tokens", "API tokens (model API)")
    s = api_token.settings()
    reason = api_token.unavailable_reason(s)
    if reason is None:
        _set(row, OK, "Accepted",
             f"The model API takes an access token of client {s['client_id']} where an API key goes, "
             "verified with the signing keys of the first row. Keycloak is not asked per request.")
    elif s["enabled"]:
        _set(row, ATTENTION, "Cannot work", f"API_KEYCLOAK_TOKEN_ENABLED is on but no token is accepted: {reason}.")
        row["problems"].append(f"API tokens are on but none is accepted: {reason}")
    else:
        row["lines"].append("API_KEYCLOAK_TOKEN_ENABLED is not on: the model API takes API keys only.")
    unread = api_token.unread_settings()
    if unread:
        if row["state"] != ATTENTION:
            row["state"], row["label"] = ATTENTION, "Unread settings"
        said = "set in .env but not read: " + ", ".join(unread) + " (the one setting is API_KEYCLOAK_TOKEN_ENABLED)"
        row["lines"].append(said[0].upper() + said[1:] + ".")
        row["problems"].append("API tokens: " + said)
    return row


def _kc_mcp(leavers: dict) -> dict[str, Any]:
    row = _row("mcp", "MCP gateway (beta): sign-in and token exchange")
    s = mcp_gateway.settings()
    reason = mcp_gateway.unavailable_reason(s)
    if reason is None:
        row["lines"].append(
            "POST /mcp is served. Programs that may sign a person in: "
            + (", ".join(s["allowed_clients"]) or f"any whose token is issued for {s['client_id']}") + "."
        )
        last = mcp_gateway.exchange_status()
        if not s["client_secret"]:
            _set(row, ATTENTION, "No client secret",
                 "KEYCLOAK_CLIENT_SECRET is not set: sign-in works, but no token can be exchanged for an application.")
        elif last["s_ago"] is None:
            _set(row, IDLE, "On, no exchange yet",
                 "The client secret is set. This worker has exchanged no token yet, so it has not been tried here.")
        elif not last["error"]:
            _set(row, OK, "OK", f"Keycloak exchanged a token for this worker {ago(last['s_ago'])}.")
        elif last["own"]:
            _set(row, ATTENTION, "Exchange failing",
                 f"This worker's last token exchange failed {ago(last['s_ago'])} ({last['error']}): "
                 + ("Keycloak was not reached." if last["error"] == mcp_gateway.UNREACHABLE
                    else "the token endpoint did not answer as Keycloak does." if last["error"].startswith("http_")
                    else "Keycloak did not accept the gateway's own client or its secret (KEYCLOAK_CLIENT_ID, KEYCLOAK_CLIENT_SECRET)."))
        else:
            _set(row, OK, "OK",
                 f"Keycloak answered this worker's last exchange {ago(last['s_ago'])} and refused what was asked for "
                 f"({last['error']}): that is about the application or the person, not the connection.")
    elif s["enabled"]:
        _set(row, ATTENTION, "Cannot work", f"MCP_GATEWAY_ENABLED is on but /mcp is not served: {reason}.")
        row["problems"].append(f"The MCP gateway is on but not served: {reason}")
    else:
        row["lines"].append("MCP_GATEWAY_ENABLED is not on: /mcp answers 404.")
    unread = mcp_gateway.unread_settings(s)
    if unread:
        if row["state"] != ATTENTION:
            row["state"], row["label"] = ATTENTION, "Unread settings"
        said = (
            "set in .env but no longer read: " + ", ".join(unread)
            + f" (the gateway has one client, {s['client_id']}, whose secret is KEYCLOAK_CLIENT_SECRET)"
        )
        row["lines"].append(said[0].upper() + said[1:] + ".")
        row["problems"].append("MCP gateway: " + said)
    return row


def keycloak_card(session: Session | None = None, known: dict | None = None) -> dict[str, Any]:
    """One row per connection the gateway has to Keycloak. ``known`` holds
    ``leavers`` (``offboarding.status`` as the page already read it: the
    leaver check's last result) and ``probes`` (the status check's)."""
    known = known or {}
    leavers = known.get("leavers") or {}
    probe = _probes(known).get(status_probe.KEYCLOAK)
    return {
        "rows": _rows((
            ("sign-in", "Sign-in (token check)", lambda: _kc_sign_in(leavers, probe)),
            ("directory", "Directory client (leaver check, on-behalf lookup)", lambda: _kc_directory(leavers)),
            ("lookup", "On-behalf lookup", lambda: _kc_lookup(leavers)),
            ("api-tokens", "API tokens (model API)", lambda: _kc_api_tokens(leavers)),
        )),
        "keycloak_sign_in": auth.sso_provider() == "keycloak",
    }


def mcp_sign_in_card(session: Session | None = None, known: dict | None = None) -> dict[str, Any]:
    """The MCP gateway's own connection to Keycloak, for the admin's MCP
    gateway panel: whether it is served, its sign-in and the token exchange
    as this worker has seen them."""
    leavers = (known or {}).get("leavers") or {}
    return {"rows": _rows((("mcp", "Sign-in and token exchange", lambda: _kc_mcp(leavers)),))}


# ---------------------------------------------------------------------------
# MCP data sources: the servers registered behind the MCP gateway
# ---------------------------------------------------------------------------

# The ones that say the server, or how it is registered, is to look at.
_MCP_FAULTS = mcp_downstream._BREAKING | {mcp_downstream.UNAUTHORIZED}


def _mcp_registry_row(served: bool) -> dict[str, Any]:
    row = _row("mcp-registry", "Registry (mcp_servers.toml)", "docs/mcp-gateway/downstream.md")
    status = mcp_servers.status()
    registered = (f"{status['servers']} server{'' if status['servers'] == 1 else 's'} registered, "
                  f"{status['enabled']} in use.")
    if status["error"]:
        _set(row, ATTENTION, "Not readable",
             f"{status['path']} is not in force: {_short(status['error'])}",
             f"The last good registry stays in use: {registered}" if status["servers"] else
             "No server is in use until it is corrected.")
        row["problems"].append(f"mcp_servers.toml cannot be read: {_short(status['error'])}")
        return row
    if not status["exists"]:
        return _set(row, OFF, "No file",
                    f"No {status['path']}: no server is registered, and the MCP gateway has its own diagnostic "
                    "tools only. mcp_servers.toml.example shows an entry.")
    if not served:
        return _set(row, OFF, "Not in use", registered,
                    "The MCP gateway is not served (Keycloak connections says why), so nothing is forwarded.")
    if not status["enabled"]:
        return _set(row, OFF, "No server in use", registered, f"Read from {status['path']}.")
    return _set(row, OK, "OK", registered, f"Read from {status['path']}; a change is taken up without a restart.")


def _mcp_server_row(server: Any, seen: dict[str, Any], probe: dict | None) -> dict[str, Any]:
    # The script that proves it is named by the template, as for Keycloak's rows.
    row = _row(f"mcp:{server.id}", server.id)
    who = f"one of the roles {', '.join(server.roles)}" if server.roles else "any role"
    row["lines"].append(f"{server.url} · for people with {who} of the Keycloak client {server.audience}.")
    if not server.enabled:
        return _set(row, OFF, "Switched off", "enabled = false in the registry: nobody is offered its tools.")
    # What this worker fetched belongs to the server as it is registered now.
    current = seen if seen.get("key") in (None, (server.url, server.audience)) else {}
    lines: list[str] = []
    if current.get("tools") is not None:
        title = server.title or current.get("title") or ""
        description = server.description or current.get("description") or ""
        said = ". ".join(part for part in (title if title != server.id else "", description) if part)
        lines.append(f"This worker knows {current['tools']} of its tools (read {ago(current['catalog_s_ago'])})"
                     + (f"; {current['dropped']} it lists were left out (a name or schema the gateway does not take)."
                        if current.get("dropped") else "."))
        lines.append(f"What a model is told of it: “{server.id}: {said}”" if said else
                     "It says nothing of itself and the registry gives no description: a model has only its id "
                     "to go by. Add title / description to its entry.")
    call, fetch = current.get("call"), current.get("fetch")
    last = call if call is not None else fetch
    what = "call" if call is not None else "read of its tools"
    if probe and not probe["ok"]:
        return _not_answering(row, f"The MCP server {server.id}", probe, *lines,
                              "Calls to its tools are answered with an error meanwhile; the other sources are not affected.")
    if current.get("paused_s"):
        return _set(row, ATTENTION, "Paused", *lines,
                    f"This worker is leaving it alone for another {int(current['paused_s']) + 1} s after "
                    f"{current.get('failures', 0)} failures in a row"
                    + (f" (the last: {mcp_downstream.KIND_WORDS.get(last['kind'], last['kind'])})." if last and last["kind"] else "."))
    if last and last["kind"] in _MCP_FAULTS:
        return _set(row, ATTENTION, "Failing", *lines,
                    f"This worker's last {what} failed {ago(last['s_ago'])}: {mcp_downstream.KIND_WORDS.get(last['kind'], last['kind'])}.")
    if last and not last["kind"]:
        return _set(row, OK, "Working", *lines,
                    f"This worker's last {what} went through {ago(last['s_ago'])}.",
                    _answering(probe) if probe else "")
    if last:   # an answer that was a refusal of that one request
        return _set(row, OK, "Answering", *lines,
                    f"This worker's last {what} was answered {ago(last['s_ago'])}: {mcp_downstream.KIND_WORDS.get(last['kind'], last['kind'])}.",
                    _answering(probe) if probe else "")
    if probe:
        return _set(row, OK, "Answering", *lines, _answering(probe),
                    "That is the server answering a request without a token. Nobody has searched or called it "
                    "through this worker yet: the script proves the whole path.")
    return _set(row, IDLE, "On, not used yet", *lines,
                "Nobody has searched or called it through this worker yet.")


def mcp_card(session: Session | None = None, known: dict | None = None) -> dict[str, Any]:
    """The servers registered behind the MCP gateway: the registry file,
    then a row per server. A server's row is the status check's answer (the
    same on every worker) and what this worker has seen of it."""
    probes = _probes(known or {})
    served = mcp_gateway.unavailable_reason() is None
    builders: list[tuple[str, str, Callable[..., dict[str, Any]]]] = [
        ("mcp-registry", "Registry (mcp_servers.toml)", lambda: _mcp_registry_row(served)),
    ]
    if served:
        seen = mcp_downstream.status()
        for server in mcp_servers.load():
            builders.append((
                f"mcp:{server.id}", server.id,
                lambda server=server: _mcp_server_row(
                    server, seen.get(server.id) or {}, probes.get(f"{status_probe.MCP_PREFIX}{server.id}"),
                ),
            ))
    return {
        "rows": _rows(tuple(builders)),
        "note": "A server is asked for its tools with the token of whoever searches, about every ten minutes a "
                "worker, and what a worker has seen is its own. The status check asks each one without a token.",
    }


# ---------------------------------------------------------------------------
# The tab
# ---------------------------------------------------------------------------

# (element id on the page, title, builder). The ids are the page's sections
# (``admin_nav.SECTIONS``).
CARDS: tuple[tuple[str, str, Callable[[Session, dict], dict[str, Any]]], ...] = (  # (session, known)
    ("status-servers", "On-prem servers", servers_card),
    ("status-cloud", "Cloud backends", cloud_card),
    ("status-database", "Database", database_card),
    ("status-jobs", "Background jobs", jobs_card),
    ("status-services", "Outside services and files", services_card),
    ("keycloak-status", "Keycloak connections", keycloak_card),
)

# The admin's MCP gateway panel (/admin/mcp) has its own: what the MCP
# gateway depends on is looked at there, not on the Status tab.
MCP_CARDS: tuple[tuple[str, str, Callable[[Session, dict], dict[str, Any]]], ...] = (
    ("mcp-sign-in", "MCP gateway", mcp_sign_in_card),
    ("status-mcp", "MCP data sources", mcp_card),
)


def _summary(card: dict[str, Any]) -> dict[str, Any]:
    """A card in a line, for the tab's first row of tiles."""
    states = [row["state"] for row in card["rows"]]
    counts = {state: states.count(state) for state in (ATTENTION, OK, IDLE, OFF)}
    if card.get("error") or counts[ATTENTION]:
        n = counts[ATTENTION] or 1
        state, label = ATTENTION, f"{n} to look at"
    elif counts[OK]:
        state, label = OK, "OK"
    elif counts[IDLE]:
        state, label = IDLE, "Not seen yet"
    else:
        state, label = OFF, "Nothing on" if states else "Nothing configured"
    parts = [f"{counts[OK]} ok"] if counts[OK] else []
    parts += [f"{counts[IDLE]} not seen yet"] if counts[IDLE] else []
    parts += [f"{counts[OFF]} off"] if counts[OFF] else []
    return {"id": card["id"], "title": card["title"], "state": state, "label": label, "note": " · ".join(parts)}


def _tip(row: dict[str, Any]) -> str:
    """A row as its light's tooltip: what it is, its state, what is known."""
    return "\n".join([f"{row['name']}: {row['label']}", *row["lines"]])


def _check_line(session: Session) -> dict[str, Any]:
    """The background status check in a line, for the tab's head."""
    interval = status_probe.interval_seconds()
    if interval <= 0:
        return {"on": False, "every": "", "last": ""}
    record = session.get(ScheduledJob, status_probe.JOB_NAME)
    return {"on": True, "every": _every(interval),
            "last": _local(record.last_finished_at or record.last_started_at) if record else ""}


def build(session: Session, leavers: dict | None = None, cards_of: tuple = ()) -> dict[str, Any]:
    """Everything the *Status* tab shows, or, with ``cards_of=MCP_CARDS``,
    the status of the admin's MCP gateway panel.

    ``cards``: each ``{id, title, rows, note, empty, error, state, label}``,
    a row also carrying ``tip`` (its light's tooltip). ``summary``: a line
    per card. ``problems``: ``{card, text}`` for what is the same on every
    worker, for *Needs attention*. ``attention``: how many rows on the tab
    are to look at, this worker's own included. ``check``: the background
    status check in a line. Never raises.
    """
    known: dict[str, Any] = {"leavers": leavers or {}, "probes": {}}
    try:
        known["probes"] = status_probe.fresh_results(session)
        check = _check_line(session)
    except Exception as exc:   # e.g. before `alembic upgrade`
        logger.warning("Status check results not read | error={}", type(exc).__name__)
        try:
            session.rollback()
        except Exception:
            pass
        check = {"on": False, "every": "", "last": ""}
    cards: list[dict[str, Any]] = []
    for card_id, title, build_card in cards_of or CARDS:
        try:
            card = build_card(session, known)
        except Exception as exc:
            logger.warning("Status card failed | card={} error={}", card_id, type(exc).__name__)
            try:
                session.rollback()
            except Exception:
                pass
            card = {"rows": [], "error": f"This card could not be read ({type(exc).__name__}). The gateway's log says why."}
        card = {"note": "", "empty": "", "error": "", **card, "id": card_id, "title": title}
        for row in card["rows"]:
            row["tip"] = _tip(row)
        summary = _summary(card)
        card["state"], card["label"] = summary["state"], summary["label"]
        cards.append(card)
    return {
        "cards": cards,
        "summary": [_summary(card) for card in cards],
        "problems": [
            {"card": card["id"], "text": problem}
            for card in cards for row in card["rows"] for problem in row["problems"]
        ],
        "attention": sum(1 for card in cards for row in card["rows"] if row["state"] == ATTENTION)
        + sum(1 for card in cards if card["error"]),
        "check": check,
    }


def empty() -> dict[str, Any]:
    """What the page gets when ``build`` itself could not run."""
    return {"cards": [], "summary": [], "problems": [], "attention": 0, "check": {"on": False, "every": "", "last": ""}}
