"""Langfuse observability integration.

Emits one Langfuse generation per billable request at the `_log_usage` seam.
See docs/langfuse-observability.md for the design.

This module imports cleanly WITHOUT the `langfuse` package installed — the SDK
is imported lazily inside the client accessor, and the pure helpers below never
touch it. That keeps the integration a true no-op when unconfigured and keeps
the request path free of Langfuse import cost.
"""

from __future__ import annotations

import contextvars
import json
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from loguru import logger

# Per-request header context — set by the auth dependency (which has the
# Request), read at the `_log_usage` seam. A contextvar (not threading through
# every proxy function) keeps the wiring to a single touch-point, and it is
# visible at the seam because `_emit_observation` reads it in the request's
# own async task; only the finished GenerationRecord goes to a worker thread.
_request_meta: contextvars.ContextVar[dict] = contextvars.ContextVar(
    "langfuse_request_meta", default={}
)


def set_request_meta(
    user_agent: str | None = None,
    x_app: str | None = None,
    session_id: str | None = None,
    x_title: str | None = None,
    path: str | None = None,
) -> None:
    _request_meta.set(
        {
            # The path the client called, as it arrived (``/chat/completions``
            # stays without its ``/v1``): the generation's name in Langfuse.
            "path": path,
            "user_agent": user_agent,
            "x_app": x_app,
            "x_title": x_title,
            "session_id": session_id,
            "input_payload": None,
            # Monotonic clock at request entry (set by RequestMetaMiddleware, which
            # runs at the very start of every HTTP request in the request's own
            # task). Read at the _log_usage seam to compute request latency — see
            # request_latency_ms().
            "start_monotonic": time.monotonic(),
        }
    )


def request_latency_ms() -> float | None:
    """Milliseconds elapsed since the request entered the proxy, or None if the
    request-start marker is missing (e.g. a code path that bypassed the
    middleware). Read at the `_log_usage` seam to stamp the Langfuse
    generation's duration."""
    start = _request_meta.get().get("start_monotonic")
    if start is None:
        return None
    return (time.monotonic() - start) * 1000.0


# ---------------------------------------------------------------------------
# Phase timing — where a request's wall time went
#
# Marks are monotonic timestamps stored in the request-meta dict:
#   upstream_first_sent / upstream_sent  — first / latest downstream request
#   upstream_headers                     — latest downstream response headers
#   first_output                         — first output event of a stream
# The send / headers marks come from httpx event hooks on the user-traffic
# clients (one wiring point for every backend and route); the first-output
# mark from the stream pumps. request_timing() turns them into durations at
# the _log_usage / _log_error seam. Field names are backend-neutral on
# purpose: the backend is already a tag on the generation.
# ---------------------------------------------------------------------------

# Response headers that carry the downstream's own request id (Azure APIM,
# OpenAI-style, AWS), first match wins. Worth having on a slow generation
# when filing a ticket with the provider.
_UPSTREAM_REQUEST_ID_HEADERS = ("apim-request-id", "x-request-id", "x-amzn-requestid")

# Stream events sent before the model produces anything: Responses API
# lifecycle, Anthropic `message_start` / `ping`, Converse `messageStart`.
# The first event NOT in this set is the first output (TTFT).
_PRE_OUTPUT_EVENT_TYPES = frozenset({
    "response.created", "response.in_progress", "response.queued",
    "message_start", "ping",
    "messageStart",
})


def _live_meta() -> dict | None:
    """The current request's meta dict, or None outside a request. The
    contextvar default is one shared dict, so it must never be mutated."""
    meta = _request_meta.get()
    return meta if meta.get("start_monotonic") is not None else None


async def _on_upstream_request(request) -> None:
    """httpx request hook: a downstream call is about to be sent."""
    try:
        meta = _live_meta()
        if meta is None:
            return
        now = time.monotonic()
        meta.setdefault("upstream_first_sent", now)
        meta["upstream_sent"] = now
        meta["upstream_attempts"] = meta.get("upstream_attempts", 0) + 1
        # host[:port] only: netloc would carry user:pass@ from a base URL.
        url = request.url
        meta["upstream_host"] = f"{url.host}:{url.port}" if url.port else url.host
    except Exception:
        pass


async def _on_upstream_response(response) -> None:
    """httpx response hook: downstream response headers arrived."""
    try:
        meta = _live_meta()
        if meta is None:
            return
        meta["upstream_headers"] = time.monotonic()
        meta.pop("upstream_request_id", None)
        for h in _UPSTREAM_REQUEST_ID_HEADERS:
            value = response.headers.get(h)
            if value:
                meta["upstream_request_id"] = value[:128]
                break
    except Exception:
        pass


# Passed as `event_hooks=` to the user-traffic httpx clients (server_state).
UPSTREAM_EVENT_HOOKS = {
    "request": [_on_upstream_request],
    "response": [_on_upstream_response],
}


def mark_first_output() -> None:
    """Stamp the first output of a stream (first call wins)."""
    meta = _live_meta()
    if meta is not None:
        meta.setdefault("first_output", time.monotonic())


def is_output_event_type(event_type: str | None) -> bool:
    return event_type not in _PRE_OUTPUT_EVENT_TYPES


def is_output_sse_line(line: str) -> bool:
    """Whether a downstream SSE line is model output (not a separator,
    `event:` line, `[DONE]`, comment or pre-output lifecycle event)."""
    if not line.startswith("data: "):
        return False
    data = line[6:].strip()
    if not data or data == "[DONE]":
        return False
    try:
        event = json.loads(data)
    except ValueError:
        return False
    if not isinstance(event, dict):
        return False
    return is_output_event_type(event.get("type"))


def first_output_seen() -> bool:
    meta = _live_meta()
    return meta is None or "first_output" in meta


def request_timing(output_tokens: int = 0) -> dict[str, Any]:
    """Phase durations of the current request, from the marks above. Only
    phases that were observed are included (a non-stream call has no TTFT).

      gateway_overhead_ms  request entry → first downstream send (auth, DB,
                           concurrency lease, body parse and translation,
                           and the wait for Guardrails' judge where an input
                           scope is in block)
      upstream_attempts    downstream calls made (> 1: failover or fallback)
      retry_ms             first → last send, time lost to earlier attempts
      upstream_ttfb_ms     last send → its response headers
      ttft_ms              request entry → first output event (streams)
      generation_ms        first output → now
      output_tps           output tokens / generation time
      upstream_host        host:port the last attempt went to
      upstream_request_id  the downstream's request id header
    """
    meta = _live_meta()
    if meta is None:
        return {}
    now = time.monotonic()
    t0 = meta["start_monotonic"]

    def ms(seconds: float) -> float:
        return round(seconds * 1000.0, 1)

    out: dict[str, Any] = {}
    first_sent = meta.get("upstream_first_sent")
    sent = meta.get("upstream_sent")
    headers = meta.get("upstream_headers")
    first_output = meta.get("first_output")
    if first_sent is not None:
        out["gateway_overhead_ms"] = ms(first_sent - t0)
        attempts = meta.get("upstream_attempts", 1)
        out["upstream_attempts"] = attempts
        if attempts > 1:
            out["retry_ms"] = ms(sent - first_sent)
    # headers < sent: the latest attempt never got a response.
    if headers is not None and sent is not None and headers >= sent:
        out["upstream_ttfb_ms"] = ms(headers - sent)
    if first_output is not None:
        out["ttft_ms"] = ms(first_output - t0)
        gen_s = now - first_output
        out["generation_ms"] = ms(gen_s)
        # Below 100 ms the rate is noise (a one-chunk reply).
        if output_tokens > 0 and gen_s >= 0.1:
            out["output_tps"] = round(output_tokens / gen_s, 1)
    for key in ("upstream_host", "upstream_request_id"):
        if meta.get(key):
            out[key] = meta[key]
    return out


def set_guardrails_result(direction: str, result: Any) -> None:
    """Stash a Guardrails verdict for this request (app/services/guardrails.py) under its
    direction, ``input`` or ``output``: a dict, or a ``guardrails.Pending`` (still
    being judged) that ``record_generation`` resolves. Read at the
    ``_log_usage`` / ``_log_error`` seams so the request's own generation
    carries it. No-op outside a request."""
    meta = _live_meta()
    if meta is not None:
        meta.setdefault("guardrails", {})[direction] = result


def set_io_input(payload: Any) -> None:
    """Stash the request input (OpenAI chat `messages` shape) for Phase 2 I/O
    capture. Set by the forward_* functions (which have the translated body)
    only when capture is enabled; read at the `_log_usage` seam."""
    meta = _request_meta.get()
    # Mutate the current context's dict so the seam sees it without a re-set.
    if meta:
        meta["input_payload"] = payload
    else:
        _request_meta.set(
            {"user_agent": None, "x_app": None, "session_id": None, "input_payload": payload}
        )


def get_request_meta() -> dict:
    return _request_meta.get()


# The headers a client names its conversation in, the first one present wins:
# the general one, then Claude Code's own, whose value is the name of its
# transcript file and the ``session_id`` its hooks send.
_SESSION_HEADERS = ("x-session-id", "x-claude-code-session-id")


def _session_of(headers: dict[str, str]) -> str | None:
    """The conversation a request belongs to, None when the client names none.
    One over 200 characters counts as none: Langfuse does not take it."""
    for name in _SESSION_HEADERS:
        value = headers.get(name, "").strip()
        if 0 < len(value) <= 200:
            return value
    return None


class RequestMetaMiddleware:
    """Pure-ASGI middleware that stashes request headers (User-Agent, x-app,
    x-title, the session's) and the path the client called into the
    request-meta contextvar for the observability hook.

    Must be pure ASGI (NOT BaseHTTPMiddleware) and NOT a sync FastAPI
    dependency: a contextvar written in a sync dependency runs in a threadpool
    copy and is lost, and BaseHTTPMiddleware breaks contextvar propagation into
    streaming bodies. A pure-ASGI middleware sets the contextvar in the
    request's own task, so it stays visible at the `_log_usage` seam for both
    non-stream and streaming responses (verified).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            headers: dict[str, str] = {}
            for k, v in scope.get("headers") or []:
                try:
                    headers[k.decode("latin-1").lower()] = v.decode("latin-1")
                except Exception:
                    pass
            set_request_meta(
                user_agent=headers.get("user-agent"),
                x_app=headers.get("x-app"),
                session_id=_session_of(headers),
                x_title=headers.get("x-title"),
                path=scope.get("path"),
            )
        await self.app(scope, receive, send)

# ---------------------------------------------------------------------------
# Pure helpers (no Langfuse dependency)
# ---------------------------------------------------------------------------

# OpenAI-style surfaces the gateway exposes that are NOT the Anthropic /v1/messages
# family. Used to label a client without a User-Agent as "openai-compatible".
_OPENAI_STYLE_PREFIXES = (
    "/v1/chat/completions",
    "/v1/responses",
    "/v1/embeddings",
    "/v1/rerank",
    "/v1/score",
    "/v1/completions",
)


# The name a client is recorded under is text the client sent, so it is always
# cut down to this before it reaches Langfuse: lowercase letters, digits, "."
# and "-", at most _CLIENT_LABEL_MAX characters.
_CLIENT_LABEL_MAX = 40
_NOT_LABEL_CHARS = re.compile(r"[^a-z0-9.]+")

# A tool's User-Agent, wherever the marker stands in it → the name it is
# recorded under. First match wins, so the longer marker comes first.
_UA_MARKERS = (
    ("claude-cli", "claude-code"),
    ("claude-code", "claude-code"),
    ("roo-code", "roo-code"),
    ("roocode", "roo-code"),
    ("roo-cline", "roo-code"),
    ("kilo-code", "kilo-code"),
    ("kilocode", "kilo-code"),
    ("codex_cli_rs", "codex-cli"),
)

# Different spellings of one client, after _client_slug.
_CLIENT_ALIASES = {
    "claude-cli": "claude-code",
    "roocode": "roo-code",
    "roo-cline": "roo-code",
    "kilocode": "kilo-code",
    "codex-cli-rs": "codex-cli",
    "asyncopenai-python": "openai-python",
    "asyncanthropic-python": "anthropic-python",
    "mozilla": "browser",
}

# The first product of a User-Agent: ``name`` or ``name/version``.
_UA_PRODUCT = re.compile(r"^\s*([^\s/()]+)(?:/([^\s()]+))?")
_UA_VERSION_LIKE = re.compile(r"v?\d")


def _client_slug(text: str | None) -> str:
    """Client-sent text as a label: ``Roo Code`` → ``roo-code``. Empty when
    nothing usable is left."""
    slug = _NOT_LABEL_CHARS.sub("-", (text or "").lower()).strip("-.")
    return slug[:_CLIENT_LABEL_MAX].rstrip("-.")


def _ua_product(user_agent: str | None) -> str:
    """The first product of a User-Agent as a label: ``python-httpx/0.27`` →
    ``python-httpx``. The OpenAI and Anthropic SDKs put the language where a
    version would be (``OpenAI/Python 1.40.0``): it is part of the name
    (``openai-python``)."""
    match = _UA_PRODUCT.match(user_agent or "")
    if not match:
        return ""
    name, version = match.group(1), match.group(2) or ""
    if version and not _UA_VERSION_LIKE.match(version):
        name = f"{name}-{version}"
    return _client_slug(name)


def classify_client(
    user_agent: str | None,
    endpoint: str,
    x_app: str | None = None,
    x_title: str | None = None,
) -> str:
    """The agent or application a request came from, as one label.

    Every client shows up under a name of its own instead of in a bucket, so
    the ``client`` score and tag list what really calls the gateway:

    1. The name the client gives itself in ``X-Title`` (the OpenRouter
       convention, which coding agents such as Roo Code follow, and what an
       in-house application sets to be told apart from the SDK it is built
       on): ``Invoice Bot`` → ``invoice-bot``.
    2. A known tool's marker (``x-app: cli`` or its User-Agent):
       ``claude-code``, ``roo-code``, ``kilo-code``, ``codex-cli``.
    3. The User-Agent's first product, whatever it is: ``openai-python``,
       ``anthropic-js``, ``python-httpx``, ``curl``, ``litellm``...
    4. No usable User-Agent: the endpoint family (``anthropic-sdk``,
       ``openai-compatible``), else ``other``.

    The label is the client's own claim, cut to a bounded slug: it is for
    observability only, never a reason to route, limit or refuse a request.
    The raw User-Agent is also stored in metadata.
    """
    declared = _client_slug(x_title)
    if declared:
        return _CLIENT_ALIASES.get(declared, declared)

    ua = (user_agent or "").lower()
    if (x_app or "").lower() == "cli":
        return "claude-code"
    for marker, label in _UA_MARKERS:
        if marker in ua:
            return label

    product = _ua_product(user_agent)
    if product:
        return _CLIENT_ALIASES.get(product, product)

    # No usable User-Agent: fall back to the endpoint family.
    if endpoint.startswith("/v1/messages"):
        return "anthropic-sdk"
    if any(endpoint.startswith(p) for p in _OPENAI_STYLE_PREFIXES):
        return "openai-compatible"
    return "other"


# Phase durations also emitted as NUMERIC scores (chartable).
_TIMING_SCORES = ("gateway_overhead_ms", "upstream_ttfb_ms", "output_tps")


def build_scores(
    *,
    empty_turn: bool,
    fallback_used: bool,
    client: str,
    output_tokens: int,
    is_error: bool = False,
    timing: dict | None = None,
) -> list[dict]:
    """Build the per-request Langfuse scores.

    Low-cardinality categoricals (`empty_turn`, `fallback_used`, `client`) go
    in as CATEGORICAL so the `scores-categorical` view can chart their
    distribution and trend; `output_tokens` is NUMERIC for the
    `scores-numeric` view. Booleans are emitted as the strings "true"/"false"
    (categorical values are strings).

    For a failed request (`is_error`) the per-response signals are meaningless,
    so only `client` and a `request_error=true` categorical are emitted — the
    latter lets you chart error rate per model / endpoint / user.

    The phase durations in ``_TIMING_SCORES`` that were measured (see
    request_timing) are added as NUMERIC scores, so they can be charted per
    model / backend; metadata alone only filters. TTFT needs no score: it
    is the generation's ``completion_start_time``.
    """
    if is_error:
        return [
            {"name": "request_error", "value": "true", "data_type": "CATEGORICAL"},
            {"name": "client", "value": client, "data_type": "CATEGORICAL"},
        ]
    scores = [
        {"name": "empty_turn", "value": "true" if empty_turn else "false", "data_type": "CATEGORICAL"},
        {"name": "fallback_used", "value": "true" if fallback_used else "false", "data_type": "CATEGORICAL"},
        {"name": "client", "value": client, "data_type": "CATEGORICAL"},
        {"name": "output_tokens", "value": output_tokens, "data_type": "NUMERIC"},
    ]
    for name in _TIMING_SCORES:
        if timing and timing.get(name) is not None:
            scores.append({"name": name, "value": timing[name], "data_type": "NUMERIC"})
    return scores


def resolve_verdict(verdict: Any) -> dict | None:
    """The verdict dict; a ``guardrails.Pending`` not settled yet resolves to
    ``pending`` (it never blocks). Never raises."""
    if verdict is None or isinstance(verdict, dict):
        return verdict
    try:
        return verdict.resolve()
    except Exception:
        return None


def verdict_categories(verdict: dict | None) -> list[str]:
    """The categories of a verdict, as strings (the parser already bounds
    their number and length)."""
    cats = (verdict or {}).get("categories")
    if not isinstance(cats, (list, tuple)):
        return []
    return [str(c) for c in cats if c]


GUARDRAILS_DIRECTIONS: tuple[str, ...] = ("input", "output")
_GUARDRAILS_ACTION_RANK = {"pass": 0, "flag": 1, "block": 2}


def resolve_guardrails(guardrails: Any) -> dict[str, dict] | None:
    """``{direction: verdict dict}`` of a request's Guardrails verdicts; one still
    being judged resolves to ``pending`` (it never blocks). Never raises."""
    if not isinstance(guardrails, dict):
        return None
    out: dict[str, dict] = {}
    for direction in GUARDRAILS_DIRECTIONS:
        verdict = resolve_verdict(guardrails.get(direction))
        if isinstance(verdict, dict):
            out[direction] = verdict
    return out or None


def unsettled_verdicts(guardrails: Any) -> list[Any]:
    """The Guardrails verdicts of a request that are still being judged: what its
    Langfuse generation waits for."""
    found = list(guardrails.values()) if isinstance(guardrails, dict) else []
    return [v for v in found if v is not None and not isinstance(v, dict) and not v.done()]


def build_guardrails_scores(guardrails: dict[str, dict] | None) -> list[dict]:
    """Categorical scores for the Guardrails verdicts:

      guardrails_input / guardrails_output  clean | violation | skipped | timeout | error
                              | parse_error | pending
      guardrails_verdict             "<scope>:<status>", one per direction judged
                              (input_cloud:violation, output_local:clean,
                              ...): the score list groups by a name and a
                              value only, and this is what lets a report
                              count each of the four scopes
      guardrails_action              pass | flag | block: the stricter of the two
                              (flag = the policy would block, but the scope is
                              on monitor or the stream was already delivered)
      guardrails_group               "<group>:<action>", one per group that asked
                              (dlp:block, conduct:pass): what each of the two
                              policy groups decided, the stricter of the two
                              directions
      guardrails_category            one score per category the judge reported

    and, when the judge was called, two NUMERIC ones (chartable; the
    per-direction figures are metadata, which only filters):

      guardrails_judge_ms            the judge's own time, both directions
                              together (a stream judged as it came: all its
                              calls)
      guardrails_wait_ms             how long the request and its answer were
                              held for a verdict: what Guardrails added to the
                              request's latency. 0 under monitor, where the
                              judge runs alongside
    """
    if not guardrails:
        return []
    scores = [
        {"name": f"guardrails_{direction}", "value": str(verdict.get("status")), "data_type": "CATEGORICAL"}
        for direction, verdict in guardrails.items()
    ]
    scores += [
        {"name": "guardrails_verdict", "value": f"{verdict['scope']}:{verdict.get('status')}", "data_type": "CATEGORICAL"}
        for verdict in guardrails.values() if verdict.get("scope")
    ]
    action = max((str(v.get("action")) for v in guardrails.values()), key=lambda a: _GUARDRAILS_ACTION_RANK.get(a, 0))
    scores.append({"name": "guardrails_action", "value": action, "data_type": "CATEGORICAL"})
    scores += [
        {"name": "guardrails_group", "value": f"{group}:{decided}", "data_type": "CATEGORICAL"}
        for group, decided in guardrails_groups(guardrails).items()
    ]
    scores += [{"name": "guardrails_category", "value": c, "data_type": "CATEGORICAL"} for c in guardrails_categories(guardrails)]
    judged = _guardrails_ms(guardrails, "latency_ms")
    if judged is not None:
        scores.append({"name": "guardrails_judge_ms", "value": judged, "data_type": "NUMERIC"})
        scores.append({"name": "guardrails_wait_ms", "value": _guardrails_ms(guardrails, "waited_ms") or 0.0, "data_type": "NUMERIC"})
    return scores


def _guardrails_ms(guardrails: dict[str, dict], key: str) -> float | None:
    """A duration of the verdicts, both directions together; None when
    neither has it (the judge was not called)."""
    found = [v.get(key) for v in guardrails.values()]
    found = [v for v in found if isinstance(v, (int, float)) and not isinstance(v, bool)]
    return round(float(sum(found)), 1) if found else None


def guardrails_groups(guardrails: dict[str, dict] | None) -> dict[str, str]:
    """``{group: action}`` over both verdicts: what each policy group that
    asked decided, the stricter of the two directions."""
    out: dict[str, str] = {}
    for verdict in (guardrails or {}).values():
        groups = verdict.get("groups")
        for group, decided in (groups.items() if isinstance(groups, dict) else ()):
            decided = str(decided)
            if group not in out or _GUARDRAILS_ACTION_RANK.get(decided, 0) > _GUARDRAILS_ACTION_RANK.get(out[group], 0):
                out[str(group)] = decided
    return out


def guardrails_categories(guardrails: dict[str, dict] | None) -> list[str]:
    """The categories of both verdicts, once each (admin-given names)."""
    out: list[str] = []
    for verdict in (guardrails or {}).values():
        for c in verdict_categories(verdict):
            if c not in out:
                out.append(c)
    return out


def guardrails_metadata(guardrails: dict[str, dict] | None) -> dict[str, Any]:
    """The verdicts as flat ``guardrails_<direction>_*`` metadata keys (filterable)."""
    out: dict[str, Any] = {}
    for direction, verdict in (guardrails or {}).items():
        for key in ("scope", "status", "action", "categories", "latency_ms", "waited_ms", "detail", "reason",
                    "mode", "on_failure", "tokens", "images", "images_unjudged", "checks"):
            value = verdict.get(key)
            if value is not None and value != []:
                out[f"guardrails_{direction}_{key}"] = value
        groups = verdict.get("groups")
        for group, decided in (groups.items() if isinstance(groups, dict) else ()):
            out[f"guardrails_{direction}_{group}"] = decided
        if verdict.get("model"):
            out["guardrails_model"] = verdict["model"]
    return out


class StreamingChatOutput:
    """Accumulate OpenAI streaming ``delta``s into a single assistant-message
    dict for Langfuse output capture (Phase 2).

    A streamed turn is split across many ``delta``s: text in ``content``,
    reasoning in ``reasoning_content``, and tool calls in ``tool_calls``
    fragments — the ``id`` / ``function.name`` arrive once on the opening
    fragment, and ``function.arguments`` is streamed in pieces keyed by
    ``index``. Concatenating only ``content`` (what the proxies used to do)
    drops a tool-call-only turn entirely, leaving an empty Langfuse output.
    This reassembles the whole turn so a streamed output matches what the
    non-stream path records (the assistant ``message`` dict, incl.
    ``tool_calls``).
    """

    def __init__(self) -> None:
        self._text: list[str] = []
        self._reasoning: list[str] = []
        # index -> {"id", "type", "function": {"name", "arguments"}}
        self._tool_calls: dict[int, dict] = {}
        # index -> streamed argument fragments, joined in as_message (a
        # string re-concatenated in a dict is copied on every fragment)
        self._tool_args: dict[int, list[str]] = {}

    def add_delta(self, delta: Any) -> None:
        if not isinstance(delta, dict):
            return
        content = delta.get("content")
        if isinstance(content, str) and content:
            self._text.append(content)
        reasoning = delta.get("reasoning_content")
        if isinstance(reasoning, str) and reasoning:
            self._reasoning.append(reasoning)
        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            slot = self._tool_calls.setdefault(
                tc.get("index", 0),
                {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
            )
            if tc.get("id"):
                slot["id"] = tc["id"]
            if tc.get("type"):
                slot["type"] = tc["type"]
            fn = tc.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] = fn["name"]
            args = fn.get("arguments")
            if isinstance(args, str) and args:
                self._tool_args.setdefault(tc.get("index", 0), []).append(args)

    def as_message(self) -> dict | None:
        """The assembled assistant message, or None when nothing was captured
        (so an output is omitted only when the turn truly produced nothing)."""
        if not (self._text or self._reasoning or self._tool_calls):
            return None
        msg: dict[str, Any] = {
            "role": "assistant",
            "content": "".join(self._text) if self._text else None,
        }
        if self._reasoning:
            msg["reasoning_content"] = "".join(self._reasoning)
        if self._tool_calls:
            for i, parts in self._tool_args.items():
                self._tool_calls[i]["function"]["arguments"] = "".join(parts)
            msg["tool_calls"] = [self._tool_calls[i] for i in sorted(self._tool_calls)]
        return msg


# ---------------------------------------------------------------------------
# Generation record + Langfuse client (lazy, env-gated)
# ---------------------------------------------------------------------------

@dataclass
class GenerationRecord:
    """Everything needed to emit one Langfuse generation. Built at the
    `_log_usage` seam from primitives (no ORM object) so it is trivial to test.
    """
    username: str            # -> Langfuse userId (human-readable handle)
    user_id: str             # immutable anchor -> metadata.user_id
    endpoint: str            # the route that served it, with its /v1 -> metadata.endpoint
    backend: str             # "vllm" | "azure"  -> tag
    model_alias: str         # user-facing alias -> `model`
    real_model: str          # downstream model/deployment -> metadata
    model_type: str          # llm | vlm | embedding | reranker -> tag
    usage: dict              # {"input": int, "output": int, "cache_read_input_tokens": int?}
    cost: dict               # {"input": float, "output": float, "total": float, ...}
    output_tokens: int       # numeric score
    empty_turn: bool = False
    fallback_reason: str | None = None
    model_parameters: dict | None = None
    req_shape: dict | None = None       # {msgs, asst, asst_thinking, asst_empty}
    latency_ms: float | None = None
    timing: dict | None = None          # request_timing(): phase durations
    # The path the client called, as it arrived -> generation `name` and the
    # trace's name (the groupable dimension). None outside a request: the
    # name is then `endpoint`.
    request_path: str | None = None
    user_agent: str | None = None
    x_app: str | None = None
    x_title: str | None = None          # the name the client gives itself (X-Title)
    session_id: str | None = None
    display_name: str | None = None
    # The service account that sent the request for this user
    # (X-On-Behalf-Of) -> metadata + tag; None for the account's own key.
    service_account: str | None = None
    # What that service account wrote in ``X-Gateway-Tags``
    # (deps._gateway_tags) -> metadata ``tag_<key>``.
    request_tags: dict | None = None
    error: str | None = None
    is_error: bool = False              # failed request → level=ERROR + request_error score
    input_payload: Any = None           # Phase 2 (LANGFUSE_CAPTURE_IO)
    output_payload: Any = None          # Phase 2
    guardrails: Any = None                     # {"input" / "output": verdict dict or guardrails.Pending}
    blocked: bool = False               # refused, or its stream cut, by Guardrails → level=WARNING


_client = None
_initialized = False
_sample_rate: float | None = None


def _config_present() -> bool:
    return bool(
        os.getenv("LANGFUSE_HOST")
        and os.getenv("LANGFUSE_PUBLIC_KEY")
        and os.getenv("LANGFUSE_SECRET_KEY")
    )


def capture_io_enabled() -> bool:
    """Phase 2 global flag — whether to attach request/response content."""
    return os.getenv("LANGFUSE_CAPTURE_IO", "").strip().lower() in ("1", "true", "yes", "on")


def get_sample_rate() -> float:
    """Fraction of billable requests to record in Langfuse (LANGFUSE_SAMPLE_RATE).

    Parsed once and cached (like the client singleton, reset via
    reset_langfuse_cache) so a malformed value warns a single time instead of
    on every request. Unset/blank or unparsable -> 1.0 (record everything);
    out-of-range values are clamped into [0.0, 1.0]. 0.0 disables recording
    entirely while keeping the client configured.
    """
    global _sample_rate
    if _sample_rate is not None:
        return _sample_rate
    raw = os.getenv("LANGFUSE_SAMPLE_RATE", "").strip()
    rate = 1.0
    if raw:
        try:
            rate = float(raw)
        except ValueError:
            logger.warning(
                "Invalid LANGFUSE_SAMPLE_RATE={!r} — expected a number in [0.0, 1.0]; using 1.0",
                raw,
            )
            rate = 1.0
        else:
            if rate < 0.0 or rate > 1.0:
                clamped = min(max(rate, 0.0), 1.0)
                logger.warning(
                    "LANGFUSE_SAMPLE_RATE={} out of range [0.0, 1.0] — clamping to {}",
                    rate, clamped,
                )
                rate = clamped
    _sample_rate = rate
    return _sample_rate


def _should_sample() -> bool:
    """Per-request sampling decision. Avoids the RNG entirely at the edges so
    rate=1.0 (the default) stays deterministic and free."""
    rate = get_sample_rate()
    if rate >= 1.0:
        return True
    if rate <= 0.0:
        return False
    return random.random() < rate


def get_langfuse():
    """Lazily build the singleton Langfuse client. Returns None (no-op) when
    LANGFUSE_HOST/PUBLIC_KEY/SECRET_KEY are not all set, or if init fails.
    The langfuse package is imported only here, so an unconfigured gateway
    pays no Langfuse import cost on the request path."""
    global _client, _initialized
    if _initialized:
        return _client
    _initialized = True
    if not _config_present():
        return None
    try:
        from langfuse import Langfuse  # reads LANGFUSE_* from env
        # sample_rate=1.0 disables the SDK's own sampler: the SDK also reads
        # LANGFUSE_SAMPLE_RATE from env, which would double-apply the rate
        # (gateway gate × SDK TraceIdRatioBased ≈ rate²) and raise ValueError
        # at init on out-of-range values. Sampling happens exactly once, at
        # the gateway's record_generation gate (_should_sample).
        _client = Langfuse(sample_rate=1.0)
        logger.info(
            "Langfuse observability enabled (host={}, sample_rate={})",
            os.getenv("LANGFUSE_HOST"), get_sample_rate(),
        )
    except Exception as exc:  # never let init break the app
        logger.warning("Langfuse init failed, observability disabled: {}", exc)
        _client = None
    return _client


def flush_langfuse() -> None:
    """Flush pending events (call on app shutdown)."""
    if _client is not None:
        try:
            _client.flush()
        except Exception:
            pass


def reset_langfuse_cache() -> None:
    """Test helper — drop the cached client and sample rate so env changes
    take effect."""
    global _client, _initialized, _sample_rate
    _client = None
    _initialized = False
    _sample_rate = None


# The SDK drops a trace-level value that is not a string or is longer.
_TRACE_METADATA_MAX = 200


def trace_metadata(rec: GenerationRecord) -> dict[str, str]:
    """The model on the TRACE, beside its place on the generation.

    Langfuse's Users view (and the Tracing list) shows traces only: the
    generation's ``model`` and ``metadata.real_model`` are one click further
    down, so which model an account used could not be read there. Reference
    only: a report still groups by the generation's ``model``.
    """
    out: dict[str, str] = {}
    for key, value in (("model", rec.model_alias), ("real_model", rec.real_model)):
        if value:
            out[key] = str(value)[:_TRACE_METADATA_MAX]
    # A service account's own labels for the request, on the trace as well:
    # the Tracing list is filtered by trace metadata, and that is where
    # someone looks a request up by them.
    for key, value in (rec.request_tags or {}).items():
        out[f"tag_{key}"] = str(value)[:_TRACE_METADATA_MAX]
    return out


# What the trace keeps of a captured input and of a captured output: this
# many characters of text each, never a second copy of the payload.
TRACE_IO_PREVIEW_CHARS = 2000

# Parts whose text is the model's reasoning: the preview shows the answer.
_PREVIEW_SKIPPED_PARTS = frozenset({"thinking", "redacted_thinking", "reasoning"})
_PREVIEW_TEXT_PARTS = frozenset({"text", "input_text", "output_text"})


def _preview_cut(text: str) -> str:
    if len(text) <= TRACE_IO_PREVIEW_CHARS:
        return text
    return (
        f"{text[:TRACE_IO_PREVIEW_CHARS]}… "
        f"[{len(text) - TRACE_IO_PREVIEW_CHARS} more characters: in full on the generation]"
    )


def _preview_json(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def _preview_part(part: Any) -> str:
    """One content part (OpenAI's, Anthropic's or the Responses API's) as a
    line of text. What is not text is named, never copied: an image or a
    file is ``[image]``, not its base64."""
    if isinstance(part, str):
        return part
    if not isinstance(part, dict):
        return ""
    kind = part.get("type")
    if kind in _PREVIEW_SKIPPED_PARTS:
        return ""
    if kind in _PREVIEW_TEXT_PARTS or (kind is None and isinstance(part.get("text"), str)):
        text = part.get("text")
        return text if isinstance(text, str) else ""
    if kind == "tool_result":
        return f"[tool_result] {_preview_content(part.get('content'))}".rstrip()
    if kind == "function_call_output":
        return f"[tool_result] {_preview_json(part.get('output'))[:TRACE_IO_PREVIEW_CHARS]}".rstrip()
    if kind == "tool_use":
        return f"[tool_use {part.get('name')}] {_preview_json(part.get('input'))[:TRACE_IO_PREVIEW_CHARS]}"
    if kind == "function_call":
        return f"[tool_use {part.get('name')}] {_preview_json(part.get('arguments'))[:TRACE_IO_PREVIEW_CHARS]}"
    if kind == "message" or (kind is None and "content" in part):
        return _preview_content(part.get("content"))
    return f"[{kind}]" if isinstance(kind, str) and kind else ""


def _preview_content(content: Any) -> str:
    """A message's content as text: a string, or its parts one per line.
    Stops reading once there is more than the preview holds."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        content = [content]
    if not isinstance(content, list):
        return ""
    lines: list[str] = []
    size = 0
    for part in content:
        line = _preview_part(part)
        if not line:
            continue
        lines.append(line)
        size += len(line)
        if size > TRACE_IO_PREVIEW_CHARS:
            break
    return "\n".join(lines)


def trace_input_preview(payload: Any) -> str | None:
    """What the TRACE shows of a captured input: the newest user turn as
    text, cut at ``TRACE_IO_PREVIEW_CHARS``.

    The whole input (every message, the system prompt, the tool schemas) is
    on the generation and nowhere else. It used to be written on the trace as
    well, which stored every prompt twice; the Tracing list only needs to say
    what a request was about. Never raises (None then).
    """
    try:
        if payload is None:
            return None
        if isinstance(payload, str):
            return _preview_cut(payload)
        messages = payload.get("messages") if isinstance(payload, dict) else payload
        if isinstance(messages, list) and messages:
            for item in reversed(messages):
                if isinstance(item, dict) and item.get("role") == "user":
                    text = _preview_content(item.get("content"))
                    if text:
                        return _preview_cut(text)
            # No user turn with anything to show (a Responses input that ends
            # in a tool's output, say): the newest item.
            text = _preview_part(messages[-1])
            if text:
                return _preview_cut(text)
        return _preview_cut(_preview_json(payload))
    except Exception:
        return None


def trace_output_preview(payload: Any) -> str | None:
    """What the TRACE shows of a captured output: the answer's text, with a
    tool call as ``[tool_use <name>] <arguments>``, cut at
    ``TRACE_IO_PREVIEW_CHARS``. The whole output is on the generation. Never
    raises (None then)."""
    try:
        if payload is None:
            return None
        if isinstance(payload, str):
            return _preview_cut(payload)
        lines: list[str] = []
        if isinstance(payload, dict) and ("content" in payload or "tool_calls" in payload):
            text = _preview_content(payload.get("content"))
            if text:
                lines.append(text)
            for call in payload.get("tool_calls") or []:
                fn = (call.get("function") if isinstance(call, dict) else None) or {}
                lines.append(
                    f"[tool_use {fn.get('name')}] "
                    f"{_preview_json(fn.get('arguments'))[:TRACE_IO_PREVIEW_CHARS]}"
                )
        elif isinstance(payload, list):
            text = _preview_content(payload)
            if text:
                lines.append(text)
        if lines:
            return _preview_cut("\n".join(lines))
        # Nothing but reasoning, or a shape of its own (systemone's answers).
        return _preview_cut(_preview_json(payload))
    except Exception:
        return None


def record_generation(rec: GenerationRecord) -> None:
    """Fire-and-forget: emit one Langfuse generation for a completed request.

    No-op when Langfuse is unconfigured. When LANGFUSE_SAMPLE_RATE < 1.0 the
    request is recorded with that probability (uniform across success and
    error generations). NEVER raises into the request path — any
    SDK/serialisation error is logged and swallowed.
    """
    client = get_langfuse()
    if client is None:
        return
    if not _should_sample():
        return
    try:
        from langfuse import propagate_attributes

        client_label = classify_client(rec.user_agent, rec.endpoint, rec.x_app, rec.x_title)
        # What a report groups requests by is the path the client really
        # called: /chat/completions and /v1/chat/completions stay apart, and
        # a /v1/messages request served by Azure is /v1/messages, not the
        # /azure/v1/messages of the proxy that served it. That one is
        # `endpoint`, kept in the metadata (with the `backend:` tag beside
        # it). Only a path that matched a route gets this far, and none of
        # those routes has a parameter, so the set of names is the routes'.
        name = rec.request_path or rec.endpoint
        rec.guardrails = resolve_guardrails(rec.guardrails)
        # The client label goes out three times, because each place answers
        # a different question and none answers all of them:
        #   version (below)  the one a report groups by. The Metrics API
        #                    groups observations by a single-valued top-level
        #                    field only, and tokens, cost and latency are
        #                    measures of that view alone.
        #   score            counted per account (the score list carries the
        #                    trace's user); a score view only has a count.
        #   tag              a filter on the Tracing list. Grouping by tags
        #                    gives one row per whole tag set, not per tag.
        # Metadata can be filtered by but never grouped by, so the label is
        # not put there.
        tags = [f"backend:{rec.backend}", f"type:{rec.model_type}", f"client:{client_label}"]
        for direction, verdict in (rec.guardrails or {}).items():
            if verdict.get("status"):
                tags.append(f"guardrails_{direction}:{verdict['status']}")
        tags += [f"guardrails_group:{g}" for g, decided in guardrails_groups(rec.guardrails).items() if decided != "pass"]
        tags += [f"guardrails_category:{c}" for c in guardrails_categories(rec.guardrails)]

        metadata: dict[str, Any] = {
            "user_id": rec.user_id,
            "real_model": rec.real_model,
            "endpoint": rec.endpoint,
        }
        if rec.display_name:
            metadata["display_name"] = rec.display_name
        if rec.service_account:
            # An admin-given account name (validated when it was created),
            # not client text: safe as a tag.
            metadata["service_account"] = rec.service_account
            tags.append(f"service_account:{rec.service_account}")
        # The application's own labels: its text, so metadata only (which a
        # trace can be filtered by), never a tag, the version or a score.
        for key, value in (rec.request_tags or {}).items():
            metadata[f"tag_{key}"] = value
        if rec.user_agent:
            metadata["user_agent"] = rec.user_agent
        if rec.fallback_reason:
            metadata["fallback_reason"] = rec.fallback_reason
        if rec.latency_ms is not None:
            metadata["latency_ms"] = rec.latency_ms
        if rec.timing:
            metadata.update(rec.timing)
        if rec.req_shape:
            for k, v in rec.req_shape.items():
                metadata[f"req_{k}"] = v
        metadata.update(guardrails_metadata(rec.guardrails))

        # The span starts "now" (see the end_time comment below), so the
        # completion start is placed ttft after now: Langfuse's TTFT
        # (completion_start_time - start) is then exact.
        anchor_ns = time.time_ns()
        ttft_ms = (rec.timing or {}).get("ttft_ms")
        completion_start = None
        if ttft_ms is not None and rec.latency_ms is not None:
            completion_start = datetime.fromtimestamp(
                (anchor_ns + int(ttft_ms * 1_000_000)) / 1e9, tz=timezone.utc,
            )

        # user_id / session_id / tags / trace_name / trace metadata are
        # trace-level → propagate them to the generation span created within
        # this context.
        with propagate_attributes(
            user_id=rec.username,
            session_id=rec.session_id,
            tags=tags,
            trace_name=name,
            metadata=trace_metadata(rec),
        ):
            gen = client.start_observation(
                name=name,
                as_type="generation",
                model=rec.model_alias,
                # Nothing of the gateway is versioned per request, so the
                # generation's version field carries the client label.
                version=client_label,
                model_parameters=rec.model_parameters or None,
                usage_details=rec.usage,
                cost_details=rec.cost,
                metadata=metadata,
                level=(
                    "WARNING" if rec.blocked
                    else "ERROR" if rec.error
                    else "DEFAULT"
                ),
                status_message=rec.error,
                completion_start_time=completion_start,
                input=rec.input_payload,
                output=rec.output_payload,
            )
            # The Tracing list and a trace's top node show the TRACE's own
            # input / output, which the Langfuse server does not reliably
            # copy from the generation: write them explicitly (before end():
            # a finished span takes no attributes). A short text of each,
            # not the payload again: the content is stored once, on the
            # generation above. Its own try, so an SDK that drops this
            # legacy call still records the generation.
            if rec.input_payload is not None or rec.output_payload is not None:
                try:
                    gen.set_trace_io(
                        input=trace_input_preview(rec.input_payload),
                        output=trace_output_preview(rec.output_payload),
                    )
                except Exception as exc:
                    logger.warning("Langfuse trace input/output not set: {}", exc)
            # Stamp the span's duration with the real request latency so
            # Langfuse's "Latency" column is correct. `start_observation` stamps
            # the span start at "now" — but this seam runs AFTER the request
            # finished, and v4's public API can't backdate a span's start, so we
            # extend the END by the measured latency instead. The span DURATION
            # (end - start) is therefore exact; only its absolute timestamp is
            # the request-completion instant rather than the request-start
            # instant. The raw number is also kept in metadata["latency_ms"].
            if rec.latency_ms is not None:
                gen.end(end_time=anchor_ns + int(rec.latency_ms * 1_000_000))
            else:
                gen.end()
            if rec.blocked:
                # Nothing was generated: the per-response signals are noise.
                scores = [{"name": "client", "value": client_label, "data_type": "CATEGORICAL"}]
            else:
                scores = build_scores(
                    empty_turn=rec.empty_turn,
                    fallback_used=rec.fallback_reason is not None,
                    client=client_label,
                    output_tokens=rec.output_tokens,
                    is_error=rec.is_error,
                    timing=rec.timing,
                )
            scores += build_guardrails_scores(rec.guardrails)
            for s in scores:
                gen.score(name=s["name"], value=s["value"], data_type=s["data_type"])
    except Exception as exc:  # never break the proxy
        logger.warning("Langfuse record_generation failed: {}", exc)


@dataclass
class ToolReviewRecord:
    """One verdict of the auto mode review (``tool_review``), for Langfuse."""
    username: str
    endpoint: str                       # the review's route -> `name`
    tool: str
    decision: str                       # allow | ask | deny | none
    by: str                             # "model" or "gateway" (its own rules)
    mode: str                           # monitor | on
    latency_ms: float = 0.0
    model: str = ""                     # the reviewing model's alias, when it was asked
    problem: str = ""                   # why there is no decision
    rule: str = ""                      # the gateway's rule that asked, as its fixed text
    session_id: str | None = None       # the Claude Code session the hook ran in
    # Only with LANGFUSE_CAPTURE_IO on: a command can carry a password, and
    # the model's reason can quote the command.
    action: dict[str, str] | None = None
    reason: str | None = None


def record_tool_review(rec: ToolReviewRecord) -> None:
    """Fire-and-forget: one Langfuse observation for one reviewed action.

    A ``guardrail`` observation and not a generation, and without ``model``:
    the weekly report takes latency and error rate per model over every
    observation, and the review's short calls are not the model's traffic
    (its alias is in the metadata). No usage and no cost: a review is never
    billed. Sampled like a request; never raises.
    """
    client = get_langfuse()
    if client is None or not _should_sample():
        return
    try:
        from langfuse import propagate_attributes

        metadata: dict[str, Any] = {
            "tool": rec.tool, "decision": rec.decision, "decided_by": rec.by,
            "mode": rec.mode, "latency_ms": rec.latency_ms,
        }
        if rec.model:
            metadata["review_model"] = rec.model
        if rec.rule:
            metadata["rule"] = rec.rule
        if rec.problem:
            metadata["problem"] = rec.problem
        output = None
        if rec.reason is not None:
            output = {"decision": rec.decision, "reason": rec.reason}
        anchor_ns = time.time_ns()
        with propagate_attributes(
            user_id=rec.username,
            session_id=rec.session_id,
            tags=[f"tool_review:{rec.decision}", f"tool:{rec.tool}"],
            trace_name=rec.endpoint,
        ):
            span = client.start_observation(
                name=rec.endpoint,
                as_type="guardrail",
                metadata=metadata,
                level="WARNING" if rec.problem else "DEFAULT",
                status_message=rec.problem or None,
                input=rec.action,
                output=output,
            )
            if rec.action is not None or output is not None:
                # A short text for the Tracing list, as in ``record_generation``.
                try:
                    span.set_trace_io(
                        input=trace_input_preview("\n".join((rec.action or {}).values()) or None),
                        output=trace_output_preview(f"{rec.decision}: {rec.reason}" if rec.reason else rec.decision),
                    )
                except Exception as exc:
                    logger.warning("Langfuse trace input/output not set: {}", exc)
            span.end(end_time=anchor_ns + int(rec.latency_ms * 1_000_000))
            # Scores are what the Metrics API counts by: one number per decision.
            span.score(name="tool_review_decision", value=rec.decision, data_type="CATEGORICAL")
            if rec.rule:
                span.score(name="tool_review_rule", value=rec.rule, data_type="CATEGORICAL")
    except Exception as exc:  # never break the review
        logger.warning("Langfuse record_tool_review failed: {}", exc)
