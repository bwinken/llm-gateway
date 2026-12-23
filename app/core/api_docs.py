"""
What ``/docs`` and ``openapi.json`` say about the model API, in one place.

Every route's description follows one plan, so whoever builds against the
gateway finds the same thing in the same place whatever the route:

1. a first line that says what the route does;
2. **Sign-in**: which credential it takes;
3. **Query** / **Body**: what it takes (a table with each field's limits
   where the gateway defines the shape);
4. **Response**: what it answers (a table, one row per key, where the
   gateway defines the shape);
5. **Limits and things to know**: ranges, how fresh a figure is, what is
   billed, what is left out;
6. **Errors**: the route's own; the group's are listed once, on its router.

The model API speaks other people's wire formats (OpenAI's Chat Completions,
Responses and Embeddings, Anthropic's Messages, vLLM's score and tokenize),
and the gateway forwards a body as it came. Those shapes are not written out
again here: a copy would go stale and would be read as the gateway's own
promise. A description names the format and says what the gateway adds to
it, changes or refuses. The one shape of its own is the model list
(``ModelList``).

``MODEL_API_ERRORS`` is what any model route can answer before a model is
reached. It goes on the three routers (``v1_api``, ``azure_api``,
``aws_api``); a route adds its own with ``responses=``.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from typing_extensions import NotRequired, TypedDict

MODEL_API_ERRORS: dict[int | str, dict] = {
    400: {"description": "A service account's `X-On-Behalf-Of` header does not hold exactly one username, or the "
                         "`X-Gateway-Tags` header beside it is malformed."},
    401: {"description": "No API key, or one the gateway does not know. An SSO access token is not accepted "
                         "on the model API, unless the site has switched API tokens on; then, one that is "
                         "expired or does not verify."},
    403: {"description": "The account is disabled; the request comes from an address the IP allowlist "
                         "refuses; the user named in `X-On-Behalf-Of` has no account here, is disabled, or is "
                         "a service account; or, by API token, the person lacks the gateway's `read` role, "
                         "the name is a service account's, or another site's page sent the request."},
    429: {"description": "Today's budget is spent (`Retry-After`: seconds until midnight, Asia/Taipei); the "
                         "cloud cap is spent, for an Azure or AWS model; or this address sent too many "
                         "different invalid keys and is locked for a while."},
    502: {"description": "The model's server failed or could not be reached. `detail` names the kind of "
                         "error only, never the server."},
}

# The routes that hold a concurrency slot (chat completions, responses,
# messages) can answer one more 429.
BUSY_429 = {429: {"description": MODEL_API_ERRORS[429]["description"] + " Also: the account already has as many "
                                 "requests in flight as it may (`Retry-After: 5`)."}}

# Guardrails (chat completions, responses and messages, on-prem and cloud), when an
# admin turned a scope on: it can refuse the request, or the model's answer.
_GUARDRAILS_400 = (" Also: the content check (Guardrails) refused what the request sends, or the model's answer "
            "(header `X-Guardrails: blocked`), when an admin set that to block.")
GUARDRAILS_503 = {503: {"description": "The content check (Guardrails) could not judge the request or the answer, and "
                                "an admin set that traffic to be refused when it cannot (header "
                                "`X-Guardrails: unavailable`). Trying again later may work."}}


def with_guardrails(responses: dict) -> dict:
    """The answers of a route Guardrails guards: its 400 names the refusal too, and
    it can answer the 503 of a scope that fails closed."""
    base = responses.get(400) or MODEL_API_ERRORS[400]
    return {**responses, 400: {"description": base["description"] + _GUARDRAILS_400}, **GUARDRAILS_503}


# The day's first request from a client that needs a setting changed (the
# Messages routes), when an admin set that check to remind.
REMINDER_400 = {400: {"description": MODEL_API_ERRORS[400]["description"] + " Also: a reminder that this client "
                                     "needs a setting changed (the day's first such request, when an admin set "
                                     "the check to remind); `GET /v1/notices` has the fix."}}

# What a 200 holds where the body is another API's.
OPENAI_CHAT = ("An OpenAI Chat Completions response, as the backend gave it. With `stream: true`, a stream of "
               "`data:` events ending in `data: [DONE]`.")
OPENAI_RESPONSES = ("An OpenAI Responses API response, as the backend gave it. With `stream: true`, a stream of "
                    "its typed events.")
ANTHROPIC_MESSAGES = ("An Anthropic Messages response. With `stream: true`, Anthropic's event stream "
                      "(`message_start` ... `message_stop`), with a `ping` every 10 seconds while the model is silent.")


def answers(shape, description: str = "The answer.") -> dict:
    """A route's 200 with its shape for ``openapi.json``. It describes the
    answer and never filters it: the handler returns what it built."""
    return {200: {"model": shape, "description": description}}


def upstream(description: str) -> dict:
    """A 200 whose body is another API's (OpenAI's, Anthropic's, vLLM's):
    described in words, with no schema of the gateway's own."""
    return {200: {"description": description}}


# ── GET /v1/models, /azure/v1/models, /aws/v1/models ──

class ModelEntry(TypedDict):
    id: Annotated[str, Field(description="The name to send as `model`.")]
    object: Literal["model"]
    owned_by: Annotated[Literal["llm-gateway", "azure-openai", "aws-bedrock"], Field(
        description="Which backend serves it: on-prem, Azure OpenAI or AWS Bedrock.",
    )]
    type: Annotated[str, Field(description="llm, vlm, embedding, reranker, ...")]
    capability: Annotated[str, Field(description="The type in words: text-generation, vision-language, ...")]
    display_name: NotRequired[str]
    context_window: NotRequired[int]
    max_output_tokens: NotRequired[int]
    supports_tools: NotRequired[bool]
    supports_vision: NotRequired[bool]
    supports_prompt_caching: NotRequired[bool]
    is_reasoning: NotRequired[bool]


class ModelList(TypedDict):
    object: Literal["list"]
    data: list[ModelEntry]


class TokenCount(TypedDict):
    input_tokens: int


# ── GET /v1/version ──

class VersionEntry(TypedDict):
    version: str
    status: Annotated[str, Field(description="stable, deprecated or nightly. Treat one you do not know like nightly.")]
    sunset: NotRequired[Annotated[str, Field(description="On a deprecated version: the last day it is served, YYYY-MM-DD.")]]
    successor: NotRequired[Annotated[str, Field(description="On a deprecated version: the one to move to.")]]
    note: NotRequired[str]


class Versions(TypedDict):
    object: Literal["version"]
    gateway: Annotated[str, Field(description="The gateway's release, for a bug report. Never decide by it.")]
    stable: Annotated[str, Field(description="The version to build against.")]
    statuses: list[str]
    versions: list[VersionEntry]


# ── GET /.well-known/oauth-protected-resource/mcp ──

class McpResourceMetadata(TypedDict):
    resource: Annotated[str, Field(description="The MCP endpoint's address.")]
    authorization_servers: Annotated[list[str], Field(description="The Keycloak realm to sign in at.")]
    bearer_methods_supported: list[str]
    resource_name: str
    scopes_supported: NotRequired[list[str]]


# ── POST /auth/api-key, and what the dashboard answers a signed-in person ──

class ApiKeyForToken(TypedDict):
    object: Literal["api_key"]
    username: str
    api_key: Annotated[str, Field(description="The account's existing API key, in full.")]
    legacy_key: Annotated[bool, Field(description="The key is of the older, weaker format: regenerate it on the dashboard.")]


class ApiKeyShown(TypedDict):
    object: Literal["api_key"]
    username: Annotated[str, Field(description="The account the key belongs to.")]
    api_key: Annotated[str, Field(description="The key, in full.")]


class KeyRegenerated(TypedDict):
    ok: Literal[True]
    api_key: Annotated[str, Field(description="The new key, in full. The old one no longer works.")]


class NoticeResolved(TypedDict):
    ok: Literal[True]
    rule_id: Annotated[str, Field(description="The notice that was resolved, such as CC001.")]


class AllNoticesResolved(TypedDict):
    ok: Literal[True]
    resolved: Annotated[int, Field(description="How many notices were resolved.")]


class ModelChangeApplied(TypedDict):
    ok: Literal[True]
    id: Annotated[int, Field(description="The model change's number (3 for MC3).")]


class AutoModeReviewDismissed(TypedDict):
    ok: Literal[True]


class McpFinding(TypedDict):
    state: Annotated[Literal["ok", "warn", "fail", "skip"], Field(description="`skip`: it could not be tried.")]
    text: str
    fix: NotRequired[Annotated[str, Field(description="What to change.")]]


class McpStep(McpFinding):
    step: Annotated[str, Field(description="address, role, exchange or tools.")]


class McpPoint(McpFinding):
    point: Annotated[int, Field(description="The requirement's number.")]
    title: str


class McpManualPoint(TypedDict):
    point: int
    title: str
    text: Annotated[str, Field(description="What the server's team has to show.")]


class McpServerTest(TypedDict):
    id: str
    ok: Annotated[bool, Field(description="No step failed.")]
    proved: Annotated[str, Field(description="How far it got: nothing, address or tools.")]
    tools: Annotated[list[str], Field(description="The names of the tools it lists.")]
    steps: list[McpStep]


class McpServerContract(TypedDict):
    id: str
    ok: Annotated[bool, Field(description="No point failed.")]
    complete: Annotated[bool, Field(description="Every point that can be checked from here was.")]
    access: list[McpStep]
    steps: list[McpPoint]
    manual: list[McpManualPoint]


# What every route under /dashboard can answer before its own answer. The
# sign-in is the session cookie, which the proxy in front turns into the
# access token; an API key is not one.
DASHBOARD_ERRORS: dict[int | str, dict] = {
    401: {"description": "Not signed in: no access token reached the gateway, or it is expired. An API key is "
                         "not a sign-in here. (Behind the proxy a browser is sent to the sign-in page instead.)"},
    403: {"description": "The token lacks the `read` scope; the account is disabled; the name is a service "
                         "account's; or a write was sent by another site's page."},
}

SCRIPT_200 = {200: {"description": "The script, as a download (`Content-Disposition: attachment`).",
                    "content": {"application/octet-stream": {}}}}
PAGE_200 = {200: {"description": "The page, as HTML.", "content": {"text/html": {}}}}


# ── POST /v1/hooks/tool-review ──

class ToolDecision(TypedDict):
    hookEventName: Literal["PreToolUse"]
    permissionDecision: Annotated[Literal["allow", "ask", "deny"], Field(
        description="`allow`: it runs. `ask`: the person is asked. `deny`: it does not run.",
    )]
    permissionDecisionReason: Annotated[str, Field(description="Why, in one sentence.")]


class ToolReview(TypedDict):
    """Claude Code's own format for a hook's answer."""
    hookSpecificOutput: NotRequired[Annotated[ToolDecision, Field(description="Absent when nothing is decided.")]]


# ── POST /v1/webhooks/<sender> ──

class WebhookTaken(TypedDict):
    status: Annotated[Literal["ok"], Field(description="The event was taken, now or at an earlier delivery.")]
