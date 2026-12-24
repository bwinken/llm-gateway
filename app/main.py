"""
FastAPI application entry point.

Lifespan: DB init, global httpx client, background health checks.
Middleware: CORS + cross-site request guard (app/core/browser_security.py).
Router mounting: health_api, web_ui, dashboard, auth_api, v1_api, account_api, azure_api, aws_api, mcp_api, webhooks_api, hooks_api, admin.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.templating import Jinja2Templates

from app.core.api_versions import GATEWAY_VERSION
from app.core import api_token
from app.core.auth import AccountDisabledError
from app.core.browser_security import add_browser_security
from app.core.config import APP_TITLE, get_site_links, setup_page_enabled
from app.core.database import init_db
from app.core.logger import logger
from app.core.server_state import close_client, init_client
from app.core import static_assets
from app.routers import (
    account_api, admin, auth_api, aws_api, azure_api, dashboard, health_api, hooks_api, mcp_api, v1_api, web_ui,
    webhooks_api,
)
from app.services import mcp_gateway, metrics, on_behalf_lookup
from app.services.health import health_check_loop

_templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))
# disabled.html extends base.html, which renders the admin-editable site
# links (support bot / install guide) — same global as the router templates.
_templates.env.globals["get_site_links"] = get_site_links
_templates.env.globals["setup_page_enabled"] = setup_page_enabled
_templates.env.globals["static_url"] = static_assets.static_url


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("Starting {}...", APP_TITLE)
    # Sign-in without its realm (or a .env still naming another provider) stops the start.
    from app.core.auth import check_sso_settings
    check_sso_settings()
    # The MCP gateway (beta): says whether it is served. Never stops the start.
    mcp_gateway.log_status()
    # API tokens (a Keycloak token in the API key's place): the same, one line.
    api_token.log_status()
    # A user an application names who has no account yet, asked at Keycloak: the same.
    on_behalf_lookup.log_status()
    # Changes in the directory, posted by its change detector: the same.
    from app.services import ad_detector, ad_detector_roles
    ad_detector.log_status()
    ad_detector_roles.log_status()
    init_db()
    await init_client()

    # Initialise Langfuse observability (no-op when LANGFUSE_* unset).
    from app.services.observability import get_langfuse
    get_langfuse()
    # Prometheus metrics (no-op unless METRICS_ENABLED).
    metrics.startup()

    # Concurrency leases: clear the ones left by workers that died without
    # releasing (e.g. SIGKILLed mid-stream during a restart) BEFORE serving,
    # so their users aren't counted as busy; then keep renewing/sweeping.
    from app.services.concurrency import lease_heartbeat_loop, sweep_safely
    await asyncio.to_thread(sweep_safely)
    lease_task = asyncio.create_task(lease_heartbeat_loop())

    # Roll closed days of usage_logs into usage_daily (reports read it).
    # Every worker runs it; an advisory lock lets one do each day.
    from app.services.usage_rollup import rollup_loop
    rollup_task = asyncio.create_task(rollup_loop())

    # Periodic jobs that used to be systemd timers. Every worker runs the
    # loops; a claim in scheduled_jobs lets one worker run each interval.
    from app.services.anomaly_scan import SCAN_JOB
    from app.services.scheduler import job_loop, refresh_loop
    from app.services.usage_retention import RETENTION_JOB
    from app.services import client_mail, client_rules, offboarding, status_probe, unused_keys, weekly_reports
    job_tasks = [
        asyncio.create_task(job_loop(job))
        for job in (
            SCAN_JOB, RETENTION_JOB, client_mail.MAIL_JOB, weekly_reports.JOB, offboarding.JOB, unused_keys.JOB,
            status_probe.JOB, ad_detector_roles.JOB,
        )
    ]

    # Client rules: this worker's copy of the enabled rules (a failed load
    # means no notices, never a refused request).
    await asyncio.to_thread(client_rules.refresh)
    client_rules_task = asyncio.create_task(refresh_loop(client_rules.refresh, client_rules.REFRESH_S))

    # API IP allowlist: load the rules before serving (an enforcing
    # allowlist with no snapshot would refuse everyone), then keep this
    # worker's copy fresh.
    from app.services import ip_allowlist
    await asyncio.to_thread(ip_allowlist.refresh)
    allowlist_task = asyncio.create_task(refresh_loop(ip_allowlist.refresh, ip_allowlist.REFRESH_S))

    # Peak overflow: one worker a round reads the on-prem queues and moves
    # accounts onto the cloud or back (its own, shorter tick: the health
    # loop's pace); every worker keeps its copy of who is on the cloud.
    from app.services import overflow
    job_tasks.append(asyncio.create_task(job_loop(overflow.JOB, tick=max(overflow.tick_seconds(), 5.0))))
    await asyncio.to_thread(overflow.refresh)
    overflow_task = asyncio.create_task(refresh_loop(overflow.refresh, overflow.REFRESH_S))

    # Launch background health checker
    health_task = asyncio.create_task(health_check_loop(interval=30))
    logger.info("{} ready.", APP_TITLE)

    yield

    # Shutdown
    for task in (
        health_task, lease_task, rollup_task, allowlist_task, client_rules_task, overflow_task, *job_tasks,
    ):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await close_client()
    # The MCP gateway's connections to the registered servers (none unless it was used).
    from app.services import mcp_downstream
    await mcp_downstream.aclose()
    from app.services.observability import flush_langfuse
    flush_langfuse()
    metrics.shutdown()
    logger.info("{} shut down.", APP_TITLE)


# The groups of /docs, in the order shown. Every route carries exactly one,
# its router's: the account endpoints (account_api) and the model API
# (v1_api) share the /v1 prefix but are two routers and two groups.
OPENAPI_TAGS = [
    {"name": "account", "description": "What an account can read and report about itself: budget, "
     "models, usage, service accounts, client notices (with the model changes), client settings, and what a setup tool installed. "
     "`Authorization: Bearer` with the account's API key, or with the person's SSO access token (a browser frontend, "
     "through the proxy; a tool that signed in). Always about the caller's own account: `X-On-Behalf-Of` is refused here. "
     "Never billed; what a terminal tool, a desktop window or a frontend is built against."},
    {"name": "v1", "description": "The unified inference API (OpenAI- and Anthropic-compatible): on-prem models, "
     "plus the Azure and AWS models the account may use. Also served without the /v1 prefix. By API key; where the "
     "site has switched API tokens on (`API_KEYCLOAK_TOKEN_ENABLED`, Keycloak only), also by the short-lived Keycloak "
     "access token of the person's sign-in, for their own account."},
    {"name": "azure", "description": "Azure OpenAI only (`/azure/v1`). Needs Azure access."},
    {"name": "aws", "description": "AWS Bedrock only (`/aws/v1`). Needs AWS access."},
    {"name": "auth", "description": "Sign-in for a terminal tool: an SSO token for the account's API key."},
    {"name": "mcp", "description": "The MCP gateway (beta): one MCP endpoint (`POST /mcp`) for coding agents and "
     "desktop apps, in front of the MCP servers of other applications. Signs in with a Keycloak access token issued "
     "for the gateway's own client, the one the web sign-in takes; no API key opens it. Off unless `MCP_GATEWAY_ENABLED` is on."},
    {"name": "webhooks", "description": "What other services post to the gateway (`/v1/webhooks/<sender>`): today the "
     "directory's change detector. No key and no token: the sender signs the body. Each is off unless its module "
     "is switched on."},
    {"name": "hooks", "description": "What a program on the user's machine asks the gateway at one point of its work "
     "(`/v1/hooks/<hook>`), by API key: today Claude Code's `PreToolUse` hook, whether an action of auto mode may run "
     "without asking. Off unless an admin switched it on. Never billed."},
    {"name": "health", "description": "Liveness, readiness and metrics, and the API versions the gateway serves "
     "(`GET /v1/version`: no key, the first call of a frontend or a tool released apart from the gateway), and where "
     "an MCP client signs in."},
    {"name": "web", "description": "The dashboard: its page, what only a signed-in person may do (a key in full, "
     "regenerating one, the scripts), `/` (a redirect to it) and the setup page. SSO only. The dashboard's data as JSON is the "
     "`account` group."},
    {"name": "admin", "description": "The admin pages and their API (SSO, admin scope)."},
]

app = FastAPI(
    title=APP_TITLE,
    version=GATEWAY_VERSION,
    description="High-performance API gateway for LLM/VLM/Embedding servers.",
    lifespan=lifespan,
    openapi_tags=OPENAPI_TAGS,
    # One docs page (/docs). ReDoc showed the same schema a second way, and
    # the OAuth2 redirect page serves a login flow the gateway does not have.
    redoc_url=None,
    swagger_ui_oauth2_redirect_url=None,
)

# --- Middleware ---
# CORS (any origin, never credentials) + refusal of cross-site writes to the
# cookie-authenticated Web UI / admin paths. See app/core/browser_security.py.
add_browser_security(app)
# Audit trail of Web UI / admin changes, credential reads and exports
# (app/services/audit.py). Outside the cross-site guard, so refusals are kept.
from app.services.audit import AuditMiddleware  # noqa: E402
app.add_middleware(AuditMiddleware)

# Stash request headers for the observability hook (read at the _log_usage
# seam). Pure-ASGI so the contextvar survives into streaming response bodies.
from app.services.observability import RequestMetaMiddleware  # noqa: E402
app.add_middleware(RequestMetaMiddleware)
# Open-request gauge for GET /metrics — only when METRICS_ENABLED.
if metrics.enabled():
    app.add_middleware(metrics.InFlightMiddleware)

# --- Exception handlers ---

@app.exception_handler(AccountDisabledError)
async def account_disabled_handler(request: Request, exc: AccountDisabledError):
    """Render an HTML page for browser requests, return JSON for API clients.

    Discriminates by the Accept header: if the client mentions text/html
    (browsers, dashboard) we render the styled disabled.html template;
    otherwise (curl, SDKs, AJAX with `Accept: application/json`) we return
    the plain JSON 403 the API contract expects.
    """
    accept = request.headers.get("accept", "")
    if "text/html" in accept.lower():
        return _templates.TemplateResponse(
            request,
            "disabled.html",
            {
                "request": request,
                "app_title": APP_TITLE,
                "title": "Account Disabled",
                "username": exc.username,
                "user": None,
            },
            status_code=403,
        )
    return JSONResponse(
        status_code=403,
        content={"detail": "Account disabled. Contact your administrator."},
    )


# --- Routers ---
app.include_router(health_api.router)
app.include_router(web_ui.router)
app.include_router(dashboard.router)
app.include_router(auth_api.router)
app.include_router(v1_api.router)
app.include_router(account_api.router)
app.include_router(azure_api.router)
app.include_router(aws_api.router)
app.include_router(mcp_api.router)
app.include_router(webhooks_api.router)
app.include_router(hooks_api.router)
app.include_router(admin.router)
# The pages' stylesheet, Chart.js and fonts (app/core/static_assets.py).
static_assets.mount(app)
