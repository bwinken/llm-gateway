"""What the two weekly report mails say: their figures and their HTML.

``usage_report`` and ``guardrails_report`` each take a session and a
``Period`` (one Asia/Taipei calendar week, Monday to Sunday) and return a
``Rendered`` mail: subject, HTML body and the PNG charts the body shows as
``cid:`` images. ``weekly_reports`` schedules and sends them; the admin's
preview renders the same thing in a browser.

Where each figure comes from:

* Tokens, requests, cost, active accounts: the gateway's own usage record,
  through ``usage_rollup.aggregate``. These are complete and match the
  admin page. Cost is an estimate: tokens at the prices in the model
  configuration (what budgets are charged with), not a cloud invoice, and
  for local models a notional price.
* Latency (p50 / p95), time to first token and error rate: Langfuse
  (``langfuse_reader``). ``usage_logs`` holds neither a duration nor a
  failed request.
* Guardrails verdicts (what the judge found in what was sent and in the answers,
  for cloud and on-prem models), categories and the accounts behind them:
  Langfuse too (the ``guardrails_*`` scores and tags ``observability`` writes).

So a report needs Langfuse for everything but its token section. When a
read fails the section says so, with the reader's error summary, and the
rest of the mail still goes out; ``Rendered.problems`` carries the same
lines to the job's status.

What counts as worth pointing out (an error rate, a slower p95, an account
with repeated violations) is the constants below: code, like the client
checks' thresholds, not an admin setting. The Guardrails mail carries counts per
account and never the judged content. Everything that comes from outside
(model names, account names, categories, error text) is escaped.
"""

from __future__ import annotations

import html
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from sqlmodel import Session, select

from app.core import config
from app.core.config import APP_TITLE
from app.core.logger import logger
from app.core.timeutil import LOCAL_TZ, local_day_start_utc_of, local_today
from app.models.schema import User
from app.services import langfuse_reader, model_catalog, report_charts
from app.services.langfuse_reader import LangfuseError
from app.services.usage_rollup import aggregate

BACKEND_LABELS = {"vllm": "Local (vLLM)", "azure": "Azure", "bedrock": "AWS (Bedrock)"}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# ── Usage report: what gets a line under "Worth a look" ──
ERROR_RATE_ALERT = 0.05      # a model failing this share of its requests ...
ALERT_MIN_REQUESTS = 50      # ... or slowing down, with at least this many requests
P95_WORSE_RATIO = 1.5        # p95 at least this many times last week's
PANEL_MODELS = 9             # latency panels per backend (the busiest models)
COST_WEEKS = 8               # weeks on the cost trend, this one last
TABLE_MODELS = 40            # table rows per backend

# ── Guardrails report ──
JUDGED = ("clean", "violation")
NOT_JUDGED = ("timeout", "error", "parse_error", "pending")
NOT_JUDGED_ALERT = 0.05      # share of the checks the judge gave no verdict for
VIOLATION_RISE_RATIO = 1.5   # violations against last week's ...
VIOLATION_RISE_MIN = 10      # ... and at least this many more
NEW_CATEGORY_MIN = 5         # a category absent last week, seen this often
# An account is pointed out when any of these holds for the week:
USER_VIOLATION_MIN = 5       # requests in which the judge found a violation
USER_BLOCKED_MIN = 3         # requests refused, or their stream cut
USER_CLOUD_MIN = 3           # violations on the way to or from a cloud model
USER_SHARE_MIN = 0.2         # share of its requests with a violation ...
USER_SHARE_VIOLATION_MIN = 3 # ... with at least this many of them
OTHER_ACCOUNTS = 10          # further accounts listed below the pointed-out ones
FLAGGED_MAX_PAGES = 50       # pages of 100 requests with a violation read per direction
SCOPE_LABELS = {
    "input_cloud": "Sent to a cloud model", "input_local": "Sent to an on-prem model",
    "output_cloud": "Answer of a cloud model", "output_local": "Answer of an on-prem model",
}

_INK, _INK2, _MUTED = "#0b0b0b", "#52514e", "#898781"
_GOOD, _BAD = "#006300", "#d03b3b"
_RULE, _RULE_STRONG, _TILE = "#e1e0d9", "#c3c2b7", "#f4f3ef"


@dataclass(frozen=True)
class Period:
    """One Asia/Taipei calendar week, named by its Monday."""
    start: date

    @property
    def end(self) -> date:
        return self.start + timedelta(days=7)

    @property
    def days(self) -> list[date]:
        return [self.start + timedelta(days=i) for i in range(7)]

    @property
    def previous(self) -> Period:
        return Period(self.start - timedelta(days=7))

    @property
    def label(self) -> str:
        return f"{self.start.isoformat()} to {(self.end - timedelta(days=1)).isoformat()}"


def week_of(day: date) -> Period:
    """The week ``day`` is in."""
    return Period(day - timedelta(days=day.weekday()))


def last_week(today: date | None = None) -> Period:
    """The last full week before the one ``today`` is in."""
    return week_of(today or local_today()).previous


@dataclass
class Rendered:
    subject: str
    html: str
    images: dict[str, bytes] = field(default_factory=dict)
    # Sections that could not be read, one line each (the job's status line).
    problems: list[str] = field(default_factory=list)


# ── Formatting ──

def _esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _int(number: Any) -> str:
    return f"{int(number or 0):,}"


def _usd(amount: Any) -> str:
    return f"${float(amount or 0):,.2f}"


def _pct(share: float | None, digits: int = 1) -> str:
    return "–" if share is None else f"{share * 100:.{digits}f}%"


def _cache_hit(row: dict) -> float | None:
    """The share of a row's input the prompt cache served; None (shown as
    –) when the backend reported no cache reads, which is not a 0 % hit."""
    cached = int(row.get("cached_tokens", 0) or 0)
    if cached <= 0 or not row.get("input_tokens"):
        return None
    return min(1.0, cached / int(row["input_tokens"]))


def _ms(value: float | None) -> str:
    if value is None:
        return "–"
    if value < 1000:
        return f"{value:.0f} ms"
    return f"{value / 1000:.1f} s" if value < 10_000 else f"{value / 1000:.0f} s"


def _ms_tick(value: float) -> str:
    if value <= 0:
        return "0"
    if value < 1000:
        return f"{value:.0f}ms"
    return f"{value / 1000:.1f}".rstrip("0").rstrip(".") + "s"


def _usd_tick(value: float) -> str:
    return "$" + (report_charts.compact(value) if value >= 1000 else f"{value:.0f}" if value >= 10 else f"{value:.2f}".rstrip("0").rstrip("."))


def _pct_tick(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".") + "%"


def _share(part: float, whole: float) -> float | None:
    return part / whole if whole else None


def _delta(current: float | None, before: float | None, worse: str | None = None) -> str:
    """Change against last week as ``▲ 12%`` / ``▼ 3%``. ``worse`` says which
    direction is bad (``"up"`` for errors and latency); without it the change
    is printed in plain ink (more tokens is neither good nor bad)."""
    if current is None or before is None:
        return f'<span style="color:{_MUTED}">–</span>'
    if not before:
        return f'<span style="color:{_MUTED}">{"new" if current else "–"}</span>'
    change = (current - before) / before
    if abs(change) < 0.005:
        return f'<span style="color:{_MUTED}">no change</span>'
    up = change > 0
    color = _INK2 if worse is None else (_BAD if up == (worse == "up") else _GOOD)
    return f'<span style="color:{color}">{"▲" if up else "▼"} {abs(change) * 100:.0f}%</span>'


def _heading(text: str) -> str:
    return (
        f'<p style="font-size:16px;font-weight:600;color:{_INK};margin:26px 0 6px;'
        f'border-bottom:1px solid {_RULE_STRONG};padding-bottom:5px">{_esc(text)}</p>'
    )


def _note(text_html: str) -> str:
    return f'<p style="font-size:12px;color:{_MUTED};margin:6px 0">{text_html}</p>'


def _table(columns: list[tuple[str, str]], rows: list[list[str]], details: list[str] | None = None) -> str:
    """``columns`` are ``(label, align)``; cells are HTML already.
    ``details``: per row, a line of HTML printed under it across the whole
    table (empty: none). What is said about a row in words goes there: a
    column of text makes a table wider than a mail window."""
    head = "".join(
        f'<th style="text-align:{align};padding:6px 8px;border-bottom:1px solid {_RULE_STRONG};'
        f'color:{_INK2};font-size:12px;font-weight:600;white-space:nowrap">{_esc(label)}</th>'
        for label, align in columns
    )
    body = ""
    for n, row in enumerate(rows):
        detail = details[n] if details and n < len(details) else ""
        rule = "" if detail else f"border-bottom:1px solid {_RULE};"
        body += "<tr>" + "".join(
            f'<td style="text-align:{columns[i][1]};padding:6px 8px;{rule}'
            f'font-size:13px;color:{_INK};vertical-align:top{";white-space:nowrap" if i == 0 else ""}">{cell}</td>'
            for i, cell in enumerate(row)
        ) + "</tr>"
        if detail:
            body += (
                f'<tr><td colspan="{len(columns)}" style="padding:0 8px 7px;border-bottom:1px solid {_RULE};'
                f'font-size:12px;color:{_INK2};line-height:1.45">{detail}</td></tr>'
            )
    return (
        '<table cellpadding="0" cellspacing="0" border="0" width="100%" style="border-collapse:collapse;margin:4px 0 10px">'
        f"<tr>{head}</tr>{body}</table>"
    )


def _tiles(tiles: list[tuple[str, str, str]]) -> str:
    """A row of headline numbers: ``(label, value, line below as HTML)``."""
    width = 100 // max(len(tiles), 1)
    cells = "".join(
        f'<td width="{width}%" style="background:{_TILE};padding:10px 12px;border-right:6px solid #ffffff;vertical-align:top">'
        f'<div style="font-size:12px;color:{_INK2}">{_esc(label)}</div>'
        f'<div style="font-size:21px;font-weight:600;color:{_INK};line-height:1.3">{_esc(value)}</div>'
        f'<div style="font-size:12px;color:{_INK2}">{below or "&nbsp;"}</div></td>'
        for label, value, below in tiles
    )
    return f'<table cellpadding="0" cellspacing="0" border="0" width="100%" style="margin:10px 0 4px"><tr>{cells}</tr></table>'


def _bar(share: float | None, color: str) -> str:
    """A share as a thin bar a mail client can draw: two table cells."""
    filled = max(0, min(100, round((share or 0) * 100)))
    if filled <= 0:
        return ""
    rest = f'<td width="{100 - filled}%" style="font-size:0;line-height:0">&nbsp;</td>' if filled < 100 else ""
    return (
        '<table cellpadding="0" cellspacing="0" border="0" width="120" style="display:inline-table"><tr>'
        f'<td width="{filled}%" height="8" bgcolor="{color}" style="font-size:0;line-height:0">&nbsp;</td>{rest}'
        "</tr></table>"
    )


def _swatch(color: str) -> str:
    return f'<span style="color:{color}">&#9632;</span>&nbsp;'


def _img(name: str, alt: str) -> str:
    return (
        f'<img src="cid:{name}" width="{report_charts.WIDTH_PX}" alt="{_esc(alt)}" '
        'style="display:block;width:100%;max-width:680px;height:auto;border:0;margin:6px 0">'
    )


def _callout(lines: list[str], title: str, tone: str) -> str:
    """``lines`` are HTML. ``tone`` is ``warn`` or ``ok``."""
    edge, back = (("#fab219", "#fff8e6") if tone == "warn" else ("#0ca30c", "#eef8ee"))
    items = "".join(f'<li style="margin:3px 0">{line}</li>' for line in lines)
    return (
        f'<table cellpadding="0" cellspacing="0" border="0" width="100%" style="margin:12px 0"><tr>'
        f'<td width="4" bgcolor="{edge}" style="font-size:0">&nbsp;</td>'
        f'<td style="background:{back};padding:10px 14px;font-size:13px;color:{_INK}">'
        f'<div style="font-weight:600;margin-bottom:2px">{_esc(title)}</div>'
        + (f'<ul style="margin:4px 0 0 18px;padding:0">{items}</ul>' if lines else "")
        + "</td></tr></table>"
    )


def _unavailable(what: str, error: str) -> str:
    return (
        f'<p style="font-size:13px;color:{_INK2};background:{_TILE};padding:10px 12px;margin:8px 0">'
        f"{_esc(what)} could not be read from Langfuse: {_esc(error)}</p>"
    )


def _page(title: str, period: Period, parts: list[str], notes: list[str]) -> str:
    made = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M")
    footer = "".join(f"<div>{note}</div>" for note in notes)
    return (
        f'<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:{_INK};line-height:1.5;max-width:700px">'
        f'<p style="font-size:20px;font-weight:600;margin:0">{_esc(title)}</p>'
        f'<p style="font-size:13px;color:{_INK2};margin:2px 0 0">{_esc(APP_TITLE)} &middot; week of {_esc(period.label)} '
        "(Monday to Sunday, Asia/Taipei)</p>"
        + "".join(parts)
        + f'<div style="color:{_MUTED};font-size:12px;border-top:1px solid {_RULE};padding-top:10px;margin-top:24px">'
        f"{footer}<div>Generated {made} (Asia/Taipei) by {_esc(APP_TITLE)}. This is an automated message: "
        "replies are not read. Schedule and recipients: Admin &rarr; Settings &rarr; Weekly reports.</div></div></div>"
    )


def _chart(images: dict[str, bytes], problems: list[str], name: str, alt: str, draw) -> str:
    """Draw one chart into ``images`` and return its ``<img>``; a chart that
    fails costs the picture, not the mail (the table beside it stays)."""
    try:
        images[name] = draw()
    except Exception as exc:
        logger.warning("Report chart failed | chart={} error={}: {}", name, type(exc).__name__, exc)
        problems.append(f"chart {name}: {type(exc).__name__}")
        return ""
    return _img(name, alt)


def _sampling_note() -> str | None:
    rate = langfuse_reader.sample_rate()
    if rate >= 1.0:
        return None
    return (
        f"Langfuse records {rate:.0%} of requests (LANGFUSE_SAMPLE_RATE): every count read from it is a sample "
        "of that size. Percentiles and rates are unaffected; token figures are complete."
    )


# ── Usage report: figures ──

def _backend_order(names) -> list[str]:
    extra = sorted(set(names) - set(model_catalog.BACKEND_ORDER))
    return [b for b in model_catalog.BACKEND_ORDER if b in names] + extra


def usage_figures(session: Session, period: Period) -> dict[str, Any]:
    """The week's usage from the gateway's own record, and the cost of the
    ``COST_WEEKS`` weeks ending with it."""
    first = period.start - timedelta(days=7 * (COST_WEEKS - 1))
    span = aggregate(session, first, period.end, ("day", "backend"))
    by_day = {key: row for key, row in span.items() if key[0] >= period.start}
    by_model = aggregate(session, period.start, period.end, ("backend", "model", "model_type"))
    before = aggregate(session, period.previous.start, period.previous.end, ("backend",))
    accounts = len(aggregate(session, period.start, period.end, ("user_id",)))

    def tokens(row: dict) -> int:
        return int(row["input_tokens"]) + int(row["output_tokens"])

    totals: dict[str, dict[str, Any]] = {}
    daily: dict[str, list[float]] = {}
    cost_daily: dict[str, list[float]] = {}
    cost_weeks: dict[str, list[float]] = {}
    for (day, backend), row in span.items():
        cost_weeks.setdefault(backend, [0.0] * COST_WEEKS)[(day - first).days // 7] += float(row["cost_usd"])
    for (day, backend), row in by_day.items():
        cost_daily.setdefault(backend, [0.0] * 7)[(day - period.start).days] += float(row["cost_usd"])
        total = totals.setdefault(backend, {"requests": 0, "input_tokens": 0, "output_tokens": 0, "tokens": 0, "cost": 0.0})
        total["requests"] += int(row["requests"])
        total["input_tokens"] += int(row["input_tokens"])
        total["output_tokens"] += int(row["output_tokens"])
        total["tokens"] += tokens(row)
        total["cost"] += float(row["cost_usd"])
        daily.setdefault(backend, [0.0] * 7)[(day - period.start).days] += tokens(row)
    models = [
        {
            "backend": backend, "model": model, "type": model_type, "requests": int(row["requests"]),
            "input_tokens": int(row["input_tokens"]), "output_tokens": int(row["output_tokens"]),
            "tokens": tokens(row), "cost": float(row["cost_usd"]),
            "cached_tokens": int(row.get("cached_tokens", 0)),
        }
        for (backend, model, model_type), row in by_model.items()
    ]
    previous = {
        backend: {"tokens": tokens(row), "requests": int(row["requests"])} for (backend,), row in before.items()
    }
    return {
        "backends": _backend_order(set(totals) | set(previous)), "totals": totals, "daily": daily,
        "models": models, "previous": previous, "accounts": accounts,
        "cost_daily": cost_daily, "cost_weeks": cost_weeks,
        "cost_week_starts": [first + timedelta(days=7 * i) for i in range(COST_WEEKS)],
    }


_COUNT = {"measure": "count", "aggregation": "count"}
_LATENCY = [{"measure": "latency", "aggregation": "p50"}, {"measure": "latency", "aggregation": "p95"}]
_TTFT = [{"measure": "timeToFirstToken", "aggregation": "p50"}, {"measure": "timeToFirstToken", "aggregation": "p95"}]


def _observations(client, start: date, end: date, measures: list[dict]) -> dict[str, dict[str, Any]]:
    """Per model over local days ``[start, end)``: requests that succeeded,
    failed (level ERROR) or were refused or cut by Guardrails (WARNING), and the
    percentiles of the ones that succeeded. An observation without a model is
    no request (the auto mode review's verdicts) and is left out here: the
    queries carry no filters."""
    rows = langfuse_reader.metrics(client, {
        "view": "observations",
        "dimensions": [{"field": "providedModelName"}, {"field": "level"}],
        "metrics": [_COUNT, *measures],
        "filters": [],
        "fromTimestamp": langfuse_reader.iso(local_day_start_utc_of(start)),
        "toTimestamp": langfuse_reader.iso(local_day_start_utc_of(end)),
    })
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        model = str(row.get("providedModelName") or "")
        if not model:
            continue
        level = str(row.get("level") or "DEFAULT").upper()
        entry = out.setdefault(model, {"ok": 0, "errors": 0, "blocked": 0})
        number = langfuse_reader.count(row)
        if level == "ERROR":
            entry["errors"] += number
        elif level == "WARNING":
            entry["blocked"] += number
        else:
            entry["ok"] += number
            if level == "DEFAULT":
                for measure in measures:
                    key = f"{measure['measure']}_{measure['aggregation']}"
                    entry[key] = langfuse_reader.value(row, measure["measure"], measure["aggregation"])
    return out


def observed_figures(period: Period) -> dict[str, Any]:
    """Latency and failures per model from Langfuse: the week, the week
    before, and each local day (a percentile cannot be re-bucketed, and the
    API's own day buckets are UTC days, so each day is its own query)."""
    with langfuse_reader.new_client() as client:
        week = _observations(client, period.start, period.end, _LATENCY)
        previous = _observations(client, period.previous.start, period.previous.end, _LATENCY)
        days = [_observations(client, day, day + timedelta(days=1), _LATENCY) for day in period.days]
        try:
            ttft: dict[str, dict[str, Any]] | None = _observations(client, period.start, period.end, _TTFT)
        except LangfuseError as exc:
            logger.warning("Report: time to first token not read | error={}", exc)
            ttft = None
    return {"week": week, "previous": previous, "days": days, "ttft": ttft}


def _model_backends(models: list[dict]) -> tuple[dict[str, str], dict[str, str]]:
    """``model -> backend`` and ``model -> type``: where the week's usage
    says the model was served (the backend with most of its requests), else
    where the configuration has it, else on-prem (an unknown alias falls
    back to vLLM)."""
    backend_of: dict[str, str] = {}
    type_of: dict[str, str] = {}
    busiest: dict[str, int] = {}
    for row in models:
        if row["requests"] > busiest.get(row["model"], -1):
            busiest[row["model"]] = row["requests"]
            backend_of[row["model"]] = row["backend"]
            type_of[row["model"]] = row["type"]
    snapshots = {
        "vllm": config.get_model_routing_snapshot(),
        "azure": config.get_azure_models_snapshot(),
        "bedrock": config.get_bedrock_models_snapshot(),
    }
    for backend, snapshot in snapshots.items():
        for alias, entry in snapshot.items():
            backend_of.setdefault(alias, backend)
            type_of.setdefault(alias, str((entry or {}).get("type") or "llm"))
    return backend_of, type_of


def _error_rate(entry: dict | None) -> float | None:
    if not entry:
        return None
    return _share(entry["errors"], entry["ok"] + entry["errors"])


def _sum(entries, key: str) -> int:
    return sum(int(entry.get(key) or 0) for entry in entries)


# ── Usage report: the mail ──

def usage_report(session: Session, period: Period) -> Rendered:
    usage = usage_figures(session, period)
    session.commit()  # nothing to write: hand the connection back before the Langfuse calls
    observed: dict[str, Any] | None = None
    error = ""
    if not langfuse_reader.is_configured():
        error = "Langfuse is not configured."
    else:
        try:
            observed = observed_figures(period)
        except LangfuseError as exc:
            error = str(exc)
            logger.warning("Usage report: Langfuse read failed | error={}", error)
    return render_usage(period, usage, observed, error)


def render_usage(period: Period, usage: dict[str, Any], observed: dict[str, Any] | None, error: str = "") -> Rendered:
    images: dict[str, bytes] = {}
    problems: list[str] = [f"langfuse: {error}"] if error else []
    parts: list[str] = []
    labels = list(WEEKDAYS)
    backends = usage["backends"]
    totals, previous = usage["totals"], usage["previous"]
    backend_of, type_of = _model_backends(usage["models"])

    all_tokens = sum(t["tokens"] for t in totals.values())
    all_requests = sum(t["requests"] for t in totals.values())
    all_cost = sum(t["cost"] for t in totals.values())
    before_tokens = sum(p["tokens"] for p in previous.values())
    before_requests = sum(p["requests"] for p in previous.values())
    cost_weeks: dict[str, list[float]] = usage.get("cost_weeks") or {}
    before_cost = sum(weeks[-2] for weeks in cost_weeks.values() if len(weeks) > 1)

    week = (observed or {}).get("week") or {}
    last = (observed or {}).get("previous") or {}
    days = (observed or {}).get("days") or []
    ttft = (observed or {}).get("ttft")
    overall = _share(_sum(week.values(), "errors"), _sum(week.values(), "ok") + _sum(week.values(), "errors"))
    overall_before = _share(_sum(last.values(), "errors"), _sum(last.values(), "ok") + _sum(last.values(), "errors"))

    parts.append(_tiles([
        ("Tokens", report_charts.compact(all_tokens), _delta(all_tokens, before_tokens) + " vs last week"),
        ("Requests", report_charts.compact(all_requests), _delta(all_requests, before_requests) + " vs last week"),
        ("Est. cost", _usd(all_cost), _delta(all_cost, before_cost) + " vs last week"),
        ("Error rate", _pct(overall) if observed is not None else "–",
         (_delta(overall, overall_before, worse="up") + " vs last week") if observed is not None else "no Langfuse data"),
        ("Active accounts", _int(usage["accounts"]), ""),
    ]))

    # Worth a look: failing or slowing models.
    notable: list[str] = []
    for model in sorted(week, key=lambda m: -(week[m]["ok"] + week[m]["errors"])):
        entry = week[model]
        served = entry["ok"] + entry["errors"]
        rate = _error_rate(entry)
        where = BACKEND_LABELS.get(backend_of.get(model, "vllm"), backend_of.get(model, "vllm"))
        if served >= ALERT_MIN_REQUESTS and rate is not None and rate >= ERROR_RATE_ALERT:
            notable.append(
                f"<b>{_esc(model)}</b> ({_esc(where)}) failed {_pct(rate)} of its requests "
                f"({_int(entry['errors'])} of {_int(served)})."
            )
        now95, then = entry.get("latency_p95"), last.get(model) or {}
        then95 = then.get("latency_p95")
        if (
            now95 and then95 and entry["ok"] >= ALERT_MIN_REQUESTS and then.get("ok", 0) >= ALERT_MIN_REQUESTS
            and now95 >= then95 * P95_WORSE_RATIO
        ):
            notable.append(
                f"<b>{_esc(model)}</b> ({_esc(where)}) got slower: p95 {_ms(now95)}, from {_ms(then95)} last week."
            )
    if notable:
        parts.append(_callout(notable, "⚠ Worth a look", "warn"))

    # 1. Tokens by backend.
    parts.append(_heading("Token usage by backend"))
    if not all_tokens:
        parts.append(f'<p style="font-size:13px;color:{_INK2}">No usage was recorded this week.</p>')
    else:
        rows = []
        for backend in backends:
            total = totals.get(backend) or {"requests": 0, "input_tokens": 0, "output_tokens": 0, "tokens": 0, "cost": 0.0}
            color = report_charts.BACKEND_COLORS.get(backend, _MUTED)
            share = _share(total["tokens"], all_tokens)
            rows.append([
                _swatch(color) + _esc(BACKEND_LABELS.get(backend, backend)),
                _int(total["requests"]), _int(total["input_tokens"]), _int(total["output_tokens"]),
                f"<b>{_int(total['tokens'])}</b>", f"{_bar(share, color)}&nbsp;{_pct(share)}",
                _delta(total["tokens"], (previous.get(backend) or {}).get("tokens", 0)),
            ])
        rows.append([
            "<b>Total</b>", _int(all_requests), _int(sum(t["input_tokens"] for t in totals.values())),
            _int(sum(t["output_tokens"] for t in totals.values())), f"<b>{_int(all_tokens)}</b>", "",
            _delta(all_tokens, before_tokens),
        ])
        parts.append(_table(
            [("Backend", "left"), ("Requests", "right"), ("Input tokens", "right"), ("Output tokens", "right"),
             ("Total tokens", "right"), ("Share", "left"), ("vs last week", "right")],
            rows,
        ))
        series = [
            (BACKEND_LABELS.get(b, b), report_charts.BACKEND_COLORS.get(b, _MUTED), usage["daily"].get(b, [0.0] * 7))
            for b in backends
        ]
        parts.append(_chart(
            images, problems, "tokens_by_day", "Tokens per day, stacked by backend",
            lambda: report_charts.stacked_columns(labels, series),
        ))
        ordered = model_catalog.sort_usage_rows(usage["models"])
        parts.append(_note(
            "Tokens per model (input + output), in the order the model lists use. Cache hit: the part of the "
            "input the backend's prompt cache served (– where the backend reported none)."
        ))
        parts.append(_table(
            [("Model", "left"), ("Backend", "left"), ("Requests", "right"), ("Input", "right"),
             ("Cache hit", "right"), ("Output", "right"), ("Total", "right"), ("Share", "right"),
             ("Est. cost", "right")],
            [
                [_esc(m["model"]), _esc(BACKEND_LABELS.get(m["backend"], m["backend"])), _int(m["requests"]),
                 _int(m["input_tokens"]), _pct(_cache_hit(m)), _int(m["output_tokens"]), _int(m["tokens"]),
                 _pct(_share(m["tokens"], all_tokens)), _usd(m["cost"])]
                for m in ordered[: TABLE_MODELS * 2]
            ],
        ))

    # 2. Estimated cost: this week per day, and the trend over the last weeks.
    parts.append(_heading("Estimated cost"))
    cost_backends = _backend_order({b for b, weeks in cost_weeks.items() if any(weeks)})
    if not cost_backends:
        parts.append(f'<p style="font-size:13px;color:{_INK2}">No cost was recorded in the last {COST_WEEKS} weeks.</p>')
    else:
        parts.append(_note(
            "Tokens at the prices set in the model configuration, the figure budgets are charged with: an estimate, "
            "not a cloud invoice, and for local models a notional price."
        ))
        rows = []
        for backend in cost_backends:
            weeks = cost_weeks[backend]
            color = report_charts.BACKEND_COLORS.get(backend, _MUTED)
            share = _share(weeks[-1], all_cost)
            rows.append([
                _swatch(color) + _esc(BACKEND_LABELS.get(backend, backend)), f"<b>{_usd(weeks[-1])}</b>",
                f"{_bar(share, color)}&nbsp;{_pct(share)}", _usd(weeks[-2]), _delta(weeks[-1], weeks[-2]),
                _usd(sum(weeks) / len(weeks)),
            ])
        total_weeks = [sum(cost_weeks[b][i] for b in cost_backends) for i in range(COST_WEEKS)]
        rows.append([
            "<b>Total</b>", f"<b>{_usd(total_weeks[-1])}</b>", "", _usd(total_weeks[-2]),
            _delta(total_weeks[-1], total_weeks[-2]), _usd(sum(total_weeks) / len(total_weeks)),
        ])
        parts.append(_table(
            [("Backend", "left"), ("This week", "right"), ("Share", "left"), ("Last week", "right"),
             ("Change", "right"), (f"{COST_WEEKS}-week average", "right")],
            rows,
        ))
        if all_cost:
            daily_series = [
                (BACKEND_LABELS.get(b, b), report_charts.BACKEND_COLORS.get(b, _MUTED), usage["cost_daily"].get(b, [0.0] * 7))
                for b in cost_backends
            ]
            parts.append(_note("This week, per day (the figure on each column is the day's total)."))
            parts.append(_chart(
                images, problems, "cost_by_day", "Estimated cost per day, stacked by backend",
                lambda: report_charts.stacked_columns(labels, daily_series, _usd_tick),
            ))
        week_labels = [f"{start.month}/{start.day}" for start in usage["cost_week_starts"]]
        trend = [
            (BACKEND_LABELS.get(b, b), report_charts.BACKEND_COLORS.get(b, _MUTED), cost_weeks[b]) for b in cost_backends
        ]
        # The total is the sum of the others, not one more backend: neutral ink.
        trend.append(("Total", report_charts.INK_SECONDARY, total_weeks))
        parts.append(_note(f"Per week over the last {COST_WEEKS} weeks (each point is a Monday-to-Sunday week, named by its Monday)."))
        parts.append(_chart(
            images, problems, "cost_trend", f"Estimated cost per week over the last {COST_WEEKS} weeks, by backend and in total",
            lambda: report_charts.lines(week_labels, trend, _usd_tick),
        ))

    # 3. Latency and 4. error rate, both from Langfuse.
    parts.append(_heading("Latency (p50 / p95) by model"))
    if observed is None:
        parts.append(_unavailable("Latency and error rate", error or "no data"))
    elif not week:
        parts.append(f'<p style="font-size:13px;color:{_INK2}">Langfuse holds no requests for this week.</p>')
    else:
        parts.append(_note(
            "Whole-request latency of the requests that succeeded, per local day: p50 is the typical request, "
            "p95 the slow tail. Each panel has its own scale. TTFT is time to the first output (streams only)."
        ))
        known = {b: [m for m in week if backend_of.get(m, "vllm") == b] for b in _backend_order({backend_of.get(m, "vllm") for m in week})}
        for backend, names in known.items():
            label = BACKEND_LABELS.get(backend, backend)
            busiest = [m for m in sorted(names, key=lambda m: -week[m]["ok"]) if week[m]["ok"] > 0][:PANEL_MODELS]
            parts.append(f'<p style="font-size:14px;font-weight:600;margin:16px 0 2px">{_esc(label)}</p>')
            if busiest:
                panels = [
                    (model, [
                        ("p50", report_charts.BLUE, [(day.get(model) or {}).get("latency_p50") for day in days]),
                        ("p95", report_charts.ORANGE, [(day.get(model) or {}).get("latency_p95") for day in days]),
                    ])
                    for model in busiest
                ]
                parts.append(_chart(
                    images, problems, f"latency_{backend}", f"Daily p50 and p95 latency per model, {label}",
                    lambda panels=panels: report_charts.line_panels(labels, panels, _ms_tick),
                ))
            ordered = model_catalog.sort_usage_rows(
                [{"model": m, "backend": backend, "type": type_of.get(m, "llm")} for m in names]
            )[:TABLE_MODELS]
            rows = []
            for item in ordered:
                model = item["model"]
                entry, then = week[model], last.get(model) or {}
                first = (ttft or {}).get(model) or {}
                rate = _error_rate(entry)
                rate_html = _pct(rate)
                if rate is not None and rate >= ERROR_RATE_ALERT and entry["ok"] + entry["errors"] >= ALERT_MIN_REQUESTS:
                    rate_html = f'<b style="color:{_BAD}">⚠ {rate_html}</b>'
                rows.append([
                    _esc(model), _int(entry["ok"] + entry["errors"]), _ms(entry.get("latency_p50")),
                    f"<b>{_ms(entry.get('latency_p95'))}</b>",
                    _delta(entry.get("latency_p95"), then.get("latency_p95"), worse="up"),
                    _ms(first.get("timeToFirstToken_p50")), _ms(first.get("timeToFirstToken_p95")),
                    _int(entry["errors"]), rate_html,
                ])
            parts.append(_table(
                [("Model", "left"), ("Requests", "right"), ("p50", "right"), ("p95", "right"), ("p95 vs last week", "right"),
                 ("TTFT p50", "right"), ("TTFT p95", "right"), ("Errors", "right"), ("Error rate", "right")],
                rows,
            ))

        parts.append(_heading("Error rate"))
        parts.append(_note(
            "Failed requests (connection failure or an error status from the model server) over all requests. "
            "Requests Guardrails refused or cut are left out of both."
        ))
        rows = []
        series = []
        for backend, names in known.items():
            ok, errors = _sum((week[m] for m in names), "ok"), _sum((week[m] for m in names), "errors")
            then = [last[m] for m in last if backend_of.get(m, "vllm") == backend]
            before_rate = _share(_sum(then, "errors"), _sum(then, "ok") + _sum(then, "errors"))
            color = report_charts.BACKEND_COLORS.get(backend, _MUTED)
            rows.append([
                _swatch(color) + _esc(BACKEND_LABELS.get(backend, backend)), _int(ok + errors), _int(errors),
                f"<b>{_pct(_share(errors, ok + errors))}</b>", _pct(before_rate),
                _delta(_share(errors, ok + errors), before_rate, worse="up"),
            ])
            per_day: list[float | None] = []
            for day in days:
                entries = [day[m] for m in day if backend_of.get(m, "vllm") == backend]
                rate = _share(_sum(entries, "errors"), _sum(entries, "ok") + _sum(entries, "errors"))
                per_day.append(None if rate is None else rate * 100)
            series.append((BACKEND_LABELS.get(backend, backend), color, per_day))
        rows.append([
            "<b>All</b>", _int(_sum(week.values(), "ok") + _sum(week.values(), "errors")), _int(_sum(week.values(), "errors")),
            f"<b>{_pct(overall)}</b>", _pct(overall_before), _delta(overall, overall_before, worse="up"),
        ])
        parts.append(_table(
            [("Backend", "left"), ("Requests", "right"), ("Errors", "right"), ("Error rate", "right"),
             ("Last week", "right"), ("Change", "right")],
            rows,
        ))
        parts.append(_chart(
            images, problems, "error_rate", "Error rate per day, by backend",
            lambda: report_charts.lines(labels, series, _pct_tick),
        ))

    notes = [
        "Tokens, requests and estimated cost come from the gateway's usage record and are complete. Latency and "
        "error rate come from Langfuse, where a request is dated by the moment it finished.",
    ]
    sampling = _sampling_note() if observed is not None else None
    if sampling:
        notes.append(_esc(sampling))
    subject = f"[{APP_TITLE}] Weekly usage report, {period.label}"
    if notable:
        subject += f" · ⚠ {len(notable)} to look at"
    return Rendered(subject, _page("Weekly usage report", period, parts, notes), images, problems)


# ── Guardrails report: figures ──

def _score_counts(client, start: date, end: date) -> Counter:
    """``(score name, value) -> count`` of the Guardrails scores over local days
    ``[start, end)``."""
    rows = langfuse_reader.metrics(client, {
        "view": "scores-categorical",
        "dimensions": [{"field": "name"}, {"field": "stringValue"}],
        "metrics": [_COUNT],
        "filters": [],
        "fromTimestamp": langfuse_reader.iso(local_day_start_utc_of(start)),
        "toTimestamp": langfuse_reader.iso(local_day_start_utc_of(end)),
    })
    counts: Counter = Counter()
    for row in rows:
        name = str(row.get("name") or "")
        if name in ("guardrails_verdict", "guardrails_action", "guardrails_group", "guardrails_category"):
            counts[(name, str(row.get("stringValue") or ""))] += langfuse_reader.count(row)
    return counts


def _guardrails_accounts(client, start: date, end: date, max_pages: int) -> tuple[dict[str, dict], bool]:
    """``langfuse_reader.guardrails_accounts`` over local days ``[start, end)``."""
    return langfuse_reader.guardrails_accounts(
        client, local_day_start_utc_of(start), local_day_start_utc_of(end), max_pages,
    )


def guardrails_figures(period: Period) -> dict[str, Any]:
    with langfuse_reader.new_client() as client:
        days = [_score_counts(client, day, day + timedelta(days=1)) for day in period.days]
        previous = _score_counts(client, period.previous.start, period.previous.end)
        accounts: dict[str, dict] | None = None
        before: dict[str, dict] = {}
        truncated, accounts_error = False, ""
        try:
            accounts, truncated = _guardrails_accounts(client, period.start, period.end, FLAGGED_MAX_PAGES)
            before, _cut = _guardrails_accounts(client, period.previous.start, period.previous.end, FLAGGED_MAX_PAGES // 2)
        except LangfuseError as exc:
            accounts_error = str(exc)
            logger.warning("Guardrails report: accounts not read | error={}", accounts_error)
    week: Counter = Counter()
    for counts in days:
        week.update(counts)
    return {
        "week": week, "days": days, "previous": previous, "accounts": accounts, "accounts_before": before,
        "accounts_truncated": truncated, "accounts_error": accounts_error,
    }


def _violation_share(entry: dict, requests: int | None) -> float | None:
    """The account's requests with a violation against all it made. A request
    Guardrails refused has no usage row, so the requests served can be fewer than
    the violations: the share is of whichever is larger, never above 100 %."""
    if not requests:
        return None
    return entry["violations"] / max(requests, entry["violations"])


def account_reasons(entry: dict, requests: int | None) -> list[str]:
    """Why an account is pointed out (empty: it is not)."""
    reasons = []
    if entry["violations"] >= USER_VIOLATION_MIN:
        reasons.append(f"{entry['violations']} requests with a violation")
    if entry["blocked"] >= USER_BLOCKED_MIN:
        reasons.append(f"{entry['blocked']} requests refused or cut")
    if entry["cloud"] >= USER_CLOUD_MIN:
        reasons.append(f"{entry['cloud']} violations on the way to or from a cloud model")
    share = _violation_share(entry, requests)
    if share is not None and entry["violations"] >= USER_SHARE_VIOLATION_MIN and share >= USER_SHARE_MIN:
        reasons.append(f"a violation in {share:.0%} of its requests")
    return reasons


def _account_requests(session: Session, period: Period, names: list[str]) -> tuple[dict[str, int], set[str]]:
    """``username -> requests this week`` (every backend: Guardrails judges cloud and
    on-prem traffic) for the accounts that still exist, and which of them are
    service accounts. A request Guardrails refused has no usage row, so it is not
    among them."""
    if not names:
        return {}, set()
    rows = session.exec(
        select(User.id, User.username, User.is_service_account).where(User.username.in_(names))  # type: ignore[attr-defined]
    ).all()
    ids = {user_id: username for user_id, username, _service in rows}
    usage = aggregate(session, period.start, period.end, ("user_id",), user_ids=list(ids))
    requests = {username: 0 for username in ids.values()}
    for (user_id,), row in usage.items():
        if user_id in ids:
            requests[ids[user_id]] += int(row["requests"])
    return requests, {username for _id, username, service in rows if service}


# ── Guardrails report: the mail ──

def guardrails_report(session: Session, period: Period) -> Rendered:
    figures: dict[str, Any] | None = None
    error = ""
    if not langfuse_reader.is_configured():
        error = "Langfuse is not configured."
    else:
        try:
            figures = guardrails_figures(period)
        except LangfuseError as exc:
            error = str(exc)
            logger.warning("Guardrails report: Langfuse read failed | error={}", error)
    requests: dict[str, int] = {}
    service: set[str] = set()
    if figures and figures["accounts"]:
        requests, service = _account_requests(session, period, list(figures["accounts"]))
        session.commit()
    return render_guardrails(period, figures, requests, service, error)


def _scope_counts(counts: Counter, scope: str, statuses: tuple[str, ...]) -> int:
    return sum(counts[("guardrails_verdict", f"{scope}:{status}")] for status in statuses)


def _group_modes(settings: dict[str, Any], scope: str) -> str:
    """What each group is set to in a scope now: ``DLP block · Conduct monitor``
    (``off`` when no group asks there)."""
    asking = (settings.get(scope) or {}).get("groups") or []
    return " · ".join(
        f"{config.GUARDRAILS_GROUP_TITLES[group]} {settings[group][scope]['mode']}" for group in asking
    ) or "off"


def _policy_line(settings: dict[str, Any]) -> tuple[str, list[str]]:
    """What Guardrails is set to now, as HTML (a line per group), and the scopes that judge."""
    on = [scope for scope in config.GUARDRAILS_SCOPES if (settings.get(scope) or {}).get("mode") in ("monitor", "block")]
    if not settings.get("active") or not on:
        return "Guardrails as configured now: <b>off</b>. Nothing is judged.", []
    lines = []
    for group in config.GUARDRAILS_GROUPS:
        modes = []
        for scope in on:
            if group not in settings[scope]["groups"]:
                continue
            info = settings[group][scope]
            closed = info["mode"] == "block" and info["on_failure"] == "closed"
            modes.append(f"{_esc(SCOPE_LABELS[scope].lower())} <b>{_esc(info['mode'])}</b>{' (fails closed)' if closed else ''}")
        lines.append(f"<b>{config.GUARDRAILS_GROUP_TITLES[group]}</b>: " + (", ".join(modes) if modes else "<b>off</b>") + ".")
    return (
        f"Guardrails as configured now: <b>on</b>, judged by <b>{_esc(settings.get('model') or 'the judge model')}</b>, "
        "both groups in one call.<br>" + "<br>".join(lines)
    ), on


def render_guardrails(
    period: Period, figures: dict[str, Any] | None, requests: dict[str, int], service: set[str], error: str = "",
) -> Rendered:
    images: dict[str, bytes] = {}
    problems: list[str] = [f"langfuse: {error}"] if error else []
    parts: list[str] = []
    subject = f"[{APP_TITLE}] Guardrails weekly report, {period.label}"
    settings = config.get_guardrails_settings()
    policy, judging = _policy_line(settings)
    parts.append(f'<p style="font-size:13px;color:{_INK2};margin:10px 0 0">{policy}</p>')
    if figures is None:
        parts.append(_unavailable("The Guardrails verdicts", error or "no data"))
        return Rendered(subject, _page("Guardrails weekly report", period, parts, []), images, problems)

    week, before = figures["week"], figures["previous"]

    def total(counts: Counter, statuses: tuple[str, ...]) -> int:
        return sum(_scope_counts(counts, scope, statuses) for scope in config.GUARDRAILS_SCOPES)

    judged, missed = total(week, JUDGED), total(week, NOT_JUDGED)
    violations, violations_before = total(week, ("violation",)), total(before, ("violation",))
    blocked, flagged = week[("guardrails_action", "block")], week[("guardrails_action", "flag")]
    checks = judged + missed

    accounts = figures["accounts"] or {}
    accounts_before = figures["accounts_before"] or {}
    pointed = {name: account_reasons(entry, requests.get(name)) for name, entry in accounts.items()}
    pointed = {name: reasons for name, reasons in pointed.items() if reasons}

    categories = {value: number for (name, value), number in week.items() if name == "guardrails_category" and number}
    categories_before = {value: number for (name, value), number in before.items() if name == "guardrails_category"}

    alerts: list[str] = []
    if not judging:
        alerts.append("Guardrails is <b>off</b> now: nothing is being judged.")
    if judging and not checks:
        alerts.append(
            "No verdict was recorded this week although Guardrails is on: check the judge "
            "(Admin &rarr; Security &rarr; Guardrails &rarr; Try a text) and that Langfuse is receiving data."
        )
    if checks and missed / checks >= NOT_JUDGED_ALERT:
        detail = ", ".join(
            f"{_int(total(week, (status,)))} {status.replace('_', ' ')}" for status in NOT_JUDGED if total(week, (status,))
        )
        alerts.append(
            f"The judge gave no verdict for <b>{_pct(missed / checks)}</b> of what it was asked ({_esc(detail)}). "
            "A scope that fails open served those unjudged; one that fails closed refused them."
        )
    if violations >= violations_before * VIOLATION_RISE_RATIO and violations - violations_before >= VIOLATION_RISE_MIN:
        alerts.append(f"Violations rose to <b>{_int(violations)}</b>, from {_int(violations_before)} last week.")
    fresh = [
        f"{_esc(name)} ({_int(number)})" for name, number in sorted(categories.items(), key=lambda kv: -kv[1])
        if number >= NEW_CATEGORY_MIN and not categories_before.get(name)
    ]
    if fresh:
        alerts.append(f"Categories that did not appear last week: <b>{', '.join(fresh)}</b>.")
    if pointed:
        names = ", ".join(_esc(name) for name in sorted(pointed, key=lambda n: -accounts[n]["violations"])[:8])
        more = f" and {len(pointed) - 8} more" if len(pointed) > 8 else ""
        alerts.append(
            f"<b>{len(pointed)} account{'s' if len(pointed) != 1 else ''}</b> to look at: {names}{more} (details below)."
        )
    if alerts:
        parts.append(_callout(alerts, f"⚠ {len(alerts)} thing{'s' if len(alerts) != 1 else ''} to look at", "warn"))
        subject += f" · ⚠ {len(alerts)} to look at"
    else:
        parts.append(_callout([], "✓ Nothing stood out this week", "ok"))

    parts.append(_tiles([
        ("Checks", report_charts.compact(checks), _delta(checks, total(before, JUDGED + NOT_JUDGED)) + " vs last week"),
        ("Violations", _int(violations), _delta(violations, violations_before, worse="up") + " vs last week"),
        ("Refused or cut", _int(blocked), "requests" if blocked else "none"),
        ("Flagged only", _int(flagged), "served, recorded" if flagged else "none"),
        ("No verdict", _pct(_share(missed, checks)), "of the checks" if missed else "none"),
    ]))

    # 1. By scope: what is sent and what is answered, cloud and on-prem.
    parts.append(_heading("By scope"))
    rows = []
    for scope in config.GUARDRAILS_SCOPES:
        asked = _scope_counts(week, scope, JUDGED + NOT_JUDGED)
        found, then = _scope_counts(week, scope, ("violation",)), _scope_counts(before, scope, ("violation",))
        unjudged, skipped = _scope_counts(week, scope, NOT_JUDGED), _scope_counts(week, scope, ("skipped",))
        mode = _group_modes(settings, scope)
        if not asked and not skipped and not then and mode == "off":
            continue
        rows.append([
            f'{_esc(SCOPE_LABELS[scope])}<div style="font-size:12px;color:{_MUTED}">{_esc(mode)}</div>', _int(asked),
            (_swatch(report_charts.CRITICAL) if found else "") + f"<b>{_int(found)}</b>",
            _pct(_share(found, asked)), _int(unjudged), _int(skipped), _int(then), _delta(found, then, worse="up"),
        ])
    if rows:
        parts.append(_table(
            [("Scope (modes now)", "left"), ("Checks", "right"), ("Violations", "right"), ("Share", "right"),
             ("No verdict", "right"), ("Skipped", "right"), ("Last week", "right"), ("Change", "right")],
            rows,
        ))
        parts.append(_note(
            "A <i>check</i> is one thing judged: what a request sends (input) or the model's answer with its tool "
            "calls (output), so one request can be two. <i>No verdict</i> is a timeout, an error, a reply that "
            "could not be read, or a request that ended first. <i>Skipped</i> had nothing new to judge. "
            "<i>Last week</i> and <i>Change</i> are about the violations."
        ))
    else:
        parts.append(f'<p style="font-size:13px;color:{_INK2}">No verdicts were recorded this week.</p>')
    if violations:
        def per_day(direction: str) -> list[float]:
            return [
                float(sum(_scope_counts(day, scope, ("violation",)) for scope in config.GUARDRAILS_SCOPES if scope.startswith(direction)))
                for day in figures["days"]
            ]

        series = [
            ("In what was sent", report_charts.CRITICAL, per_day("input")),
            ("In the answer", report_charts.WARNING, per_day("output")),
        ]
        parts.append(_chart(
            images, problems, "violations_by_day", "Violations per day, in what was sent and in the answer",
            lambda: report_charts.stacked_columns(list(WEEKDAYS), series),
        ))
    actions = [(value, week[("guardrails_action", value)]) for value in ("pass", "flag", "block")]
    if any(number for _value, number in actions):
        parts.append(_note(
            "What happened to the requests Guardrails looked at: "
            + ", ".join(f"<b>{_int(number)}</b> {value}" for value, number in actions)
            + ". <i>block</i> is a request refused, an answer withheld or a stream cut (a scope that fails closed "
            "counts its unjudged requests here too); <i>flag</i> was served and recorded: the scope is on "
            "<i>monitor</i>, the category's rule is <i>flag</i>, or the stream had already been delivered."
        ))

    # 2. By group: the data (DLP) and the behaviour (Conduct), each set on its own.
    def group_count(counts: Counter, group: str, *decided: str) -> int:
        return sum(counts[("guardrails_group", f"{group}:{value}")] for value in decided)

    rows = []
    for group in config.GUARDRAILS_GROUPS:
        looked = group_count(week, group, "pass", "flag", "block")
        found, then = group_count(week, group, "flag", "block"), group_count(before, group, "flag", "block")
        if not looked and not then:
            continue
        rows.append([
            f"<b>{config.GUARDRAILS_GROUP_TITLES[group]}</b>", _int(looked),
            (_swatch(report_charts.CRITICAL) if found else "") + f"<b>{_int(found)}</b>", _pct(_share(found, looked)),
            _int(group_count(week, group, "block")), _int(group_count(week, group, "flag")),
            _int(then), _delta(found, then, worse="up"),
        ])
    if rows:
        parts.append(_heading("By group"))
        parts.append(_table(
            [("Group", "left"), ("Requests", "right"), ("With a violation", "right"), ("Share", "right"),
             ("Refused or cut", "right"), ("Flagged only", "right"), ("Last week", "right"), ("Change", "right")],
            rows,
        ))
        parts.append(_note(
            "<i>DLP</i> is about the data (what the content holds, where it would go), <i>Conduct</i> about the "
            "behaviour (what is asked for, what an answer or a tool call would do). One judge call serves both, and "
            "each group decides by its own modes and categories, so a request can be counted under both. "
            "<i>Requests</i> is the requests in which the group asked the judge something."
        ))

    # 3. Categories.
    known = settings.get("categories") or {}

    def category_label(name: str) -> str:
        group = (known.get(name) or {}).get("group")
        title = config.GUARDRAILS_GROUP_TITLES.get(group)
        return _esc(name) + (f' <span style="color:{_MUTED}">({title})</span>' if title else "")

    parts.append(_heading("Categories"))
    if categories:
        most = max(categories.values())
        parts.append(_table(
            [("Category", "left"), ("Requests", "right"), ("", "left"), ("Last week", "right"), ("Change", "right")],
            [
                [category_label(name), _int(number), _bar(number / most, report_charts.BLUE), _int(categories_before.get(name, 0)),
                 _delta(number, categories_before.get(name, 0), worse="up")]
                for name, number in sorted(categories.items(), key=lambda kv: (-kv[1], kv[0]))
            ],
        ))
        parts.append(_note(
            "The categories are the ones written on the Guardrails card, each with the group it belongs to now. A verdict "
            "can name more than one, so these add up to more than the requests with a violation."
        ))
    else:
        parts.append(f'<p style="font-size:13px;color:{_INK2}">No category was reported this week.</p>')

    # 4. Accounts.
    parts.append(_heading("Accounts"))
    if figures["accounts_error"]:
        parts.append(_unavailable("The accounts behind the verdicts", figures["accounts_error"]))
        problems.append(f"langfuse accounts: {figures['accounts_error']}")
    elif not accounts:
        parts.append(f'<p style="font-size:13px;color:{_INK2}">No request had a violation.</p>')
    else:
        def account_row(name: str, reasons: list[str] | None) -> list[str]:
            entry = accounts[name]
            asked = requests.get(name)
            then = (accounts_before.get(name) or {}).get("violations", 0)
            return [
                f"<b>⚠ {_esc(name)}</b>" if reasons else _esc(name),
                f"<b>{_int(entry['violations'])}</b>", _int(entry["cloud"]), _int(entry["blocked"]),
                *(_int((entry.get("groups") or {}).get(group, 0)) for group in config.GUARDRAILS_GROUPS),
                _int(asked) if asked is not None else "–",
                _pct(_violation_share(entry, asked)) if asked else "–",
                _int(then) if then else f'<span style="color:{_MUTED}">–</span>',
            ]

        def account_detail(name: str, reasons: list[str] | None) -> str:
            """What is said of an account in words, under its row: a column
            each made the table wider than a mail window."""
            entry = accounts[name]
            said = []
            if name in service:
                said.append("(service account)")
            elif requests.get(name) is None and name != "(unknown)":
                said.append("(no longer an account)")
            if reasons:
                said.append(f'<span style="color:{_INK}">{_esc("; ".join(reasons))}</span>')
            where = [f"{_int(entry[key])} {label}" for key, label in (("input", "in what it sent"), ("output", "in an answer"))
                     if entry.get(key)]
            if where:
                said.append(", ".join(where))
            top = ", ".join(f"{_esc(c)} ({n})" for c, n in entry["categories"].most_common(3))
            if top:
                said.append(top)
            return " &middot; ".join(said)

        columns = [
            ("Account", "left"), ("Violations", "right"), ("Cloud", "right"), ("Refused", "right"),
            *((config.GUARDRAILS_GROUP_TITLES[group], "right") for group in config.GUARDRAILS_GROUPS),
            ("Requests", "right"), ("Share", "right"), ("Last week", "right"),
        ]
        ranked = sorted(accounts, key=lambda n: (-accounts[n]["violations"], -accounts[n]["blocked"], n))
        if pointed:
            listed = [name for name in ranked if name in pointed]
            parts.append(f'<p style="font-size:14px;font-weight:600;margin:12px 0 2px">⚠ To look at ({len(pointed)})</p>')
            parts.append(_table(
                columns, [account_row(name, pointed[name]) for name in listed],
                [account_detail(name, pointed[name]) for name in listed],
            ))
        others = [name for name in ranked if name not in pointed][:OTHER_ACCOUNTS]
        if others:
            parts.append('<p style="font-size:14px;font-weight:600;margin:12px 0 2px">Other accounts with a violation</p>')
            parts.append(_table(
                columns, [account_row(name, None) for name in others], [account_detail(name, None) for name in others],
            ))
        quiet = len([n for n in accounts if n not in pointed]) - len(others)
        if quiet > 0:
            parts.append(_note(f"{quiet} more account{'s' if quiet != 1 else ''} had fewer."))
        parts.append(_note(
            "<i>Violations</i> is the account's requests in which the judge found one. <i>Cloud</i> is how many of "
            "them were going to or coming from Azure / AWS, <i>Refused</i> how many were refused or cut, <i>DLP</i> "
            "and <i>Conduct</i> how many each group flagged or blocked. <i>Requests</i> is everything the account "
            "was served this week (a refused request is not among them), <i>Share</i> the violations against that, "
            "<i>Last week</i> its violations the week before. Under each account: why it is pointed out, whether the "
            "violations were in what it sent or in an answer (a request can be both), and its most frequent categories."
        ))
        parts.append(_note(
            f"An account is pointed out for {USER_VIOLATION_MIN}+ requests with a violation, {USER_BLOCKED_MIN}+ "
            f"refused or cut, {USER_CLOUD_MIN}+ violations to or from a cloud model, or a violation in "
            f"{USER_SHARE_MIN:.0%}+ of its requests (at least {USER_SHARE_VIOLATION_MIN})."
        ))
        if figures["accounts_truncated"]:
            parts.append(_note(
                f"Only the first {FLAGGED_MAX_PAGES * langfuse_reader.PAGE_SIZE:,} requests with a violation per "
                "direction were read: the counts per account are a lower bound this week."
            ))
        where = langfuse_reader.host()
        link = f'<a href="{_esc(where)}">Langfuse</a>' if where.startswith(("http://", "https://")) else "Langfuse"
        parts.append(_note(
            f"To see what was sent or answered: in {link}, filter Tracing by the user and the tag "
            "<code>guardrails_input:violation</code> or <code>guardrails_output:violation</code> "
            "(the content is there only when LANGFUSE_CAPTURE_IO is on)."
        ))

    notes = [
        "This mail holds counts only, never the judged content. The judge is a model and makes mistakes in both "
        "directions: a count here is a reason to look, not a finding.",
        "All figures come from Langfuse, where a request is dated by the moment it finished. "
        "A scope on <i>monitor</i> refuses nothing.",
    ]
    sampling = _sampling_note()
    if sampling:
        notes.append(_esc(sampling))
    return Rendered(subject, _page("Guardrails weekly report", period, parts, notes), images, problems)
