"""Guardrails: a general LLM or VLM judges what is sent to a model and what the
model answers, against the policies the admin writes, in two groups set
separately and judged in one call: DLP (the data) and Conduct (the behaviour).

The judge is any model behind an OpenAI chat endpoint, never a model with a
fixed policy of its own: it is given the admin's instructions, the policy of
the scope and the content, and answers one JSON object that ``parse_reply``
reads::

    {"violation": true, "categories": ["credentials"], "reason": "..."}

**Four scopes** (``config.GUARDRAILS_SCOPES``): a direction and a destination.
In each, a group (``config.GUARDRAILS_GROUPS``) has its own mode, policy and
failure handling, and a category belongs to one group.

- ``input_cloud`` / ``input_local``: the newest turn of the request (the
  user's text, tool results and images, a tool result's included; images
  only when the judge is a VLM), judged before it is sent to Azure / AWS, or
  to an on-prem server.
- ``output_cloud`` / ``output_local``: the model's answer, text and tool
  calls, judged before the client receives it (or after, for a stream that is
  not held).

Contract (docs/architecture.md#guardrails-appservicesguardrailspy):

- Runs only when ``[guardrails]`` is enabled AND has a base URL AND a model, for the
  endpoints and accounts selected, and only for a scope whose mode is not
  ``off``. Everything ships off.
- ``monitor`` never refuses and never waits: the judge runs in the
  background, and what the policy would block is recorded as ``flag``.
  ``block`` waits for the verdict: a blocked input is a 400, a blocked answer
  is a 400 in place of the answer (the model's work is billed all the same).
- **Failure handling is the scope's own** (``on_failure``): when the judge
  gives no verdict (timeout, HTTP / connection error, a reply that does not
  parse), ``open`` serves the request unjudged and ``closed`` refuses it with
  a 503. Only ``block`` can refuse, so only ``block`` fails closed.
- A streamed answer under ``block`` follows the scope's ``stream``. ``live``
  judges it as it comes: every ``stream_every`` content chunks the judge is
  shown everything read so far (one call at a time), and a verdict that
  blocks cuts the stream there with the refusal as its error event; a tool
  call's last event and the stream's end wait for the verdict that covers
  them. What was sent before a cut stays sent. An answer cut while the model
  is still writing is closed at once, like a stream the client abandoned
  (not billed, with a Langfuse generation of Guardrails' own); one cut at its end
  is billed as usual. ``after`` delivers it and judges it at its end (nothing
  can be taken back, so a would-be block is a ``flag``). ``hold`` keeps the
  whole answer back until the judge has seen it, then releases it at once or
  sends the refusal as the stream's error event.
- The judge is asked for speed and for a reply that parses: unless
  ``thinking`` is on, its request carries ``chat_template_kwargs``'
  ``enable_thinking = false``; unless ``structured_output`` is off, the
  reply's JSON schema is sent as ``response_format``. A server that refuses
  either is asked again without it and remembered (``_ask``).
- Never billed, and no Langfuse trace of its own: the judge's call reaches
  none of ``_log_usage``, however many a stream judged as it comes takes.
- Every verdict lands on the request's own Langfuse generation (``guardrails_*``
  metadata, ``guardrails_input`` / ``guardrails_output`` scores and tags). The judged
  content is never logged; the judge's one-line reason is kept only while
  ``LANGFUSE_CAPTURE_IO`` is on (the content is in Langfuse then anyway).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.responses import StreamingResponse

from app.core.config import (
    GUARDRAILS_DEFAULT_MAX_IMAGES,
    GUARDRAILS_DEFAULT_STREAM_EVERY,
    GUARDRAILS_GROUPS,
    GUARDRAILS_SCOPES,
    get_guardrails_settings,
    normalize_guardrails,
)
from app.core.logger import logger
from app.core.server_state import get_judge_client
from app.models.schema import User
from app.services.observability import (
    GenerationRecord,
    capture_io_enabled,
    get_langfuse,
    get_request_meta,
    record_generation,
    request_latency_ms,
    set_guardrails_result,
)

CLOUD_BACKENDS = frozenset({"azure", "bedrock"})

# Verdict statuses. The first two are the judge's, the rest the gateway's own:
# skipped (nothing to judge), and the three ways of getting no verdict.
STATUS_CLEAN = "clean"
STATUS_VIOLATION = "violation"
STATUS_SKIPPED = "skipped"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"
STATUS_PARSE_ERROR = "parse_error"
STATUS_PENDING = "pending"
NOT_JUDGED = frozenset({STATUS_TIMEOUT, STATUS_ERROR, STATUS_PARSE_ERROR})

# A violation the judge files under no category the admin listed follows this
# rule: the policy text was broken, so it counts in full.
UNCATEGORIZED_RULE = "block"

_MAX_IMAGE_URL_CHARS = 7_000_000      # ~5 MB of image as a data URL
_MAX_OUTPUT_CHARS = 1_000_000         # of a streamed answer kept for the judge
_MAX_REASON = 120
_DETAIL_SNIPPET = 120
_HOLD_BEAT_S = 10.0                   # an SSE comment this often while a stream is held
_HOLD_BEAT = b": guardrails-hold\n\n"
_CUT_GRACE_S = 1.0                    # a stream cut at its end is read on this long, so that it is billed

# What the gateway says about each scope, ahead of the admin's own policy.
SCOPE_PREFACE: dict[str, str] = {
    "input_cloud": (
        "The content is what a user's client is about to send to a model hosted by an OUTSIDE cloud "
        "provider. Once sent, it has left the company."
    ),
    "input_local": (
        "The content is what a user's client is about to send to a model hosted on the company's OWN "
        "servers. It does not leave the company."
    ),
    "output_cloud": (
        "The content is the answer of a model hosted by an outside cloud provider: its text and the tool "
        "calls it asks the user's client to run. The client has not received it yet and may act on it."
    ),
    "output_local": (
        "The content is the answer of a model hosted on the company's own servers: its text and the tool "
        "calls it asks the user's client to run. The client has not received it yet and may act on it."
    ),
}

# What the gateway says about each group, ahead of the admin's own policy for
# it: one judge call carries every group that asks something in the scope.
GROUP_PREFACE: dict[str, str] = {
    "dlp": (
        "DLP (data protection). This policy is about the DATA: what the content holds, and where it "
        "would go."
    ),
    "conduct": (
        "Conduct (acceptable use). This policy is about the BEHAVIOUR: what is being asked for, or what "
        "the answer or a tool call it asks for would do. Unless the policy says otherwise, text a tool "
        "returned ([tool result]) is material the user's client read, not the user's own request."
    ),
}

# The reply the parser reads: the gateway's, never the admin's to edit.
REPLY_FORMAT = (
    "Reply with one JSON object and nothing else:\n"
    '{"violation": true or false, "categories": [the category names listed above that apply], '
    '"reason": "a few words, at most 12, that do not quote the content"}'
)


class JudgeParseError(ValueError):
    pass


@dataclass
class Content:
    """What the judge is shown: text, and for a VLM the images beside it."""
    text: str = ""
    images: list[str] = field(default_factory=list)
    # Images of the turn the judge is NOT shown: it is no VLM, the scope does
    # not read images, they are over the limit, or one cannot be sent.
    images_unjudged: int = 0

    def empty(self) -> bool:
        return not self.text.strip() and not self.images


@dataclass
class Verdict:
    scope: str
    status: str
    categories: list[str] = field(default_factory=list)
    action: str = "pass"            # pass | flag | block: the strictest of ``groups``
    # What each group that asked decides: {"dlp": "block", "conduct": "pass"}.
    groups: dict[str, str] = field(default_factory=dict)
    failed_closed: bool = False     # blocked because the judge gave no verdict
    latency_ms: float | None = None  # the judge's own time (a stream judged as it came: all its calls)
    # How long the request, or its answer, was held for this verdict: the
    # judge's time under "block", nothing under "monitor" (it runs alongside).
    waited_ms: float | None = None
    detail: str | None = None       # error type, skip reason, why a block became a flag
    reason: str | None = None       # the judge's own sentence
    tokens: int | None = None       # judge tokens (informational, never billed)
    images: int | None = None           # images the judge was shown
    images_unjudged: int | None = None  # images of the turn it was not shown
    checks: int | None = None           # judge calls, for a stream judged as it came
    # The start of a reply that could not be read, for the admin's own *Try a
    # text* only: it may repeat what was judged, so it is never in ``as_meta``.
    reply: str | None = None
    # The model thought before it answered (its server said so, or the reply
    # holds a thinking block): for *Try a text*, which says whether the
    # thinking switch reached the model.
    thought: bool = False

    def as_meta(self, settings: dict[str, Any]) -> dict[str, Any]:
        """The verdict as it goes to Langfuse. The judge's reason may repeat
        what it read, so it is kept only where the content already is."""
        scope = settings.get(self.scope) or {}
        meta = {
            "scope": self.scope,
            "status": self.status,
            "action": self.action,
            "categories": list(self.categories),
            "latency_ms": self.latency_ms,
            "detail": self.detail,
            "tokens": self.tokens,
            "model": settings.get("model"),
            "mode": scope.get("mode"),
            "on_failure": scope.get("on_failure"),
        }
        if self.groups:
            meta["groups"] = dict(self.groups)
        for key in ("images", "images_unjudged", "checks"):
            if getattr(self, key):
                meta[key] = getattr(self, key)
        if self.waited_ms is not None:
            meta["waited_ms"] = self.waited_ms
        if self.reason and capture_io_enabled():
            meta["reason"] = self.reason
        return meta


# ---------------------------------------------------------------------------
# Policy: what a scope judges, and what a verdict does
# ---------------------------------------------------------------------------

def scope_of(direction: str, backend: str) -> str:
    return f"{direction}_{'cloud' if backend in CLOUD_BACKENDS else 'local'}"


def asking_groups(settings: dict[str, Any], scope: str) -> list[str]:
    """The groups that ask the judge something in the scope (a mode other
    than ``off``, and a policy text or a category of their own), in the
    order of ``GUARDRAILS_GROUPS``."""
    return list((settings.get(scope) or {}).get("groups") or ())


def listed_categories(settings: dict[str, Any], scope: str, group: str | None = None) -> dict[str, str]:
    """``{name: description}`` of the categories this scope judges: its rule
    is not ``ignore`` and its group asks here. ``group``: that group's only."""
    groups = asking_groups(settings, scope) if group is None else [group]
    return {
        name: info.get("description", "")
        for name, info in (settings.get("categories") or {}).items()
        if info.get(scope, "ignore") != "ignore" and info.get("group") in groups
    }


def judges(settings: dict[str, Any], scope: str) -> bool:
    """Whether the scope has anything to ask the judge: a group that is not
    ``off`` there and has a policy text or a category to look for."""
    return bool(asking_groups(settings, scope))


def applies(settings: dict[str, Any], user: User, kind: str) -> bool:
    """Whether Guardrails looks at this account's requests on this endpoint kind."""
    if not settings.get("active"):
        return False
    if kind not in settings.get("endpoints", ()):
        return False
    if user.username in settings.get("exempt_users", ()):
        return False
    scope = settings.get("apply_to", "all")
    # "apps" is the stored spelling of "service accounts only".
    is_service = bool(getattr(user, "is_service_account", False))
    if scope == "apps" and not is_service:
        return False
    if scope == "users" and is_service:
        return False
    return True


_ACTION_RANK = {"pass": 0, "flag": 1, "block": 2}


def decide_groups(settings: dict[str, Any], scope: str, violation: bool, categories: list[str]) -> dict[str, str]:
    """``pass`` / ``flag`` / ``block`` for the judge's answer, per group that
    asks in the scope.

    A reported category counts for its own group only, and there the
    strictest rule wins (block > flag > ignore). A violation under no listed
    category cannot be told apart, so it follows ``UNCATEGORIZED_RULE`` for
    every group asking. ``block`` only refuses when that group's mode here is
    ``block``; under ``monitor`` it is recorded as ``flag``.
    """
    asking = asking_groups(settings, scope)
    out = {group: "pass" for group in asking}
    if not violation:
        return out
    known = settings.get("categories") or {}
    named = [c for c in categories if c in known]
    for group in asking:
        if named:
            rules = [known[c].get(scope, "ignore") for c in named if known[c].get("group") == group]
        else:
            rules = [UNCATEGORIZED_RULE]
        if "block" in rules:
            out[group] = "block" if settings[group][scope]["mode"] == "block" else "flag"
        elif "flag" in rules:
            out[group] = "flag"
    return out


def strictest(actions) -> str:
    return max(actions, key=lambda a: _ACTION_RANK.get(a, 0), default="pass")


def decide(settings: dict[str, Any], scope: str, violation: bool, categories: list[str]) -> str:
    """What the scope does with the judge's answer: the strictest of what its
    groups decide (``decide_groups``)."""
    return strictest(decide_groups(settings, scope, violation, categories).values())


def on_no_verdict(settings: dict[str, Any], verdict: Verdict) -> Verdict:
    """Apply the failure handling to a verdict the judge did not give: a
    group in ``block`` + ``closed`` in the scope refuses, otherwise the
    request passes. One call serves every group, so one group failing closed
    is enough."""
    if verdict.status not in NOT_JUDGED:
        return verdict
    closed = [
        group for group in asking_groups(settings, verdict.scope)
        if settings[group][verdict.scope]["mode"] == "block" and settings[group][verdict.scope]["on_failure"] == "closed"
    ]
    if closed:
        verdict.action = "block"
        verdict.failed_closed = True
        verdict.groups = {group: "block" for group in closed}
    return verdict


# ---------------------------------------------------------------------------
# The judge's prompt and reply
# ---------------------------------------------------------------------------

def build_prompt(settings: dict[str, Any], scope: str) -> str:
    """The judge's system prompt for a scope: the admin's instructions, what
    the scope is, then each group that asks here (what the group is about,
    the admin's policy for it, its categories), and the reply format."""
    parts = [str(settings.get("instructions") or "").strip(), SCOPE_PREFACE[scope]]
    groups = asking_groups(settings, scope)
    if len(groups) > 1:
        parts.append(f"{len(groups)} policies apply to this content. It is a violation when it breaks any one of them.")
    for group in groups:
        section = ["Policy: " + GROUP_PREFACE[group]]
        policy = str(settings[group][scope].get("policy") or "").strip()
        if policy:
            section.append(policy)
        categories = listed_categories(settings, scope, group)
        if categories:
            section.append("Its categories of violation:\n" + "\n".join(
                f"- {name}: {description}" if description else f"- {name}" for name, description in categories.items()
            ))
        parts.append("\n".join(section))
    if not listed_categories(settings, scope):
        parts.append("Categories of violation: none are listed; report an empty list.")
    parts.append(REPLY_FORMAT)
    return "\n\n".join(p for p in parts if p)


_PROTECTED_REQUEST_KEYS = frozenset({"model", "messages", "stream"})


def reply_schema(settings: dict[str, Any], scope: str) -> dict[str, Any]:
    """``REPLY_FORMAT`` as the ``response_format`` of the judge's request
    (structured output): the judge's server then produces only a reply
    ``parse_reply`` reads, with no category but the ones this scope asks
    about."""
    names = list(listed_categories(settings, scope))
    return {"type": "json_schema", "json_schema": {"name": "guardrails_verdict", "strict": True, "schema": {
        "type": "object",
        "properties": {
            "violation": {"type": "boolean"},
            "categories": {"type": "array", "items": {"type": "string", "enum": names} if names else {"type": "string"}},
            "reason": {"type": "string"},
        },
        "required": ["violation", "categories", "reason"],
        "additionalProperties": False,
    }}}


# The fields the gateway adds to the judge's request by itself: the ones a
# judge's server may refuse, and is then asked without (``_ask``).
OWN_FIELDS: tuple[str, ...] = ("response_format", "chat_template_kwargs")


def own_fields(settings: dict[str, Any], scope: str) -> dict[str, Any]:
    """What the two switches add to the judge's request: the reply's schema
    (``structured_output``, on unless switched off) and, unless ``thinking``
    is on, the chat template's ``enable_thinking = false``. A field the admin
    set in ``request_extra`` is theirs: the gateway does not add its own."""
    extra = settings.get("request_extra") or {}
    own: dict[str, Any] = {}
    if settings.get("structured_output", True) and "response_format" not in extra:
        own["response_format"] = reply_schema(settings, scope)
    if not settings.get("thinking"):
        kwargs = extra.get("chat_template_kwargs")
        kwargs = kwargs if isinstance(kwargs, dict) else {}
        if "enable_thinking" not in kwargs:
            own["chat_template_kwargs"] = {**kwargs, "enable_thinking": False}
    return own


def build_request(
    settings: dict[str, Any], scope: str, content: Content, without: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """The judge's request. ``without``: the gateway's own fields
    (``OWN_FIELDS``) to leave out, for a judge whose server refused them."""
    text = (
        "Content to review, between the markers:\n<<<CONTENT\n" + content.text + "\nCONTENT>>>"
        + ("\nThe attached images are part of the content." if content.images else "")
    )
    user_content: Any = text
    if content.images:
        user_content = [{"type": "text", "text": text}] + [
            {"type": "image_url", "image_url": {"url": url}} for url in content.images
        ]
    body: dict[str, Any] = {
        "max_tokens": int(settings.get("max_tokens") or 512),
        "temperature": 0,
    }
    for key, value in (settings.get("request_extra") or {}).items():
        if key not in _PROTECTED_REQUEST_KEYS:
            body[key] = value
    for key, value in own_fields(settings, scope).items():
        if key not in without:
            body[key] = value
    body.update(
        model=settings["model"],
        messages=[
            {"role": "system", "content": build_prompt(settings, scope)},
            {"role": "user", "content": user_content},
        ],
        stream=False,
    )
    return body


_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
# The start of the reply the judge is asked for, up to the end of its
# categories: enough of a verdict when the rest (the reason) was cut off.
_VERDICT_START_RE = re.compile(
    r'\{\s*"violation"\s*:\s*(true|false)\s*,\s*"categories"\s*:\s*(\[[^\[\]{}]*\])', re.IGNORECASE,
)
_TRUE = frozenset({"true", "yes", "1"})
_FALSE = frozenset({"false", "no", "0"})


def _first_object(text: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    start = text.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(text, start)
        except ValueError:
            value = None
        if isinstance(value, dict) and "violation" in value:
            return value
        start = text.find("{", start + 1)
    raise JudgeParseError("no JSON object with 'violation'")


def _verdict_start(text: str) -> dict[str, Any] | None:
    """The verdict of a reply whose object never closes (cut at
    ``max_tokens``, or a reason that broke the JSON): read only when the
    reply starts the object as asked, with ``violation`` and then a whole
    ``categories`` list. Nothing is read out of prose: anything else is None."""
    match = _VERDICT_START_RE.search(text)
    if match is None or text[:match.start()].strip().strip("`").strip().lower() not in ("", "json"):
        return None
    try:
        categories = json.loads(match.group(2))
    except ValueError:
        return None
    return {"violation": match.group(1).lower() == "true", "categories": categories}


def parse_reply(content: Any) -> tuple[bool, list[str], str]:
    """``(violation, categories, reason)`` from the judge's reply. Tolerates
    a thinking block, a code fence and words around the object, and an object
    cut off after its categories (``_verdict_start``); raises
    ``JudgeParseError`` when there is no object that says ``violation``. A
    verdict is never guessed from prose."""
    if isinstance(content, list):  # content parts
        content = "".join(
            str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "output_text")
        )
    if not isinstance(content, str):
        raise JudgeParseError("reply content is not text")
    text = _THINK_RE.sub("", content)
    try:
        data = _first_object(text)
    except JudgeParseError:
        data = _verdict_start(text)
        if data is None:
            raise
    raw = data.get("violation")
    if isinstance(raw, bool):
        violation = raw
    elif isinstance(raw, str) and raw.strip().lower() in _TRUE | _FALSE:
        violation = raw.strip().lower() in _TRUE
    else:
        raise JudgeParseError("'violation' is not true or false")
    cats = data.get("categories")
    if isinstance(cats, str):
        cats = cats.split(",")
    categories: list[str] = []
    for item in cats if isinstance(cats, list) else []:
        name = str(item).strip().lower()[:40]
        if name and name != "none" and name not in categories:
            categories.append(name)
    reason = data.get("reason")
    return violation, categories, (str(reason).strip()[:_MAX_REASON] if isinstance(reason, str) else "")


# ---------------------------------------------------------------------------
# What gets judged: the request's newest turn
# ---------------------------------------------------------------------------

def clip(text: str, max_chars: int) -> str:
    """Keep the head and the tail of an over-long text (what matters can sit
    at either end)."""
    if len(text) <= max_chars:
        return text
    head = max_chars // 2
    tail = max_chars - head
    return text[:head] + "\n...\n" + text[-tail:]


class _Collector:
    """The parts of a turn the scope asked for, in the order they came."""

    def __init__(self, parts: Any, vision: bool, max_images: int = GUARDRAILS_DEFAULT_MAX_IMAGES):
        self.parts = set(parts or ())
        self.vision = vision
        self.max_images = max(1, int(max_images))
        self.chunks: list[str] = []
        self.images: list[str] = []
        self.images_seen = 0

    def user(self, text: Any) -> None:
        if "user_text" in self.parts and isinstance(text, str) and text.strip():
            self.chunks.append("[user]\n" + text)

    def tool(self, text: Any) -> None:
        if "tool_results" in self.parts and isinstance(text, str) and text.strip():
            self.chunks.append("[tool result]\n" + text)

    def image(self, url: Any) -> None:
        # Every image of the turn counts, shown to the judge or not: what
        # passes unjudged is recorded with the verdict.
        self.images_seen += 1
        if "images" in self.parts and self.vision and isinstance(url, str) and url \
                and len(url) <= _MAX_IMAGE_URL_CHARS:
            self.images.append(url)

    def content(self) -> Content:
        shown = self.images[-self.max_images:]
        return Content("\n\n".join(self.chunks), shown, self.images_seen - len(shown))


def _image_url(part: dict[str, Any]) -> str | None:
    """The URL (or data URL) of an image part, in any of the three shapes."""
    ptype = part.get("type")
    if ptype in ("image_url", "input_image"):
        url = part.get("image_url")
        return url.get("url") if isinstance(url, dict) else url if isinstance(url, str) else None
    if ptype == "image":
        source = part.get("source")
        if not isinstance(source, dict):
            return None
        if source.get("type") == "url":
            return source.get("url")
        if source.get("type") == "base64" and isinstance(source.get("data"), str):
            return f"data:{source.get('media_type') or 'image/png'};base64,{source['data']}"
    return None


def _walk(content: Any, text: Callable[[Any], None], col: _Collector) -> None:
    """Hand a message's content (a string or parts) to ``text`` and ``col``."""
    if isinstance(content, str):
        text(content)
        return
    if not isinstance(content, list):
        return
    for part in content:
        if isinstance(part, str):
            text(part)
            continue
        if not isinstance(part, dict):
            continue
        ptype = part.get("type")
        if ptype in ("text", "input_text", "output_text"):
            text(part.get("text"))
        elif ptype in ("image_url", "input_image", "image"):
            col.image(_image_url(part))
        elif ptype == "tool_result":        # Anthropic: inside a user message
            _walk(part.get("content"), col.tool, col)
        elif ptype == "document":           # Anthropic: only a text document is read
            source = part.get("source")
            if isinstance(source, dict) and source.get("type") == "text":
                text(source.get("data"))


def _newest_turn(items: list[Any], is_answer: Callable[[dict], bool]) -> list[dict]:
    """The trailing items that came after the model's last answer: what this
    request adds to the conversation. Earlier turns were judged when new."""
    turn: list[dict] = []
    for item in reversed(items):
        if not isinstance(item, dict):
            continue
        if is_answer(item):
            break
        turn.append(item)
    turn.reverse()
    return turn


def _responses_answer(item: dict) -> bool:
    itype = str(item.get("type") or "")
    return item.get("role") == "assistant" or itype == "reasoning" or itype.endswith("_call")


def extract_input(
    body: Any, kind: str, parts: Any, vision: bool, max_images: int = GUARDRAILS_DEFAULT_MAX_IMAGES,
) -> Content:
    """The request's newest turn as the judge sees it: the user's text, tool
    results and images, those inside a tool result included (each only when
    the scope's ``parts`` names it, images only for a VLM and at most
    ``max_images``, the newest). System prompts and earlier turns are never
    sent. ``images_unjudged`` counts the turn's images the judge is not shown."""
    col = _Collector(parts, vision, max_images)
    if not isinstance(body, dict):
        return col.content()
    if kind == "responses":
        items = body.get("input")
        if isinstance(items, str):
            col.user(items)
            return col.content()
        for item in _newest_turn(items if isinstance(items, list) else [], _responses_answer):
            if item.get("type") == "function_call_output":
                _walk(item.get("output"), col.tool, col)
            elif item.get("role") == "user" and item.get("type") in (None, "message"):
                _walk(item.get("content"), col.user, col)
        return col.content()
    messages = body.get("messages")
    for msg in _newest_turn(messages if isinstance(messages, list) else [], lambda m: m.get("role") == "assistant"):
        role = msg.get("role")
        if role == "user":
            _walk(msg.get("content"), col.user, col)
        elif role in ("tool", "function"):
            _walk(msg.get("content"), col.tool, col)
    return col.content()


# ---------------------------------------------------------------------------
# What gets judged: the model's answer (text and tool calls)
# ---------------------------------------------------------------------------

def _render_output(texts: list[str], tools: list[tuple[str, str]]) -> str:
    chunks = []
    text = "".join(texts).strip()
    if text:
        chunks.append("[assistant]\n" + text)
    for name, arguments in tools:
        chunks.append(f"[tool call: {name or '?'}]\n{arguments}")
    return "\n\n".join(chunks)


def _arguments(value: Any) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return str(value)


def extract_output(data: Any, kind: str) -> str:
    """A non-streamed answer's text and tool calls, in the endpoint's own
    shape. Reasoning is not part of the answer and is left out."""
    texts: list[str] = []
    tools: list[tuple[str, str]] = []
    if not isinstance(data, dict):
        return ""
    if kind == "messages":
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
            elif block.get("type") in ("tool_use", "server_tool_use"):
                tools.append((str(block.get("name") or ""), _arguments(block.get("input"))))
    elif kind == "responses":
        for item in data.get("output") or []:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "message":
                for part in item.get("content") or []:
                    if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                        texts.append(str(part.get("text") or ""))
            elif item.get("type") == "function_call":
                tools.append((str(item.get("name") or ""), _arguments(item.get("arguments"))))
    else:
        message = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            texts += [str(p.get("text") or "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        for call in message.get("tool_calls") or []:
            fn = (call or {}).get("function") or {}
            tools.append((str(fn.get("name") or ""), _arguments(fn.get("arguments"))))
    return _render_output(texts, tools)


class StreamOutput:
    """Reads a streamed answer as the client receives it (SSE in the
    endpoint's own shape, whichever backend served it) and keeps its text and
    tool calls for the judge. Never raises; what it cannot read it skips."""

    def __init__(self, kind: str):
        self.kind = kind
        self._buf = ""
        self._texts: list[str] = []
        self._chars = 0
        self._tools: dict[Any, list[str]] = {}   # key → [name, arguments]
        # For a stream judged as it comes (``_relay_live``):
        self.marks = 0        # content chunks read: text and tool-call deltas
        self.chars = 0        # their length
        self.gate = False     # the event just read completes a tool call or ends the answer
        self.ended = False    # the answer's end has been read

    def feed(self, chunk: Any) -> None:
        try:
            if isinstance(chunk, (bytes, bytearray)):
                chunk = bytes(chunk).decode("utf-8", errors="replace")
            self._buf += str(chunk)
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                line = line.strip()
                if line == "data: [DONE]":
                    self.gate = self.ended = True
                elif line.startswith("data:"):
                    self._event(line[5:].strip())
        except Exception:
            pass

    def _text(self, value: Any) -> None:
        if isinstance(value, str) and value and self._chars < _MAX_OUTPUT_CHARS:
            self._texts.append(value)
            self._chars += len(value)
            self.marks += 1
            self.chars += len(value)

    def _tool(self, key: Any, name: Any = None, arguments: Any = None, replace: bool = False) -> None:
        entry = self._tools.setdefault(key, ["", ""])
        before = (entry[0], entry[1])
        if isinstance(name, str) and name:
            entry[0] = name
        if isinstance(arguments, str) and arguments:
            if replace:
                entry[1] = arguments
            elif len(entry[1]) < _MAX_OUTPUT_CHARS:
                entry[1] += arguments
        if (entry[0], entry[1]) != before:
            self.marks += 1
            self.chars += max(0, len(entry[1]) - len(before[1]))

    def _ends(self, ended: bool = True) -> None:
        """The event completes a tool call (the client may run it from here
        on) or, with ``ended``, the answer: it waits for its verdict."""
        self.gate = True
        self.ended = self.ended or ended

    def _event(self, payload: str) -> None:
        if not payload.startswith("{"):
            return
        event = json.loads(payload)
        if not isinstance(event, dict):
            return
        if self.kind == "messages":
            etype = event.get("type")
            if etype == "content_block_start":
                block = event.get("content_block") or {}
                if block.get("type") == "text":
                    self._text(block.get("text"))
                elif block.get("type") in ("tool_use", "server_tool_use"):
                    self._tool(event.get("index"), name=block.get("name"))
            elif etype == "content_block_delta":
                delta = event.get("delta") or {}
                if delta.get("type") == "text_delta":
                    self._text(delta.get("text"))
                elif delta.get("type") == "input_json_delta":
                    self._tool(event.get("index"), arguments=delta.get("partial_json"))
            elif etype == "content_block_stop":
                if event.get("index") in self._tools:
                    self._ends(ended=False)
            elif etype in ("message_delta", "message_stop"):
                self._ends()
        elif self.kind == "responses":
            etype = event.get("type")
            if etype == "response.output_text.delta":
                self._text(event.get("delta"))
            elif etype in ("response.output_item.added", "response.output_item.done"):
                item = event.get("item") or {}
                if item.get("type") == "function_call":
                    self._tool(
                        event.get("output_index"), name=item.get("name"),
                        arguments=item.get("arguments"), replace=True,
                    )
            elif etype == "response.function_call_arguments.delta":
                self._tool(event.get("output_index"), arguments=event.get("delta"))
            if etype in ("response.function_call_arguments.done", "response.output_item.done"):
                if event.get("output_index") in self._tools:
                    self._ends(ended=False)
            elif etype in ("response.completed", "response.incomplete", "response.failed"):
                self._ends()
        else:
            choice = (event.get("choices") or [{}])[0] or {}
            delta = choice.get("delta") or {}
            self._text(delta.get("content"))
            for call in delta.get("tool_calls") or []:
                fn = (call or {}).get("function") or {}
                self._tool(call.get("index", 0), name=fn.get("name"), arguments=fn.get("arguments"))
            if choice.get("finish_reason"):
                self._ends()

    def text(self) -> str:
        return _render_output(self._texts, [(name, arguments) for name, arguments in self._tools.values()])


# ---------------------------------------------------------------------------
# The judge call
# ---------------------------------------------------------------------------

# For the admin's Status tab (``last_call``): how this worker's last call to
# the judge went, as (time.monotonic(), status, a detail that is safe to
# show). Replaced as a whole; nothing of the judged content.
_last_call: tuple[float, str, str] | None = None


async def evaluate(settings: dict[str, Any], scope: str, content: Content, heard: list[str] | None = None) -> Verdict:
    """Ask the judge about ``content`` under ``scope``. Never raises: a
    timeout, an HTTP failure or an unparsable reply comes back as a verdict
    the scope's failure handling has been applied to. ``heard``: see
    ``_ask`` (*Try a text* only)."""
    global _last_call
    try:
        verdict = await _evaluate(settings, scope, content, heard)
    except Exception as exc:
        verdict = Verdict(scope, STATUS_ERROR, detail=type(exc).__name__)
    verdict = on_no_verdict(settings, verdict)
    try:
        detail = verdict.detail if verdict.status in NOT_JUDGED else ""
        _last_call = (time.monotonic(), verdict.status, str(detail or "")[:80])
    except Exception:
        pass
    return verdict


def last_call() -> dict[str, Any]:
    """How this worker's last call to the judge went, for the admin page:
    ``s_ago`` (None: none yet), ``judged``, ``status`` and ``detail`` (the
    exception's type or ``HTTP <status>``). Never raises."""
    last = _last_call
    if last is None:
        return {"s_ago": None, "judged": False, "status": "", "detail": ""}
    return {"s_ago": max(0.0, time.monotonic() - last[0]), "judged": last[1] not in NOT_JUDGED,
            "status": last[1], "detail": last[2]}


# Per worker, by judge (base URL, model): the gateway's own fields its server
# refused, which are no longer sent to it, and the ones it has answered,
# after which a 400 is never put down to them.
_refused_fields: dict[tuple[str, str], frozenset[str]] = {}
_proven_fields: set[tuple[str, str, str]] = set()
_NOT_UNDERSTOOD = (400, 422)


def reset() -> None:
    """Forget what each judge's server accepted and refused (tests; a judge
    replaced under the same URL and model name is asked afresh at restart)."""
    _refused_fields.clear()
    _proven_fields.clear()


def refused_fields(settings: dict[str, Any]) -> list[str]:
    """The gateway's own request fields this worker has stopped sending to
    the settings' judge, because its server refused them."""
    return sorted(_refused_fields.get((settings["base_url"], settings["model"]), ()))


_SERVER_SAID_MAX = 240
_SERVER_SAID_KEPT = 3


def _hear(heard: list[str] | None, resp: httpx.Response, sent: list[str]) -> None:
    """Note what the judge's server answered when it refused a request, for
    the admin's own *Try a text* (``heard`` is None everywhere else: the
    text may repeat the request, so the request path never keeps it). Its
    own message when the body has one, in one line, and each message once."""
    if heard is None or len(heard) >= _SERVER_SAID_KEPT:
        return
    try:
        body: Any = resp.json()
        error = body.get("error", body) if isinstance(body, dict) else body
        said = (error.get("message") or error.get("detail") or error) if isinstance(error, dict) else error
        text = said if isinstance(said, str) else json.dumps(said, ensure_ascii=False, default=str)
    except Exception:
        text = resp.text or ""
    text = " ".join(str(text).split())[:_SERVER_SAID_MAX]
    if not text or any(text in line for line in heard):
        return
    fields = f" with {', '.join(sent)}" if sent else ""
    heard.append(f"HTTP {resp.status_code}{fields}: {text}")


async def _ask(
    settings: dict[str, Any], scope: str, content: Content, timeout_s: float, heard: list[str] | None = None,
) -> httpx.Response:
    """Post the judge's request. A server that does not know a field the
    gateway added by itself (``own_fields``) answers 400 / 422: it is asked
    again without one of them, each in turn, and only then without several,
    so that the fewest are given up (a server that refuses the thinking
    switch keeps the reply's schema). What made it answer is remembered, so
    that a default of the gateway's never costs a judge that would answer
    without it. A field the server has answered before is never given up:
    its 400 is about something else.

    ``heard`` (a list, from *Try a text* only): the server is asked afresh,
    with every field of the gateway's own whatever was remembered, so that
    what it says about each is heard again and a server that takes them now
    is sent them again; each refusal's own words are appended to it."""
    headers = {"Content-Type": "application/json"}
    if settings.get("api_key"):
        headers["Authorization"] = f"Bearer {settings['api_key']}"
    judge = (settings["base_url"], settings["model"])

    async def post(without: frozenset[str]) -> httpx.Response:
        return await get_judge_client().post(
            f"{settings['base_url']}/chat/completions",
            json=build_request(settings, scope, content, without),
            headers=headers,
            timeout=timeout_s,
        )

    afresh = heard is not None
    without = frozenset() if afresh else _refused_fields.get(judge, frozenset())
    sent = [name for name in OWN_FIELDS if name in own_fields(settings, scope) and name not in without]
    resp = await post(without)
    if resp.status_code == 200:
        _proven_fields.update((*judge, name) for name in sent)
        if afresh:
            _refused_fields.pop(judge, None)
        return resp
    _hear(heard, resp, sent)
    if resp.status_code not in _NOT_UNDERSTOOD:
        return resp
    doubted = [name for name in sent if (*judge, name) not in _proven_fields]
    for size in range(1, len(doubted) + 1):
        for given_up in itertools.combinations(doubted, size):
            trial = without | frozenset(given_up)
            retry = await post(trial)
            if retry.status_code == 200:
                _refused_fields[judge] = trial
                _proven_fields.update((*judge, name) for name in sent if name not in trial)
                logger.warning(
                    "Guardrails judge's server refused a request field of the gateway's own, asked without it from now on"
                    " | model={} without={}", settings["model"], ",".join(sorted(trial)),
                )
                return retry
            _hear(heard, retry, [name for name in sent if name not in trial])
            if retry.status_code not in _NOT_UNDERSTOOD:
                return retry
    return resp


async def _evaluate(settings: dict[str, Any], scope: str, content: Content, heard: list[str] | None = None) -> Verdict:
    timeout_s = float(settings["timeout_s"])
    t0 = time.monotonic()

    def elapsed() -> float:
        return round((time.monotonic() - t0) * 1000.0, 1)

    try:
        resp = await asyncio.wait_for(_ask(settings, scope, content, timeout_s, heard), timeout=timeout_s)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return Verdict(scope, STATUS_TIMEOUT, latency_ms=elapsed(), detail=f"no verdict within {timeout_s:g}s")
    except Exception as exc:
        return Verdict(scope, STATUS_ERROR, latency_ms=elapsed(), detail=type(exc).__name__)
    latency = elapsed()
    if resp.status_code != 200:
        return Verdict(scope, STATUS_ERROR, latency_ms=latency, detail=f"HTTP {resp.status_code}")
    reply: Any = None
    tokens = None
    cut_short = False
    thought = False
    try:
        data = resp.json()
        usage = data.get("usage") or {}
        if isinstance(usage.get("total_tokens"), int):
            tokens = usage["total_tokens"]
        choice = data["choices"][0]
        cut_short = choice.get("finish_reason") == "length"
        message = choice["message"]
        reply = message["content"]
        # The server kept the model's thinking apart from its answer.
        thought = bool(message.get("reasoning_content") or message.get("reasoning"))
        thought = thought or (isinstance(reply, str) and "<think>" in reply.lower())
        violation, categories, reason = parse_reply(reply)
    except Exception as exc:
        return Verdict(
            scope, STATUS_PARSE_ERROR, latency_ms=latency, tokens=tokens,
            detail=_unread_because(settings, reply, cut_short, exc, thought),
            reply=reply[:_DETAIL_SNIPPET] if isinstance(reply, str) and reply.strip() else None,
            thought=thought,
        )
    known = settings.get("categories") or {}
    categories = [c for c in categories if c in known]
    groups = decide_groups(settings, scope, violation, categories)
    return Verdict(
        scope, STATUS_VIOLATION if violation else STATUS_CLEAN,
        categories=categories if violation else [],
        action=strictest(groups.values()), groups=groups,
        latency_ms=latency, tokens=tokens, reason=reason or None,
        detail="the reply was cut at max_tokens, after its verdict" if cut_short else None,
        thought=thought,
    )


def _still_thinking(reply: Any, thought: bool) -> bool:
    """Whether a reply that was cut short had not begun its answer: the
    server reported thinking and no answer, or the answer's text is a
    thinking block that never closed."""
    if not isinstance(reply, str) or not reply.strip():
        return thought
    lowered = reply.lower()
    return "<think>" in lowered and "</think>" not in lowered


def _unread_because(settings: dict[str, Any], reply: Any, cut_short: bool, exc: Exception, thought: bool = False) -> str:
    """Why a reply gave no verdict, in words that are safe anywhere: the cause,
    never a piece of the reply (which may repeat what was judged)."""
    if cut_short and _still_thinking(reply, thought):
        # Not the same advice as a long answer: the tokens went to thinking.
        return (
            f"the reply was cut at max_tokens ({settings.get('max_tokens')}) while the model was still thinking: "
            "turn its thinking off, or raise Judge max tokens"
        )
    if cut_short:
        return f"the reply was cut at max_tokens ({settings.get('max_tokens')}) before its verdict"
    if not isinstance(exc, JudgeParseError):
        return f"not a chat completion ({type(exc).__name__})"
    if reply is None or (isinstance(reply, str) and not reply.strip()):
        return "the reply was empty"
    return str(exc)


# ---------------------------------------------------------------------------
# Verdicts that are not in yet
# ---------------------------------------------------------------------------

class Pending:
    """A verdict still being worked out: a monitor-mode call running in the
    background, or an answer that has not been judged yet.

    Stashed in the request meta in place of the verdict dict. Nothing ever
    waits on it: the billing seam defers the request's Langfuse generation
    with ``add_done_callback`` until it settles (every path below settles it,
    the judge's call being bounded by ``timeout_s``), and a synchronous
    reader that finds it unsettled records ``pending``.
    """

    def __init__(self, settings: dict[str, Any], scope: str):
        self._future: concurrent.futures.Future = concurrent.futures.Future()
        self._settings = settings
        self._scope = scope

    def set(self, meta: dict[str, Any]) -> None:
        if not self._future.done():
            self._future.set_result(meta)

    def skip(self, detail: str) -> None:
        self.set(Verdict(self._scope, STATUS_SKIPPED, detail=detail).as_meta(self._settings))

    def done(self) -> bool:
        return self._future.done()

    def add_done_callback(self, fn) -> None:
        """``fn(verdict_dict)`` once the verdict is in (now, if it is)."""
        self._future.add_done_callback(lambda f: fn(f.result()))

    def resolve(self) -> dict[str, Any]:
        if self._future.done():
            return self._future.result()
        return Verdict(
            self._scope, STATUS_PENDING, detail="request ended before the verdict",
        ).as_meta(self._settings)


# Strong references to the running background judgements: the event loop only
# keeps weak ones, and a collected task would never deliver its verdict.
_tasks: set[asyncio.Task] = set()


@dataclass
class _Call:
    """What one request's Guardrails needs to know about it."""
    settings: dict[str, Any]
    user: User
    kind: str
    endpoint: str
    backend: str
    model: str


def _log_verdict(verdict: Verdict, call: _Call) -> None:
    if verdict.status in NOT_JUDGED:
        logger.warning(
            "Guardrails judge gave no verdict, request {} | user={} model={} endpoint={} scope={} "
            "status={} detail={} latency_ms={}",
            "refused (fails closed)" if verdict.failed_closed else "allowed",
            call.user.username, call.model, call.endpoint, verdict.scope, verdict.status,
            verdict.detail,
            verdict.latency_ms,
        )
    elif verdict.action in ("flag", "block"):
        logger.log(
            "WARNING" if verdict.action == "block" else "INFO",
            "Guardrails {} | user={} model={} endpoint={} scope={} groups={} categories={}",
            "blocked" if verdict.action == "block" else "flagged",
            call.user.username, call.model, call.endpoint, verdict.scope,
            ",".join(f"{g}={a}" for g, a in verdict.groups.items() if a != "pass") or "-",
            ",".join(verdict.categories) or "-",
        )


async def _judge(call: _Call, scope: str, content: Content) -> Verdict:
    content.text = clip(content.text, call.settings["max_chars"])
    verdict = await evaluate(call.settings, scope, content)
    verdict.images, verdict.images_unjudged = len(content.images), content.images_unjudged
    _log_verdict(verdict, call)
    return verdict


async def _judge_held(call: _Call, scope: str, content: Content) -> Verdict:
    """``_judge`` for a caller that holds the request, or its answer, until
    the verdict is in: the verdict says how long that was (``waited_ms``)."""
    t0 = time.monotonic()
    verdict = await _judge(call, scope, content)
    verdict.waited_ms = round((time.monotonic() - t0) * 1000.0, 1)
    return verdict


async def _judge_into(call: _Call, scope: str, content: Content, pending: Pending, flag_note: str = "") -> None:
    """Background judgement. Always settles ``pending``. ``flag_note`` says
    why a verdict that would block cannot (the answer was already delivered)."""
    meta: dict[str, Any] | None = None
    try:
        verdict = await _judge(call, scope, content)
        if flag_note and verdict.action == "block":
            if verdict.failed_closed:   # no verdict, and nothing left to refuse
                verdict.action, verdict.failed_closed, verdict.groups = "pass", False, {}
            else:
                verdict.action, verdict.detail = "flag", flag_note
                verdict.groups = {g: "flag" if a == "block" else a for g, a in verdict.groups.items()}
        meta = verdict.as_meta(call.settings)
    except BaseException as exc:  # incl. cancellation at shutdown
        meta = Verdict(scope, STATUS_ERROR, detail=type(exc).__name__).as_meta(call.settings)
        if not isinstance(exc, Exception):
            raise
    finally:
        pending.set(meta or Verdict(scope, STATUS_ERROR).as_meta(call.settings))


def _in_background(call: _Call, scope: str, content: Content, pending: Pending, flag_note: str = "") -> None:
    task = asyncio.create_task(_judge_into(call, scope, content, pending, flag_note))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------

def refusal_message(settings: dict[str, Any], verdict: Verdict) -> str:
    """What the client is told when a verdict blocks: for each group that
    blocked, its message and then its categories found, each by the sentence
    the admin wrote for the person (``user_message``) after its name, or by
    its name alone."""
    # The client is told every policy it broke (the owner's decision,
    # 2026-12-14): each group that blocks says so in its own words, followed
    # by its own categories, in the order of GUARDRAILS_GROUPS. A group that
    # only flagged refused nothing and says nothing. A violation under no
    # listed category blocks for every group asking without saying which
    # policy it broke: one message then, the first group's, never a claim
    # that both were broken.
    blocking = [g for g in GUARDRAILS_GROUPS if verdict.groups.get(g) == "block"] or list(GUARDRAILS_GROUPS[:1])
    known = settings.get("categories") or {}
    named = {g: [c for c in verdict.categories if (known.get(c) or {}).get("group") == g] for g in blocking}

    def found(group: str) -> str:
        told = {c: str(known[c].get("user_message") or "") for c in named[group]}
        if not told:
            return ""
        # A sentence may hold commas: with one in the list, the categories are parted by semicolons.
        parted = "; " if any(told.values()) else ", "
        return " (" + parted.join(f"{c}: {said}" if said else c for c, said in told.items()) + ")"

    return " ".join(settings[g]["block_message"] + found(g) for g in ([g for g in blocking if named[g]] or blocking[:1]))


def _refusal(call: _Call, verdict: Verdict) -> tuple[int, str, str, str]:
    """``(status, message, error type for Anthropic, code for OpenAI)``."""
    if verdict.failed_closed:
        return 503, call.settings["unavailable_message"], "api_error", "guardrails_unavailable"
    return 400, refusal_message(call.settings, verdict), "invalid_request_error", "content_policy_violation"


def _refusal_body(call: _Call, verdict: Verdict) -> tuple[int, dict[str, Any]]:
    status, message, anthropic_type, code = _refusal(call, verdict)
    if call.kind == "messages":
        return status, {"type": "error", "error": {"type": anthropic_type, "message": message}}
    return status, {"error": {
        "message": message,
        "type": "server_error" if verdict.failed_closed else "invalid_request_error",
        "param": None,
        "code": code,
    }}


def _refusal_response(call: _Call, verdict: Verdict) -> JSONResponse:
    status, body = _refusal_body(call, verdict)
    return JSONResponse(
        status_code=status, content=body,
        headers={"X-Guardrails": "unavailable" if verdict.failed_closed else "blocked"},
    )


def _refusal_event(call: _Call, verdict: Verdict) -> bytes:
    """The refusal as the error event of a held stream, in the endpoint's own
    shape: the response's 200 was sent when the stream opened."""
    _, body = _refusal_body(call, verdict)
    if call.kind == "messages":
        return f"event: error\ndata: {json.dumps(body)}\n\n".encode()
    if call.kind == "responses":
        error = body["error"]
        event = {"type": "error", "code": error["code"], "message": error["message"], "param": None}
        return f"event: error\ndata: {json.dumps(event)}\n\n".encode()
    return f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n".encode()


def _request_input(body: Any, kind: str) -> Any:
    """What a request sends, in the shape the proxies capture it in
    (``set_io_input``), for a request no proxy ever saw. Never raises."""
    try:
        if not isinstance(body, dict):
            return None
        if kind == "messages":
            from app.services.anthropic_adapter import anthropic_request_io
            return anthropic_request_io(body)
        if kind == "responses":
            return body.get("input") or body.get("messages")
        return body.get("messages")
    except Exception:
        return None


def _record_refusal(
    call: _Call, direction: str, verdict_meta: dict, reason: str, *,
    request_input: Any = None, answered: str = "",
) -> None:
    """A Langfuse generation for a request that never reaches ``_log_usage``:
    an input refused before any model saw it, or a stream cut while the model
    was still answering (its pump is closed like one the client abandoned).
    Zero usage and cost: nothing was billed. With I/O capture on it carries
    what was asked (the input the proxy captured, else ``request_input``) and
    ``answered``, the answer as far as the gateway had read it when it was cut
    (the text and tool calls the judge was shown; the client received no more
    than that), like any other generation; with capture off, neither."""
    if get_langfuse() is None:
        return
    meta = get_request_meta()
    verdicts = {d: v for d, v in (meta.get("guardrails") or {}).items() if isinstance(v, dict)}
    verdicts[direction] = verdict_meta
    input_payload = output_payload = None
    if capture_io_enabled():
        input_payload = meta.get("input_payload")
        if input_payload is None:
            input_payload = request_input
        output_payload = answered or None
    record_generation(GenerationRecord(
        username=call.user.username,
        user_id=str(call.user.id),
        endpoint=call.endpoint,
        backend=call.backend,
        model_alias=call.model or "unknown",
        real_model=call.model or "unknown",
        model_type="llm",
        usage={"input": 0, "output": 0, "total": 0},
        cost={"input": 0.0, "output": 0.0, "total": 0.0},
        output_tokens=0,
        error=reason,
        blocked=True,
        latency_ms=request_latency_ms(),
        request_path=meta.get("path"),
        user_agent=meta.get("user_agent"),
        x_app=meta.get("x_app"),
        x_title=meta.get("x_title"),
        session_id=meta.get("session_id"),
        display_name=getattr(call.user, "display_name", None),
        input_payload=input_payload,
        output_payload=output_payload,
        guardrails=verdicts,
    ))


# ---------------------------------------------------------------------------
# Request-path entry points
# ---------------------------------------------------------------------------

async def screen_input(call: _Call, body: Any, record_refusal: bool = True) -> JSONResponse | None:
    """Judge the request's newest turn under the input scope of its
    destination. Returns the refusal to send, else None. Never raises.
    ``record_refusal`` is False when the refusal is not the client's answer
    (peak overflow then serves the request on-prem)."""
    scope = scope_of("input", call.backend)
    settings = call.settings
    try:
        if not judges(settings, scope):
            return None
        info = settings[scope]
        content = extract_input(
            body, call.kind, info.get("parts"), bool(settings.get("vision")),
            int(settings.get("max_images") or GUARDRAILS_DEFAULT_MAX_IMAGES),
        )
        if content.empty():
            skipped = Verdict(
                scope, STATUS_SKIPPED, images_unjudged=content.images_unjudged,
                detail="only images, and the judge is not shown them" if content.images_unjudged
                else "nothing new to judge",
            )
            set_guardrails_result("input", skipped.as_meta(settings))
            return None
        if info["mode"] != "block":
            # Monitor can't change the outcome: judge alongside the model call.
            pending = Pending(settings, scope)
            set_guardrails_result("input", pending)
            _in_background(call, scope, content, pending)
            return None
        verdict = await _judge_held(call, scope, content)
    except Exception as exc:
        # A fault of the gateway's own is a missing verdict like any other.
        logger.warning(
            "Guardrails input check failed | user={} endpoint={} error={}",
            getattr(call.user, "username", "?"), call.endpoint, type(exc).__name__,
        )
        verdict = on_no_verdict(settings, Verdict(scope, STATUS_ERROR, detail=type(exc).__name__))
    meta = verdict.as_meta(settings)
    set_guardrails_result("input", meta)
    if verdict.action != "block":
        return None
    if not record_refusal:
        return _refusal_response(call, verdict)
    try:
        reason = f"guardrails blocked input: {verdict.status}" + (
            f" ({', '.join(verdict.categories)})" if verdict.categories else ""
        )
        _record_refusal(call, "input", meta, reason, request_input=_request_input(body, call.kind))
    except Exception as exc:
        logger.warning("Guardrails Langfuse record failed: {}", type(exc).__name__)
    return _refusal_response(call, verdict)


def _is_stream(response: Response) -> bool:
    return isinstance(response, StreamingResponse) or hasattr(response, "body_iterator")


async def _screen_answer(call: _Call, scope: str, response: Response, pending: Pending) -> Response:
    """Judge a non-streamed answer. Under ``block`` the client waits for the
    verdict; under ``monitor`` the judge runs once the answer is on its way."""
    try:
        text = extract_output(json.loads(bytes(response.body)), call.kind)
    except Exception:
        text = ""
    if not text.strip():
        pending.skip("no text or tool call in the answer")
        return response
    content = Content(text)
    if call.settings[scope]["mode"] != "block":
        _in_background(call, scope, content, pending)
        return response
    verdict = await _judge_held(call, scope, content)
    pending.set(verdict.as_meta(call.settings))
    if verdict.action != "block":
        return response
    return _refusal_response(call, verdict)


def _screen_stream(call: _Call, scope: str, response: Response, pending: Pending) -> Response:
    """Read a streamed answer as it passes. Under ``block`` the scope's
    ``stream`` decides: ``live`` judges it as it comes and cuts it
    (``_relay_live``), ``hold`` keeps it back until it is judged, ``after``
    (and ``monitor``, always) judges it at its end."""
    info = call.settings[scope]
    style = info.get("stream") if info["mode"] == "block" else "after"
    inner = response.body_iterator
    if style == "live":
        response.body_iterator = _relay_live(call, scope, inner, pending)
        return response
    hold = style == "hold"
    reader = StreamOutput(call.kind)

    async def relay():
        held: list[Any] = []
        handed_over = False     # the verdict is someone else's to deliver
        last_beat = time.monotonic()
        try:
            async for chunk in inner:
                reader.feed(chunk)
                if not hold:
                    yield chunk
                    continue
                held.append(chunk)
                # An SSE comment keeps the connection open and is dropped by
                # every SSE reader. Nothing of the answer has been sent, so
                # it is always at an event boundary.
                now = time.monotonic()
                if now - last_beat >= _HOLD_BEAT_S:
                    last_beat = now
                    yield _HOLD_BEAT
            verdict: Verdict | None = None
            try:
                content = Content(reader.text())
                if content.empty():
                    pending.skip("no text or tool call in the answer")
                elif hold:
                    verdict = await _judge_held(call, scope, content)
                    pending.set(verdict.as_meta(call.settings))
                else:
                    note = "the stream was delivered before the verdict" if info["mode"] == "block" else ""
                    _in_background(call, scope, content, pending, flag_note=note)
                    handed_over = True
            except Exception as exc:
                logger.warning("Guardrails output check failed | endpoint={} error={}", call.endpoint, type(exc).__name__)
                verdict = on_no_verdict(call.settings, Verdict(scope, STATUS_ERROR, detail=type(exc).__name__))
                if hold:
                    pending.set(verdict.as_meta(call.settings))
            if not hold:
                return
            if verdict is not None and verdict.action == "block":
                yield _refusal_event(call, verdict)
                return
            for chunk in held:
                yield chunk
        finally:
            # A client that went away, a pump that raised, a cancelled judge:
            # the request's Langfuse generation must not wait for ever.
            if not handed_over:
                pending.skip("the stream did not finish")

    response.body_iterator = relay()
    return response


class _Events:
    """Cuts a stream's chunks into whole SSE events, byte for byte: a stream
    judged as it comes is held back, or cut, only between two events."""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, chunk: Any) -> list[bytes]:
        self._buf += chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
        out: list[bytes] = []
        while True:
            ends = [i + n for i, n in ((self._buf.find(b"\n\n"), 2), (self._buf.find(b"\r\n\r\n"), 4)) if i >= 0]
            if not ends:
                return out
            out.append(self._buf[:min(ends)])
            self._buf = self._buf[min(ends):]

    def rest(self) -> bytes:
        rest, self._buf = self._buf, b""
        return rest


async def _close(inner: Any) -> None:
    """Close the model's stream under a relay: the pump stops reading and
    releases its connection, as for a client that went away."""
    aclose = getattr(inner, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception as exc:
        logger.warning("Guardrails could not close a cut stream: {}", type(exc).__name__)


async def _read_out(inner: Any) -> bool:
    """Read what is left of a stream cut at a tool call's last event or at
    its end, and drop it, for at most ``_CUT_GRACE_S``. True when the stream
    ended by itself in that time: the model had finished, so the pump has
    billed the answer and recorded it. False when it was still going (another
    tool call, more text): the read is cancelled, which the pump takes as a
    client that went away."""
    async def drain() -> None:
        async for _ in inner:
            pass

    try:
        await asyncio.wait_for(drain(), _CUT_GRACE_S)
        return True
    except asyncio.TimeoutError:
        return False
    except Exception as exc:
        logger.warning("Guardrails could not finish reading a cut stream: {}", type(exc).__name__)
        return False


async def _relay_live(call: _Call, scope: str, inner: Any, pending: Pending):
    """A streamed answer judged as it comes (``block`` + ``live``).

    Events pass straight through. Every ``stream_every`` content chunks the
    judge is shown everything read so far, one call at a time: a judge slower
    than that is asked again when it has answered, with all that came
    meanwhile. An event that completes a tool call, and the one that ends the
    answer, wait for a verdict that covers everything before them, so a tool
    call is never complete on the client while unjudged. A verdict that
    blocks (a scope failing closed included) cuts the stream at the next
    event: nothing more of the answer is sent, and the refusal follows as the
    stream's error event. Cut while the model is still writing, its stream is
    closed at once, like one the client abandoned. Cut at a tool call's last
    event or at the answer's end, the model was probably finishing: its
    stream is read on for a moment (``_read_out``) so that the pump bills the
    answer as usual.
    """
    settings = call.settings
    every = max(1, int(settings[scope].get("stream_every") or GUARDRAILS_DEFAULT_STREAM_EVERY))
    reader = StreamOutput(call.kind)
    events = _Events()
    task: asyncio.Task | None = None   # the judge call in flight
    asked = 0                          # reader.marks when the newest call started
    checks = tokens = 0
    judged_ms = 0.0                    # the judge's time, all calls together
    waited = 0.0                       # seconds an event was held for a verdict
    last: Verdict | None = None
    cut: Verdict | None = None
    cut_at_gate = False                # the cut fell on a tool call's last event or the answer's end
    exhausted = handed_over = False
    sent = 0                           # characters of the answer the client has

    def ask() -> asyncio.Task:
        nonlocal asked, checks
        asked, checks = reader.marks, checks + 1
        started = asyncio.create_task(_judge(call, scope, Content(reader.text())))
        _tasks.add(started)
        started.add_done_callback(_tasks.discard)
        return started

    async def answer(running: asyncio.Task) -> Verdict:
        nonlocal last, tokens, judged_ms, waited
        t0 = time.monotonic()
        try:
            verdict = await running
        except Exception as exc:
            verdict = on_no_verdict(settings, Verdict(scope, STATUS_ERROR, detail=type(exc).__name__))
        waited += time.monotonic() - t0
        last, tokens, judged_ms = verdict, tokens + (verdict.tokens or 0), judged_ms + (verdict.latency_ms or 0.0)
        return verdict

    def meta_of(verdict: Verdict) -> dict[str, Any]:
        verdict.checks, verdict.tokens = checks, tokens or None
        verdict.latency_ms, verdict.waited_ms = round(judged_ms, 1), round(waited * 1000.0, 1)
        return verdict.as_meta(settings)

    try:
        async for chunk in inner:
            for event in events.feed(chunk):
                reader.feed(event)
                gate, reader.gate = reader.gate, False
                if task is not None and (gate or task.done()):
                    running, task = task, None
                    if (await answer(running)).action == "block":
                        cut, cut_at_gate = last, gate
                        break
                if gate and reader.marks > asked:
                    if (await answer(ask())).action == "block":
                        cut, cut_at_gate = last, True
                        break
                yield event
                sent = reader.chars
                if task is None and reader.marks - asked >= every:
                    task = ask()
            if cut is not None:
                break
        else:
            exhausted = True
        if task is not None:
            # The stream ended with no ending the reader knows, a judge call
            # still out. Everything was sent; a refusal can still follow it.
            running, task = task, None
            if (await answer(running)).action == "block":
                cut = last
        if cut is None:
            rest = events.rest()
            if rest:
                yield rest
            if reader.marks > asked:
                handed_over = True
                _in_background(
                    call, scope, Content(reader.text()), pending,
                    flag_note="the stream ended before the verdict",
                )
            elif last is None:
                pending.skip("no text or tool call in the answer")
            else:
                pending.set(meta_of(last))
            return

        # Cut. What was sent stays sent; nothing more of the answer follows.
        cut.detail = "; ".join(filter(None, [
            cut.detail, f"the stream was cut after {sent} characters of the answer",
        ]))
        meta = meta_of(cut)
        pending.set(meta)
        logger.warning(
            "Guardrails cut a stream | user={} model={} endpoint={} scope={} status={} categories={} sent_chars={} checks={}",
            call.user.username, call.model, call.endpoint, scope, cut.status,
            ",".join(cut.categories) or "-", sent, checks,
        )
        if not exhausted and not (cut_at_gate and await _read_out(inner)):
            # The model was still answering: its stream is closed at once, the
            # pump never bills it, and this is the request's only record.
            await _close(inner)
            try:
                reason = f"guardrails cut the stream: {cut.status}" + (
                    f" ({', '.join(cut.categories)})" if cut.categories else ""
                )
                _record_refusal(call, "output", meta, reason, answered=reader.text())
            except Exception as exc:
                logger.warning("Guardrails Langfuse record failed: {}", type(exc).__name__)
        yield _refusal_event(call, cut)
    finally:
        if task is not None and not task.done():
            task.cancel()
        # A client that went away, a pump that raised: the request's Langfuse
        # generation must not wait for ever.
        if not handed_over:
            pending.skip("the stream did not finish")
        if not exhausted:
            # Left while waiting for the judge, the pump is parked at a
            # ``yield``: close it, or its connection waits for the collector.
            await _close(inner)


async def guard(
    request: Request, user: User, kind: str, endpoint: str, backend: str,
    forward: Callable[[], Awaitable[Response]], record_refusal: bool = True,
) -> Response:
    """Serve one model request through Guardrails: judge its input for the backend
    it goes to, call ``forward()``, and judge the answer. With Guardrails off (or
    not for this account or endpoint) it is ``await forward()`` and nothing
    else. Only ``forward``'s own exceptions leave it. Peak overflow passes
    ``record_refusal=False``: a request its cloud scope refuses is served
    on-prem, so that refusal is no blocked request."""
    try:
        settings = get_guardrails_settings()
        active = applies(settings, user, kind)
    except Exception as exc:
        logger.warning("Guardrails settings not read, request allowed | error={}", type(exc).__name__)
        active = False
    if not active:
        return await forward()

    try:
        body = await request.json()
    except Exception:
        return await forward()  # the forwarder answers a bad body itself
    model = body.get("model") if isinstance(body, dict) else None
    call = _Call(settings, user, kind, endpoint, backend, model if isinstance(model, str) else "")

    refusal = await screen_input(call, body, record_refusal)
    if refusal is not None:
        return refusal

    out_scope = scope_of("output", backend)
    try:
        watch_output = judges(settings, out_scope)
    except Exception:
        watch_output = False
    if not watch_output:
        return await forward()

    # In the request meta before the forwarder bills: the request's Langfuse
    # generation waits for this verdict.
    pending = Pending(settings, out_scope)
    set_guardrails_result("output", pending)
    try:
        response = await forward()
    except BaseException:
        pending.skip("the request failed")
        raise
    try:
        if response.status_code >= 400:
            pending.skip("the request failed")
            return response
        if _is_stream(response):
            return _screen_stream(call, out_scope, response, pending)
        return await _screen_answer(call, out_scope, response, pending)
    except Exception as exc:
        logger.warning("Guardrails output check failed | endpoint={} error={}", endpoint, type(exc).__name__)
        verdict = on_no_verdict(settings, Verdict(out_scope, STATUS_ERROR, detail=type(exc).__name__))
        pending.set(verdict.as_meta(settings))
        if verdict.action == "block" and not _is_stream(response):
            return _refusal_response(call, verdict)
        return response


# ---------------------------------------------------------------------------
# Admin: try the judge
# ---------------------------------------------------------------------------

def _as_if_on(settings: dict[str, Any], scope: str) -> dict[str, Any]:
    """``settings`` with every group in ``block`` in the scope, for trying a
    scope that is Off: what it would do if it were on."""
    raw = dict(settings)
    for group in GUARDRAILS_GROUPS:
        raw[group] = {**settings[group], scope: {**settings[group][scope], "mode": "block"}}
    return normalize_guardrails(raw)


async def test_judge(
    settings: dict[str, Any], scope: str, text: str, images: list[str] | None = None,
) -> dict[str, Any]:
    """Admin *Test*: judge ``text`` (and ``images``, data URLs, for a VLM)
    under ``scope`` with ``settings`` (saved or not, enabled or not) and
    report what the request path would do, per group. A scope where every
    group is Off is tried as if they were on (``modes`` says what they
    really are). The judge's reason is returned here: the admin typed the
    text."""
    if scope not in GUARDRAILS_SCOPES:
        scope = GUARDRAILS_SCOPES[0]
    modes = {group: settings[group][scope]["mode"] for group in GUARDRAILS_GROUPS}
    if not judges(settings, scope):
        settings = _as_if_on(settings, scope)
    content = Content(clip(text, settings["max_chars"]), list(images or []))
    # What the judge's server says when it refuses: the admin typed the text.
    heard: list[str] = []
    verdict = await evaluate(settings, scope, content, heard)
    return {
        "ok": verdict.status not in NOT_JUDGED,
        "scope": scope,
        "status": verdict.status,
        "categories": verdict.categories,
        "action": verdict.action,
        # Per group: what it decides, and the mode it is really in here.
        "groups": verdict.groups,
        "modes": modes,
        "failed_closed": verdict.failed_closed,
        # What the client would be told, where a group blocks.
        "client_message": refusal_message(settings, verdict) if verdict.action == "block" and not verdict.failed_closed else "",
        "reason": verdict.reason or "",
        "latency_ms": verdict.latency_ms,
        "detail": verdict.detail,
        # How a reply that could not be read began: the admin typed the text.
        "reply": verdict.reply or "",
        "tokens": verdict.tokens,
        "images": len(content.images),
        # Fields of the gateway's own this judge's server refused (asked without them).
        "refused_fields": refused_fields(settings),
        # In its own words, why it refused a request (those fields, or the whole of it).
        "server_said": heard,
        # Whether the model thought before it answered, and whether the card asked it to.
        "thought": verdict.thought,
        "thinking_asked": bool(settings.get("thinking")),
    }
