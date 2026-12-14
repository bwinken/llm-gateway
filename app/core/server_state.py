"""
Global httpx.AsyncClient manager and per-server health cache.

Five clients:
  - `_client`         — used for vLLM downstreams (internal LAN, no proxy)
  - `_health_client`  — used ONLY by the background health checker. A health
                        probe sharing `_client` competes for the same
                        connection pool as user traffic, so pool exhaustion
                        (many long-lived streams) makes every probe fail with
                        PoolTimeout and flips all servers to DOWN even though
                        the containers are healthy.
  - `_azure_client`   — used for Azure OpenAI; routed through a corporate
                        HTTP proxy when AZURE_HTTP_PROXY is set.
  - `_bedrock_client` — used for AWS Bedrock; same convention with
                        BEDROCK_HTTP_PROXY / BEDROCK_INSECURE.
  - `_judge_client`   — DLP's judge model (app/services/dlp.py).
                        Deliberately WITHOUT the phase-timing event hooks: a
                        judge call is not the request's downstream, so it
                        must not stamp `upstream_*` marks. Its time shows up
                        in `gateway_overhead_ms` (and as the verdict's
                        `latency_ms`).

Keeping them separate means internal vLLM traffic never goes through the
corporate proxy, while external cloud calls can when the deployment needs it.
The cloud clients also keep idle connections far longer than the shared one
(CLOUD_KEEPALIVE_EXPIRY_S): a TLS handshake over the WAN — plus a CONNECT
through the proxy — costs hundreds of ms, and agentic clients routinely pause
longer than httpx's 5 s default between turns.
"""

from __future__ import annotations

import os

import httpx

from app.services.observability import UPSTREAM_EVENT_HOOKS

_client: httpx.AsyncClient | None = None
_health_client: httpx.AsyncClient | None = None
_azure_client: httpx.AsyncClient | None = None
_bedrock_client: httpx.AsyncClient | None = None
_judge_client: httpx.AsyncClient | None = None
# Shared-client pool size, kept for utilization reporting (pool_snapshot).
_client_max_connections: int = 0
_health_cache: dict[str, bool] = {}
# Per-vLLM-server load snapshot scraped from /metrics, keyed by base_url.
# Each value is {"running": int, "waiting": int}. Absent when the server's
# /metrics endpoint is unreachable or disabled.
_metrics_cache: dict[str, dict[str, int]] = {}


def _make_cloud_client(proxy: str, insecure: bool) -> httpx.AsyncClient:
    # retries=1 covers connection ESTABLISHMENT only (httpx never re-sends a
    # request that already went out), so a transient TCP blip costs one silent
    # reconnect instead of a user-visible 502.
    # Idle connections are kept for CLOUD_KEEPALIVE_EXPIRY_S (default 30 s,
    # below the cloud load balancers' own idle timeouts) instead of httpx's
    # 5 s, so the next turn of a conversation reuses the TLS session.
    transport_kwargs: dict = dict(
        retries=1,
        limits=httpx.Limits(
            max_connections=_env_int("CLOUD_MAX_CONNECTIONS", 200),
            max_keepalive_connections=_env_int("CLOUD_MAX_KEEPALIVE_CONNECTIONS", 100),
            keepalive_expiry=float(_env_int("CLOUD_KEEPALIVE_EXPIRY_S", 30)),
        ),
        verify=not insecure,
    )
    if proxy:
        transport_kwargs["proxy"] = proxy
    return httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
        transport=httpx.AsyncHTTPTransport(**transport_kwargs),
        event_hooks=UPSTREAM_EVENT_HOOKS,
    )


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


async def init_client() -> None:
    global _client, _health_client, _azure_client, _bedrock_client, _judge_client
    global _client_max_connections
    # Each in-flight streaming request holds one pool connection for its whole
    # duration (minutes, for agentic clients), so the pool must be sized for
    # peak concurrent streams — not average request rate. Downstreams are
    # internal LAN servers, so idle capacity is cheap.
    _client_max_connections = _env_int("DOWNSTREAM_MAX_CONNECTIONS", 1000)
    # retries=1 on the transport retries CONNECTION ESTABLISHMENT only — a
    # request that was already sent is never replayed — so a transient TCP
    # blip on the LAN costs one silent reconnect instead of a 502.
    # The event hooks stamp per-request phase timing (observability); the
    # health client below has none, its probes belong to no request.
    _client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
        transport=httpx.AsyncHTTPTransport(
            retries=1,
            limits=httpx.Limits(
                max_connections=_client_max_connections,
                max_keepalive_connections=_env_int("DOWNSTREAM_MAX_KEEPALIVE_CONNECTIONS", 100),
            ),
        ),
        event_hooks=UPSTREAM_EVENT_HOOKS,
    )
    # Dedicated health-probe client: its pool must never be starved by user
    # traffic, so a probe failure always means the downstream itself is bad.
    _health_client = httpx.AsyncClient(
        timeout=httpx.Timeout(5.0),
        limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        follow_redirects=True,
    )
    # Dedicated Azure client, routed through a corporate HTTP proxy when
    # AZURE_HTTP_PROXY is set (inline credentials allowed:
    # http://user:pass@host:port) and with SSL verification disabled when
    # AZURE_INSECURE=true (a corporate TLS-inspecting proxy that re-signs
    # certificates with an untrusted CA).
    _azure_client = _make_cloud_client(
        os.getenv("AZURE_HTTP_PROXY", "").strip(), _env_flag("AZURE_INSECURE"),
    )

    # Dedicated Bedrock client — same convention as Azure above.
    _bedrock_client = _make_cloud_client(
        os.getenv("BEDROCK_HTTP_PROXY", "").strip(), _env_flag("BEDROCK_INSECURE"),
    )

    # DLP's judge client: per-call deadlines come from [dlp].timeout_s
    # (dlp.py); the client-level timeout is only a backstop. No event hooks
    # (see the module docstring). GUARDRAIL_MAX_CONNECTIONS is the setting's
    # name from before the judge was DLP's: still read, so a tuned pool stays.
    _judge_client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=5.0),
        transport=httpx.AsyncHTTPTransport(
            retries=1,
            limits=httpx.Limits(
                max_connections=_env_int("DLP_MAX_CONNECTIONS", _env_int("GUARDRAIL_MAX_CONNECTIONS", 200)),
                max_keepalive_connections=50,
            ),
        ),
    )


async def close_client() -> None:
    global _client, _health_client, _azure_client, _bedrock_client, _judge_client
    if _client is not None:
        await _client.aclose()
        _client = None
    if _health_client is not None:
        await _health_client.aclose()
        _health_client = None
    if _azure_client is not None:
        await _azure_client.aclose()
        _azure_client = None
    if _bedrock_client is not None:
        await _bedrock_client.aclose()
        _bedrock_client = None
    if _judge_client is not None:
        await _judge_client.aclose()
        _judge_client = None


def get_client() -> httpx.AsyncClient:
    if _client is None:
        raise RuntimeError("httpx client not initialised – call init_client() first")
    return _client


def get_health_client() -> httpx.AsyncClient:
    """Return the dedicated health-probe client.

    Falls back to the shared client when uninitialised (tests patch
    `get_client` and never call `init_client`).
    """
    if _health_client is not None:
        return _health_client
    return get_client()


def pool_snapshot() -> dict[str, int] | None:
    """Best-effort view of the shared client's connection pool utilization.

    Reads httpcore internals, so any layout change just returns None instead
    of breaking the caller. `in_use` counts non-idle connections (each one is
    an in-flight downstream request, typically a long-lived stream).
    """
    if _client is None:
        return None
    try:
        pool = _client._transport._pool  # httpcore.AsyncConnectionPool
        conns = list(pool.connections)
        in_use = sum(1 for c in conns if not c.is_idle())
        return {
            "connections": len(conns),
            "in_use": in_use,
            "max": _client_max_connections,
        }
    except Exception:
        return None


def get_azure_client() -> httpx.AsyncClient:
    """Return the dedicated Azure-bound client (proxied when AZURE_HTTP_PROXY
    is set). Falls back to the shared client when uninitialised."""
    if _azure_client is not None:
        return _azure_client
    return get_client()


def get_bedrock_client() -> httpx.AsyncClient:
    """Return the dedicated Bedrock-bound client (same convention as
    ``get_azure_client``)."""
    if _bedrock_client is not None:
        return _bedrock_client
    return get_client()


def get_judge_client() -> httpx.AsyncClient:
    """Return the client DLP's judge is called with. Falls back to the health
    client (also hook-free) when uninitialised; tests patch this getter."""
    if _judge_client is not None:
        return _judge_client
    return get_health_client()


def set_alive(base_url: str, alive: bool) -> None:
    _health_cache[base_url] = alive


def mark_down(base_url: str) -> None:
    """Request-layer circuit break: a connect attempt to this server just
    failed, so flip it DOWN immediately instead of letting requests 502 for
    up to a full health-check interval. The next successful probe (or a
    request-layer recovery) flips it back UP."""
    _health_cache[base_url] = False


def is_alive(base_url: str) -> bool:
    return _health_cache.get(base_url, False)


def set_metrics(base_url: str, metrics: dict[str, int] | None) -> None:
    """Store (or clear) the load snapshot for a vLLM server.

    Pass None to drop the entry — used when /metrics is unreachable so the
    dashboard falls back to a plain ONLINE/DOWN indicator.
    """
    if metrics is None:
        _metrics_cache.pop(base_url, None)
    else:
        _metrics_cache[base_url] = metrics


def get_metrics(base_url: str) -> dict[str, int] | None:
    """Return the latest load snapshot for a vLLM server, or None."""
    return _metrics_cache.get(base_url)


def prune_cache(active_urls: set[str]) -> None:
    """Remove cache entries for base_urls no longer in MODEL_ROUTING."""
    stale = [url for url in _health_cache if url not in active_urls]
    for url in stale:
        del _health_cache[url]
    stale_metrics = [url for url in _metrics_cache if url not in active_urls]
    for url in stale_metrics:
        del _metrics_cache[url]


def all_health() -> dict[str, bool]:
    return dict(_health_cache)
