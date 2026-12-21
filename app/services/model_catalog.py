"""The models an account can see, with what each costs and whether it is up.

Shared by the dashboard (``dashboard_view``) and the account endpoints
(``GET /v1/status``, ``GET /v1/usage``) so both show the same models, at the
same prices, in the same order (``model_order``).
"""

from __future__ import annotations

from typing import Any

from app.core import config
from app.core.server_state import get_metrics, is_alive
from app.models.schema import User
from app.services import model_fallback, reasoning_effort
from app.services.model_order import catalog_key, positions, type_rank, unknown_key

# ``usage_logs.backend`` → the name the account endpoints use (``/v1/me``).
BACKEND_NAMES: dict[str, str] = {"vllm": "onprem", "azure": "azure", "bedrock": "aws"}
BACKEND_ORDER: tuple[str, ...] = ("vllm", "azure", "bedrock")



def _price_source(entry: dict, model_type: str, pricing_map: dict) -> dict:
    """The dict a model's prices are read from, by billing's rule: the entry
    itself when it carries both ``input_price_per_1m`` and
    ``output_price_per_1m``, else ``[pricing.<type>]``, else ``_default``.
    The cache prices come from the same dict, never from a mix of two."""
    if "input_price_per_1m" in entry and "output_price_per_1m" in entry:
        return entry
    return pricing_map.get(model_type) or pricing_map.get("_default") or {}


def resolve_prices(entry: dict, model_type: str, pricing_map: dict) -> tuple[float, float]:
    """(input, output) USD per 1M tokens for a model entry.

    Same priority as billing's ``_calc_cost``: per-model override (both
    ``input_price_per_1m`` and ``output_price_per_1m`` present) → per-type
    ``[pricing.<type>]`` → ``_default`` — so what a page shows is exactly
    what the request will be billed at.
    """
    p = _price_source(entry, model_type, pricing_map)
    return float(p.get("input_price_per_1m", 0.0)), float(p.get("output_price_per_1m", 0.0))


# The prompt-cache prices, as ``_calc_cost_breakdown`` reads them.
CACHE_PRICE_KEYS: tuple[str, ...] = ("cached_input_price_per_1m", "cache_write_input_price_per_1m")


def resolve_cache_prices(entry: dict, model_type: str, pricing_map: dict) -> dict[str, float]:
    """The prompt-cache prices a model's requests are billed at, USD per 1M
    tokens: ``cached_input_price_per_1m`` (cache reads) and
    ``cache_write_input_price_per_1m`` (cache writes), from the same dict as
    ``resolve_prices``. A key is left out when no price is set: those tokens
    are then billed at the input price, as billing does."""
    p = _price_source(entry, model_type, pricing_map)
    out: dict[str, float] = {}
    for key in CACHE_PRICE_KEYS:
        try:
            if p.get(key) is not None:
                out[key] = float(p[key])
        except (TypeError, ValueError):
            continue
    return out


def model_extras(entry: dict, model_type: str, pricing_map: dict) -> dict[str, Any]:
    """What an account is told about a model beyond its input and output
    price: the prompt-cache prices (``resolve_cache_prices``) and, when the
    model declares them, the reasoning-effort levels it takes and the ones
    the gateway sends as another level (``reasoning_effort.effort_summary``,
    the request path's own reading of the declaration). Keys without a value
    are left out. One function for the dashboard's model cards and
    ``GET /v1/status``."""
    extras: dict[str, Any] = dict(resolve_cache_prices(entry, model_type, pricing_map))
    extras.update(reasoning_effort.effort_summary(entry))
    return extras


def hidden_cloud_backends(user: User) -> frozenset[str]:
    """Cloud backends this user may not use: nothing of them is shown (spend
    columns, Cost by Model rows, model tables), even when spend from before
    an admin revoked access remains. On the web UI an admin by the sign-in (the
    token's scope, carried in ``user.is_admin`` by ``get_web_user``) sees
    everything; an API-key caller is never one."""
    hidden = set()
    if not (user.can_use_azure or user.is_admin):
        hidden.add("azure")
    if not (user.can_use_bedrock or user.is_admin):
        hidden.add("bedrock")
    return frozenset(hidden)


def visible_usage_rows(rows: list[dict], user: User) -> list[dict]:
    """The usage rows an account is shown: not those of a cloud backend it
    may not use (``hidden_cloud_backends``), except peak-overflow rows, which
    the gateway put there and which are on the account's bill."""
    hidden = hidden_cloud_backends(user)
    return [r for r in rows if r["backend"] not in hidden or r.get("overflow")]


def catalog_keys(
    snapshots: dict[str, dict[str, dict]], pricing_map: dict, order: dict[str, dict[str, int]],
) -> dict[tuple[str, str], tuple]:
    """``(backend, alias) -> catalog_key`` for every configured model, hidden
    ones included (their past usage still has to sort sensibly).
    ``snapshots`` is ``{backend: {alias: entry}}``, ``order`` the
    ``[display_order]`` positions per backend."""
    keys: dict[tuple[str, str], tuple] = {}
    for backend, snapshot in snapshots.items():
        for alias, entry in snapshot.items():
            in_price, out_price = resolve_prices(entry, entry.get("type", "llm"), pricing_map)
            keys[(backend, alias)] = catalog_key(alias, order[backend].get(alias), in_price + out_price)
    return keys


def usage_row_key(row: dict, catalog: dict[tuple[str, str], tuple]) -> tuple:
    """Where a usage row (``model``, ``type``, ``backend``) sits within its
    backend: by type, then the catalog order, models no longer configured
    last. The same place the model has in the model tables."""
    return (
        type_rank(row["type"]),
        catalog.get((row["backend"], row["model"])) or unknown_key(row["model"]),
        # A model's peak-overflow row sits right under its own.
        bool(row.get("overflow")),
    )


def sort_usage_rows(rows: list[dict], catalog: dict[tuple[str, str], tuple] | None = None) -> list[dict]:
    """Usage rows (``model``, ``type``, ``backend`` as ``usage_logs`` spells
    it) in the order every page lists models: the backends in turn (on-prem,
    Azure, Bedrock, then any other), and within each ``usage_row_key``."""
    catalog = current_catalog_keys() if catalog is None else catalog
    extra = sorted({r["backend"] for r in rows} - set(BACKEND_ORDER))
    rank = {name: index for index, name in enumerate((*BACKEND_ORDER, *extra))}
    return sorted(rows, key=lambda r: (rank[r["backend"]], usage_row_key(r, catalog)))


def _snapshots() -> dict[str, dict[str, dict]]:
    return {
        "vllm": config.get_model_routing_snapshot(),
        "azure": config.get_azure_models_snapshot(),
        "bedrock": config.get_bedrock_models_snapshot(),
    }


def _positions() -> dict[str, dict[str, int]]:
    return {
        backend: positions(aliases)
        for backend, aliases in config.get_display_order_snapshot().items()
    }


def current_catalog_keys() -> dict[tuple[str, str], tuple]:
    """``catalog_keys`` for the configuration as it is now."""
    return catalog_keys(_snapshots(), config.get_pricing_snapshot(), _positions())


def usable_models(user: User) -> list[dict[str, Any]]:
    """Every configured model ``user`` may ask for, hidden entries included
    (a hidden model is left out of the lists but answers by name): ``id``,
    ``backend``, ``type`` and ``display_name`` when declared. Cloud backends
    without access are left out, as a request for them is served elsewhere.
    No order; for what to show, use ``visible_models``."""
    hidden = hidden_cloud_backends(user)
    rows: list[dict[str, Any]] = []
    for backend, snapshot in _snapshots().items():
        if backend in hidden:
            continue
        for alias, entry in snapshot.items():
            row: dict[str, Any] = {"id": alias, "backend": BACKEND_NAMES[backend], "type": entry.get("type", "llm")}
            if entry.get("display_name"):
                row["display_name"] = entry["display_name"]
            rows.append(row)
    return rows


def fallback_target(alias: str) -> str | None:
    """The on-prem model that serves requests for ``alias`` while its server
    is down, by the request path's own rule (``model_fallback.pick``, with
    the types the endpoints for that model accept). None when no stand-in is
    up, or when it is a hidden model (its name is not for accounts to see).
    """
    routing = config.get_model_routing_snapshot()
    entry = routing.get(alias)
    if entry is None:
        return None
    picked = model_fallback.pick(
        alias,
        model_fallback.allowed_types_for(entry.get("type", "llm")),
        routing,
        dict(config.FALLBACK_MAP),
        is_alive,
    )
    if not picked:
        return None
    target, route, how = picked
    if how == "best_effort" or target == alias or route.get("hidden"):
        return None
    return target


def visible_models(user: User) -> list[dict[str, Any]]:
    """Every model ``user`` can see, in display order: on-prem first, then
    the cloud backends the account may use; hidden entries left out.

    Each row has ``id``, ``backend`` (``onprem`` / ``azure`` / ``aws``),
    ``type``, ``state`` and the billed prices (the prompt-cache prices when
    set), plus the metadata the config declares
    (``config._MODEL_METADATA_KEYS``, as ``/v1/models`` passes it: display
    name, context window, capability flags) and the reasoning-effort levels
    when declared (``model_extras``).
    ``state`` is ``up`` / ``down`` for on-prem servers (the health loop's
    view, per worker), with ``running`` / ``waiting`` when the server's
    ``/metrics`` answered, and ``unchecked`` for cloud models, which the
    gateway does not probe. A ``down`` row names ``falls_back_to``, the model
    its requests go to meanwhile, when one is up and not hidden
    (``fallback_target``). No value is ever None: absent keys are omitted.
    """
    pricing_map = config.get_pricing_snapshot()
    order = _positions()
    hidden = hidden_cloud_backends(user)
    rows: list[dict[str, Any]] = []
    for backend, snapshot in _snapshots().items():
        if backend in hidden:
            continue
        found: list[tuple[tuple, dict[str, Any]]] = []
        for alias, entry in snapshot.items():
            if entry.get("hidden"):
                continue
            model_type = entry.get("type", "llm")
            in_price, out_price = resolve_prices(entry, model_type, pricing_map)
            row: dict[str, Any] = {
                "id": alias,
                "backend": BACKEND_NAMES[backend],
                "type": model_type,
            }
            if backend == "vllm":
                base_url = entry["base_url"]
                row["state"] = "up" if is_alive(base_url) else "down"
                if row["state"] == "down":
                    target = fallback_target(alias)
                    if target:
                        row["falls_back_to"] = target
                load = get_metrics(base_url) or {}
                for key in ("running", "waiting"):
                    if load.get(key) is not None:
                        row[key] = int(load[key])
            else:
                row["state"] = "unchecked"
            for key in config._MODEL_METADATA_KEYS:
                if entry.get(key) not in (None, ""):
                    row[key] = entry[key]
            row["input_price_per_1m"] = in_price
            row["output_price_per_1m"] = out_price
            row.update(model_extras(entry, model_type, pricing_map))
            sort_key = (
                type_rank(model_type),
                catalog_key(alias, order[backend].get(alias), in_price + out_price),
            )
            found.append((sort_key, row))
        found.sort(key=lambda item: item[0])
        rows.extend(row for _, row in found)
    return rows
