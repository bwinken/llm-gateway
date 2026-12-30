"""
Shared fixtures for LLM Gateway tests.

Every test uses an in-memory SQLite DB and a mocked httpx client so that
no real downstream servers are contacted.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

# Force SQLite for tests so psycopg2 is not required
os.environ["DATABASE_URL"] = "sqlite://"
# Metrics stay off unless a test turns them on (a developer's shell or .env
# must never make the suite write metric files). Empty rather than unset:
# load_dotenv() never overrides a variable that exists, so a local .env
# can't switch them back on.
os.environ["METRICS_ENABLED"] = ""
# Client-rule mail goes out a pause apart; tests do not wait for it.
os.environ["CLIENT_RULE_MAIL_PAUSE_S"] = "0"
# The offboarding job (who left, by Keycloak) stays off unless a test turns it
# on: a developer's .env must not put it on the admin page of every test.
os.environ["OFFBOARDING_MODE"] = ""
os.environ["UNUSED_KEY_MODE"] = ""
# The MCP gateway (beta) stays off unless a test turns it on, for the same reason.
os.environ["MCP_GATEWAY_ENABLED"] = ""
# API tokens (a Keycloak token in the API key's place) too: off, a bearer value
# is an API key and nothing else, unless a test turns them on.
os.environ["API_KEYCLOAK_TOKEN_ENABLED"] = ""
# The on-behalf lookup (at the AD detector's API) too: a name with no account is a 403, as
# before it existed, unless a test turns it on. And the role lists are the
# defaults (read / admin), whatever a developer's .env names.
os.environ["ON_BEHALF_LOOKUP_ENABLED"] = ""
# The AD detector's webhook too: a 404, and nothing of it on the admin page,
# unless a test turns it on.
os.environ["AD_DETECTOR_ENABLED"] = ""
# A leftover SSO_PROVIDER naming another provider refuses every sign-in.
os.environ["SSO_PROVIDER"] = ""
os.environ["KEYCLOAK_ADMIN_ROLES"] = ""
os.environ["KEYCLOAK_USER_ROLES"] = ""
os.environ["KEYCLOAK_SUBSIDIARY_ROLES"] = ""

from datetime import datetime, timedelta, timezone

import httpx
import jwt as pyjwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.models.schema import User

# ---------------------------------------------------------------------------
# Database — use StaticPool so all connections share the same in-memory DB
# ---------------------------------------------------------------------------

_test_engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


def _reset_tables():
    SQLModel.metadata.drop_all(_test_engine)
    SQLModel.metadata.create_all(_test_engine)


# ---------------------------------------------------------------------------
# JWT test helpers — HS256 with a fixed secret for test convenience
# ---------------------------------------------------------------------------

_TEST_JWT_SECRET = "test-secret-for-jwt-signing"


def _make_test_jwt(
    sub: str = "testuser",
    scopes: list[str] | None = None,
    display_name: str | None = None,
    org_code: str | None = None,
) -> str:
    """Create a signed test JWT (HS256)."""
    payload: dict[str, Any] = {
        "sub": sub,
        "scopes": scopes or ["read"],
        "aud": "llm_gateway",
        "iss": "test-issuer",
    }
    if display_name:
        payload["display_name"] = display_name
    if org_code:
        payload["org_code"] = org_code
    return pyjwt.encode(payload, _TEST_JWT_SECRET, algorithm="HS256")


def _test_decode_jwt(token: str) -> dict | None:
    """Decode a test JWT (HS256) — used to patch ``_decode_jwt`` in tests."""
    try:
        return pyjwt.decode(
            token,
            _TEST_JWT_SECRET,
            algorithms=["HS256"],
            audience="llm_gateway",
            issuer="test-issuer",
            leeway=5,
        )
    except pyjwt.PyJWTError:
        return None


def web_auth_header(
    sub: str = "testuser",
    scopes: list[str] | None = None,
    display_name: str | None = None,
    org_code: str | None = None,
) -> dict[str, str]:
    """Return an Authorization header with a test JWT for web UI endpoints."""
    token = _make_test_jwt(sub=sub, scopes=scopes, display_name=display_name, org_code=org_code)
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Helpers to build mock httpx responses
# ---------------------------------------------------------------------------

def make_httpx_response(
    status_code: int = 200,
    json_body: dict | None = None,
    text: str = "",
) -> httpx.Response:
    if json_body is not None:
        content = json.dumps(json_body).encode()
        headers = {"content-type": "application/json"}
    else:
        content = text.encode()
        headers = {"content-type": "text/plain"}
    return httpx.Response(
        status_code=status_code,
        content=content,
        headers=headers,
        request=httpx.Request("POST", "http://mock-downstream/v1/test"),
    )


def make_post_coro(response: httpx.Response):
    """A stand-in for an httpx client's ``post`` that answers ``response``."""
    async def _post(*args, **kwargs):
        return response
    return _post


def make_post_coro_raise(exc: BaseException):
    """A stand-in for an httpx client's ``post`` that raises ``exc``."""
    async def _post(*args, **kwargs):
        raise exc
    return _post


def no_nulls(value) -> bool:
    """No ``null`` anywhere in a JSON answer: what a client built against
    the account endpoints is promised."""
    if isinstance(value, dict):
        return all(no_nulls(v) for v in value.values())
    if isinstance(value, list):
        return all(no_nulls(v) for v in value)
    return value is not None


class FakeStreamResponse:
    """Simulates an httpx streaming response with aiter_lines.

    `body_bytes` lets a test set the full error body for the pre-flight
    `aread()` path the Azure stream proxy uses on non-200 status codes.
    Defaults to joining the SSE lines so happy-path tests don't have to
    care.
    """

    def __init__(self, lines: list[str], status_code: int = 200, body_bytes: bytes | None = None):
        self.status_code = status_code
        self._lines = lines
        self._body_bytes = body_bytes if body_bytes is not None else ("\n".join(lines) + "\n").encode()

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aread(self):
        return self._body_bytes

    async def aclose(self):
        pass


class FakeBedrockStreamResponse:
    """Simulates an httpx streaming ConverseStream response (binary AWS
    event-stream frames via aiter_bytes).

    `events` is a list of (event_type, payload_dict); each is encoded as a
    proper event-stream frame with aws_eventstream.encode_event. Exception
    events use ("exception:<type>", payload).
    """

    def __init__(self, events: list[tuple[str, dict]], status_code: int = 200,
                 body_bytes: bytes | None = None):
        from app.services.aws_eventstream import encode_event

        self.status_code = status_code
        self._body_bytes = body_bytes or b""
        frames = []
        for etype, payload in events:
            if etype.startswith("exception:"):
                headers = {
                    ":message-type": "exception",
                    ":exception-type": etype.split(":", 1)[1],
                    ":content-type": "application/json",
                }
            else:
                headers = {
                    ":message-type": "event",
                    ":event-type": etype,
                    ":content-type": "application/json",
                }
            frames.append(encode_event(headers, json.dumps(payload).encode()))
        self._frames = frames

    async def aiter_bytes(self):
        for frame in self._frames:
            yield frame

    async def aread(self):
        return self._body_bytes

    async def aclose(self):
        pass


# ---------------------------------------------------------------------------
# Test model routing / pricing
# ---------------------------------------------------------------------------

TEST_MODEL_ROUTING: dict[str, dict[str, Any]] = {
    "test-llm": {
        "base_url": "http://mock-llm:8000/v1",
        "real_model": "real-llm-v1",
        "api_key": "VLLM_API_KEY",
        "type": "llm",
    },
    "test-vlm": {
        "base_url": "http://mock-vlm:8001/v1",
        "real_model": "real-vlm-v1",
        "api_key": "VLM_API_KEY",
        "type": "vlm",
        # Optional metadata — exercises the /v1/models metadata pass-through
        "display_name": "Test VLM",
        "context_window": 32768,
        "max_output_tokens": 4096,
        "supports_tools": True,
        "supports_vision": True,
    },
    "test-embedding": {
        "base_url": "http://mock-embed:8080/v1",
        "real_model": "BAAI/bge-m3",
        "api_key": "EMBEDDING_API_KEY",
        "type": "embedding",
    },
    "test-reranker": {
        "base_url": "http://mock-rerank:8080/v1",
        "real_model": "BAAI/bge-reranker-v2-m3",
        "api_key": "RERANK_API_KEY",
        "type": "reranker",
    },
    "test-vision-embedding": {
        "base_url": "http://mock-vembed:8090/v1",
        "real_model": "Qwen/Qwen3-VL-Embedding-2B",
        "api_key": "VEMBED_API_KEY",
        "type": "vision_embedding",
    },
    "test-vision-reranker": {
        "base_url": "http://mock-vrerank:8091/v1",
        "real_model": "Qwen/Qwen3-VL-Reranker-2B",
        "api_key": "VRERANK_API_KEY",
        "type": "vision_reranker",
    },
    # System One typed-decision model (Mapika decider style). No api_key:
    # decider's server checks none, so no Authorization header goes out.
    "test-systemone": {
        "base_url": "http://mock-systemone:8000/v1",
        "real_model": "Mapika/decider-4b",
        "api_key": "",
        "type": "systemone",
    },
}

TEST_PRICING_MAP: dict[str, dict[str, float]] = {
    "_default": {"input_price_per_1m": 0.10, "output_price_per_1m": 0.10},
    "llm": {"input_price_per_1m": 0.50, "output_price_per_1m": 1.50},
    "vlm": {"input_price_per_1m": 5.00, "output_price_per_1m": 15.00},
    "embedding": {"input_price_per_1m": 0.02, "output_price_per_1m": 0.00},
    "reranker": {"input_price_per_1m": 0.05, "output_price_per_1m": 0.00},
    "vision_embedding": {"input_price_per_1m": 0.02, "output_price_per_1m": 0.00},
    "vision_reranker": {"input_price_per_1m": 0.05, "output_price_per_1m": 0.00},
    "systemone": {"input_price_per_1m": 0.05, "output_price_per_1m": 0.00},
}

TEST_FALLBACK_MAP: dict[str, str] = {}

# Azure OpenAI test models — separate map, parallel to MODEL_ROUTING.
TEST_AZURE_FALLBACK_MAP: dict[str, str] = {}

TEST_AZURE_MODELS: dict[str, dict[str, Any]] = {
    "azure-gpt-4": {
        "type": "llm",
        "endpoint": "https://test.openai.azure.com",
        "deployment": "gpt-4-deploy",
        "api_key": "azure-test-key",
    },
    "azure-embed": {
        "type": "embedding",
        "endpoint": "https://test.openai.azure.com",
        "deployment": "embed-deploy",
        "api_key": "azure-test-key",
    },
}

# AWS Bedrock test models — separate map, parallel to AZURE_MODELS.
TEST_BEDROCK_FALLBACK_MAP: dict[str, str] = {}

TEST_BEDROCK_MODELS: dict[str, dict[str, Any]] = {
    "bedrock-claude": {
        "type": "llm",
        "region": "us-east-1",
        "model_id": "anthropic.claude-sonnet-4-20250514-v1:0",
        "api_key": "bedrock-test-key",
    },
    "bedrock-nova": {
        "type": "vlm",
        "region": "us-west-2",
        "model_id": "amazon.nova-pro-v1:0",
        "api_key": "bedrock-test-key",
    },
}

# ---------------------------------------------------------------------------
# Build a test FastAPI app (no lifespan side-effects)
# ---------------------------------------------------------------------------

# The API IP allowlist stays off whatever a local config.toml says; its tests
# patch in their own settings (tests/test_ip_allowlist.py). Every reader goes
# through ip_allowlist.settings(), so one patch covers the routers too.
IP_ALLOWLIST_OFF: dict[str, Any] = {
    "mode": "off",
}

# Peak overflow off, with the shipped defaults for everything else. A test
# turns it on with ``patch("app.services.overflow.get_overflow_settings",
# return_value={**OVERFLOW_OFF, "mode": "enforce", ...})``.
OVERFLOW_OFF: dict[str, Any] = {
    "mode": "off",
    "waiting_high": 12,
    "waiting_low": 2,
    "consecutive": 2,
    "grab_max": 2,
    "release_per_round": 1,
    "min_stay_min": 10,
    "idle_min": 5,
    "budget_stop_pct": 85,
    "daily_budget_usd": 100.0,
}


def guardrails_settings(**raw: Any) -> dict[str, Any]:
    """The ``[guardrails]`` settings as ``config.get_guardrails_settings`` builds them from
    a raw section (``guardrails_settings()`` is Guardrails off, whatever a local
    guardrails.toml says). For ``patch("app.services.guardrails.get_guardrails_settings")``.

    A test about one group writes the section as the file has it
    (``dlp={"input_cloud": {"mode": "block"}}``). As a shorthand, ``mode`` and
    ``on_failure`` given on a scope (``input_cloud={"mode": "block"}``) are
    both groups' there, a ``policy`` on a scope is DLP's, and a top-level
    ``block_message`` is both groups'."""
    from app.core import config

    raw = dict(raw)
    message = raw.pop("block_message", None)
    for group in config.GUARDRAILS_GROUPS:
        if group in raw and not isinstance(raw[group], dict):
            continue    # a malformed section, passed on as it is
        section = dict(raw.get(group) or {})
        if message is not None:
            section.setdefault("block_message", message)
        for scope in config.GUARDRAILS_SCOPES:
            given = raw.get(scope) if isinstance(raw.get(scope), dict) else {}
            keys = ("mode", "on_failure", "policy") if group == config.GUARDRAILS_GROUPS[0] else ("mode", "on_failure")
            shorthand = {key: given[key] for key in keys if key in given}
            if shorthand:
                section[scope] = {**shorthand, **(section.get(scope) or {})}
        if section:
            raw[group] = section
    return config.normalize_guardrails(raw)


# The one downstream client every httpx client getter returns. ``_patch_all``
# makes a new one for each test, before the patches below look it up: tests
# replace its methods (``client.__httpx_mock__.post = ...``), which
# ``reset_mock()`` does not undo, so a shared one carried a test's downstream
# into whichever test ran next.
_mock_httpx_client = AsyncMock(spec=httpx.AsyncClient)


def _inline_background(fn, *args):
    """Run the usage-log DB write (and the Langfuse generation) inline instead
    of on the thread executor.

    Production dispatches them fire-and-forget (`_submit_background`) so
    billing never adds latency to a response — which means the row may land
    *after* the client gets its answer. Under TestClient that is a race: a
    test asserting on `usage_logs` immediately after a request would pass or
    fail depending on whether the executor thread won. Running it inline
    makes those assertions deterministic; the dispatch mechanism itself is
    covered separately in tests/test_background_dispatch.py.
    """
    fn(*args)




def _build_test_app() -> FastAPI:
    """Create a stripped-down app that skips lifespan (no health checks, no real DB init)."""

    @asynccontextmanager
    async def _noop_lifespan(app: FastAPI):
        yield

    # Patch config before importing routers
    with (
        patch("app.core.config.MODEL_ROUTING", TEST_MODEL_ROUTING),
        patch("app.core.config.PRICING_MAP", TEST_PRICING_MAP),
        patch("app.core.config.FALLBACK_MAP", TEST_FALLBACK_MAP),
        patch("app.core.config.AZURE_MODELS", TEST_AZURE_MODELS),
        patch("app.core.config.AZURE_FALLBACK_MAP", TEST_AZURE_FALLBACK_MAP),
        patch("app.core.config.BEDROCK_MODELS", TEST_BEDROCK_MODELS),
        patch("app.core.config.BEDROCK_FALLBACK_MAP", TEST_BEDROCK_FALLBACK_MAP),
    ):
        from app.routers import (
            account_api, admin, auth_api, aws_api, azure_api, dashboard, health_api, hooks_api, mcp_api, v1_api,
            web_ui, webhooks_api,
        )

    test_app = FastAPI(lifespan=_noop_lifespan)

    # Register the same AccountDisabledError handler used in production so
    # tests against /dashboard etc. with disabled users see the same response.
    from app.main import account_disabled_handler
    from app.core.auth import AccountDisabledError
    test_app.add_exception_handler(AccountDisabledError, account_disabled_handler)

    # Same browser protections as production (CORS policy, cross-site guard).
    from app.core.browser_security import add_browser_security
    add_browser_security(test_app)
    from app.services.audit import AuditMiddleware
    test_app.add_middleware(AuditMiddleware)

    test_app.include_router(health_api.router)
    test_app.include_router(web_ui.router)
    test_app.include_router(dashboard.router)
    test_app.include_router(auth_api.router)
    test_app.include_router(v1_api.router)
    test_app.include_router(account_api.router)
    test_app.include_router(azure_api.router)
    test_app.include_router(aws_api.router)
    test_app.include_router(mcp_api.router)
    test_app.include_router(webhooks_api.router)
    test_app.include_router(hooks_api.router)
    test_app.include_router(admin.router)
    from app.core import static_assets
    static_assets.mount(test_app)

    return test_app


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

# All patches applied for every test. Kept as a list + ExitStack because a
# parenthesized multi-`with` counts each manager as a nested block and CPython
# 3.11 caps those at 20 — this list is past that.
_ALL_PATCHES = [
    lambda: patch("app.services.vllm_proxy.MODEL_ROUTING", TEST_MODEL_ROUTING),
    lambda: patch("app.services.vllm_proxy.FALLBACK_MAP", TEST_FALLBACK_MAP),
    lambda: patch("app.services.vllm_proxy.get_client", return_value=_mock_httpx_client),
    # The billing seam (app/services/billing.py) prices from its own view of
    # the maps and writes usage_logs through its own engine, off the loop.
    lambda: patch("app.services.billing.MODEL_ROUTING", TEST_MODEL_ROUTING),
    lambda: patch("app.services.billing.PRICING_MAP", TEST_PRICING_MAP),
    lambda: patch("app.services.billing.engine", _test_engine),
    lambda: patch("app.services.billing._submit_background", _inline_background),
    # ensure_azure_budget / ensure_bedrock_budget (unified /v1 dispatch) open
    # their own session on this module-level engine — point it at the test DB.
    lambda: patch("app.core.deps.engine", _test_engine),
    # The concurrency lease store (app/services/concurrency.py) opens its own
    # short sessions too. The limit defaults to mode "off", so only tests that
    # turn it on ever reach it.
    lambda: patch("app.services.concurrency.engine", _test_engine),
    lambda: patch("app.services.usage_rollup.engine", _test_engine),
    lambda: patch("app.services.scheduler.engine", _test_engine),
    lambda: patch("app.services.audit.engine", _test_engine),
    lambda: patch("app.services.vllm_proxy.is_alive", return_value=True),
    lambda: patch("app.services.azure_proxy.AZURE_MODELS", TEST_AZURE_MODELS),
    lambda: patch("app.services.azure_proxy.AZURE_FALLBACK_MAP", TEST_AZURE_FALLBACK_MAP),
    lambda: patch("app.services.azure_proxy.get_azure_client", return_value=_mock_httpx_client),
    lambda: patch("app.services.bedrock_proxy.BEDROCK_MODELS", TEST_BEDROCK_MODELS),
    lambda: patch("app.services.bedrock_proxy.BEDROCK_FALLBACK_MAP", TEST_BEDROCK_FALLBACK_MAP),
    lambda: patch("app.services.bedrock_proxy.get_bedrock_client", return_value=_mock_httpx_client),
    lambda: patch("app.core.config.AZURE_MODELS", TEST_AZURE_MODELS),
    lambda: patch("app.core.config.AZURE_FALLBACK_MAP", TEST_AZURE_FALLBACK_MAP),
    lambda: patch("app.core.config.BEDROCK_MODELS", TEST_BEDROCK_MODELS),
    lambda: patch("app.core.config.BEDROCK_FALLBACK_MAP", TEST_BEDROCK_FALLBACK_MAP),
    lambda: patch("app.core.config.get_model_routing_snapshot", return_value=TEST_MODEL_ROUTING),
    lambda: patch("app.core.config.get_azure_models_snapshot", return_value=TEST_AZURE_MODELS),
    lambda: patch("app.core.config.get_bedrock_models_snapshot", return_value=TEST_BEDROCK_MODELS),
    lambda: patch("app.core.server_state.get_client", return_value=_mock_httpx_client),
    lambda: patch("app.core.server_state.get_azure_client", return_value=_mock_httpx_client),
    lambda: patch("app.core.server_state.get_bedrock_client", return_value=_mock_httpx_client),
    lambda: patch("app.core.auth._decode_jwt", _test_decode_jwt),
    # Guardrails' settings are a per-site file, guardrails.toml: none in the
    # tests, so everything is off whatever a developer's own file says. Its
    # tests patch in their own settings, or write a file and point this at it
    # (tests/test_guardrails.py).
    lambda: patch("app.core.config.GUARDRAILS_PATH", Path("/nonexistent/guardrails.toml")),
    lambda: patch("app.services.guardrails.get_guardrails_settings", side_effect=lambda: guardrails_settings()),
    lambda: patch("app.services.ip_allowlist.engine", _test_engine),
    lambda: patch("app.services.client_rules.engine", _test_engine),
    lambda: patch("app.services.client_mail.engine", _test_engine),
    lambda: patch("app.services.tool_review_users.engine", _test_engine),
    # /v1/settings reads a per-site file: tests see the shipped example, never a
    # developer's own client_settings.json (tests of the file patch this again).
    lambda: patch("app.services.client_settings.SETTINGS_PATH", Path("/nonexistent/client_settings.json")),
    # The MCP gateway's registry is a per-site file too: none in the tests,
    # unless a test writes one and points this at it.
    lambda: patch("app.services.mcp_servers.SERVERS_PATH", Path("/nonexistent/mcp_servers.toml")),
    lambda: patch("app.services.ip_allowlist.get_ip_allowlist_settings", return_value=dict(IP_ALLOWLIST_OFF)),
    # Peak overflow stays off whatever a local config.toml says; its tests
    # patch in their own settings (tests/test_overflow.py).
    lambda: patch("app.services.overflow.engine", _test_engine),
    lambda: patch("app.services.ad_detector.engine", _test_engine),
    lambda: patch("app.services.overflow.get_overflow_settings", side_effect=lambda: dict(OVERFLOW_OFF)),
]


@pytest.fixture(autouse=True)
def _patch_all():
    """Apply all patches for every test."""
    global _mock_httpx_client
    _mock_httpx_client = AsyncMock(spec=httpx.AsyncClient)
    import app.services.vllm_proxy  # noqa: F811 — ensure module is loaded before patching
    import app.services.billing  # noqa: F401 — same, for the maps / engine / background patches
    import app.services.concurrency  # noqa: F401 — same, for the lease-store engine patch
    import app.services.usage_rollup  # noqa: F401 — same, for the rollup engine patch
    import app.services.scheduler  # noqa: F401 — same, for the job-claim engine patch
    import app.services.guardrails  # noqa: F401 — same, for the settings patch
    import app.services.client_rules as client_rules  # same, for the engine patch
    import app.services.client_mail  # noqa: F401 — same, for the mail job's engine patch
    import app.services.ip_allowlist as ip_allowlist  # same, for the engine / settings patches
    from contextlib import ExitStack

    import app.services.auth_throttle as auth_throttle
    import app.services.overflow as overflow  # same, for the engine / settings patches
    overflow.reset()  # who is on the cloud is module state too
    ip_allowlist.reset()  # the per-worker snapshot is module state
    client_rules.reset()  # so are the client rules and their write throttles
    import app.services.client_settings as client_settings
    client_settings.reset_cache()  # and the settings file each worker caches
    import app.services.mcp_downstream as mcp_downstream
    import app.services.mcp_gateway as mcp_gateway
    import app.services.mcp_servers as mcp_servers
    mcp_servers.reset_cache()  # so is the registry of MCP servers,
    mcp_downstream.reset()  # what a worker keeps of each (tokens, catalogues, failures)
    mcp_gateway.reset()  # what Keycloak said of people's roles,
    mcp_gateway._exchange_pending = 0  # and how many token exchanges are under way
    auth_throttle.reset()  # so are failed-auth counts and locks
    app.services.concurrency.reset()  # and the leases a worker holds for its running requests
    import app.services.guardrails as guardrails
    guardrails.reset()  # and which request fields each Guardrails judge's server took or refused
    import app.services.ad_detector as ad_detector
    ad_detector.reset()  # and the refused deliveries a worker counted and has not written yet
    import app.services.tool_review_users as tool_review_users
    tool_review_users.reset()  # and whose auto mode hook a worker has on record
    from app.core import config as app_config
    app_config.reset_guardrails_file()  # and what a worker last read of guardrails.toml
    from app.core.deps import reset_key_use_cache
    reset_key_use_cache()  # and which users' key use was stamped recently
    from app.services.stats import reset_rank_cache
    reset_rank_cache()  # and the month's standings a rank is read from
    from app.services import observability
    observability._request_meta.set({})  # and the request a test began (set_request_meta) outside any request
    with ExitStack() as stack:
        for make_patch in _ALL_PATCHES:
            stack.enter_context(make_patch())
        yield
    ip_allowlist.reset()
    auth_throttle.reset()


@pytest.fixture()
def db_session():
    """Fresh DB session per test with clean tables."""
    _reset_tables()
    session = Session(_test_engine)
    yield session
    session.close()


@pytest.fixture()
def test_user(db_session: Session) -> User:
    user = User(
        username="testuser",
        api_key="sk-testkey123",
        daily_limit_usd=100.0,
        is_admin=False,
        is_disabled=False,
        can_use_azure=True,   # ← default ON for tests so /azure/v1/* paths exercise normally
        can_use_bedrock=True,  # ← same for /aws/v1/*
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture()
def admin_user(db_session: Session) -> User:
    user = User(
        username="admin",
        api_key="sk-adminkey456",
        daily_limit_usd=999.0,
        is_admin=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


@pytest.fixture()
def client(db_session, test_user):
    """
    FastAPI TestClient with mocked deps.
    Access the httpx mock via client.__httpx_mock__.
    """
    from app.core.database import get_session

    app = _build_test_app()

    def _override_session():
        yield db_session

    app.dependency_overrides[get_session] = _override_session

    with TestClient(app, raise_server_exceptions=False) as tc:
        tc.__httpx_mock__ = _mock_httpx_client  # type: ignore[attr-defined]
        yield tc

    app.dependency_overrides.clear()


def earlier_today(minutes_ago: int = 5) -> datetime:
    """A moment ``minutes_ago`` minutes back that is still today in Asia/Taipei.

    Reports count local calendar days, so a plain "5 minutes ago" is yesterday
    during the first five minutes after local midnight (16:00 UTC). Tests that
    meant "spent today" failed whenever CI ran in that window. Clamp to the
    start of today."""
    from app.core.timeutil import local_day_start_utc

    return max(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago), local_day_start_utc())


def auth_header(api_key: str = "sk-testkey123") -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


@pytest.fixture
def cc001_active(monkeypatch):
    """``CC001`` as it was before it was deprecated, for the tests that use it
    to show how a check reminds and mails (a deprecated one does neither)."""
    from dataclasses import replace

    from app.services import client_checks, client_rules

    checks = tuple(replace(c, deprecated="") if c.id == "CC001" else c for c in client_checks.CHECKS)
    monkeypatch.setattr(client_checks, "ACTIVE", tuple(c for c in checks if not c.retired))
    monkeypatch.setattr(client_checks, "BY_ID", {c.id: c for c in checks})
    monkeypatch.setattr(client_rules, "_snapshot", tuple(
        client_rules._rule(c, None) for c in client_checks.ACTIVE if c.enabled))
