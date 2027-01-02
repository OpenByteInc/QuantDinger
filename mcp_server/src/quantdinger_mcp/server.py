"""QuantDinger MCP server.

This server is intentionally a thin wrapper over the QuantDinger Agent
Gateway (`/api/agent/v1`). The REST API stays the source of truth; MCP only
exposes a curated tool surface for agent clients.
"""
from __future__ import annotations

import os
import secrets
import sys
from typing import Any

import httpx
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.server import Settings as FastMCPSettings

from . import __version__
from .security import (
    assert_code_size,
    assert_indicator_code_size,
    assert_json_dict,
    consume_job_stream,
    poll_job_until_terminal,
    redact_secrets,
)
from .tool_contract import register_tool

# Registered tool names (for tests / docs drift checks).
MCP_TOOL_NAMES = (
    "get_capabilities",
    "get_strategy_command",
    "search_assets",
    "get_asset_capabilities",
    "get_fundamentals",
    "list_ai_models",
    "list_ai_usage",
    "validate_factor_expression",
    "save_custom_factor",
    "archive_custom_factor",
    "submit_factor_study",
    "list_factor_runs",
    "get_factor_run",
    "list_backtest_runs",
    "get_backtest_run",
    "get_backtest_evidence",
    "compare_backtest_runs",
    "submit_backtest_batch",
    "get_job_result",
    "get_evolution_parameter_space",
    "estimate_evolution",
    "submit_evolution",

    "whoami",
    "check_health",
    "list_markets",
    "search_symbols",
    "get_klines",
    "get_price",
    "list_strategies",
    "get_strategy",
    "runtime_overview",
    "stop_strategy",
    "place_quick_order",
    "emergency_stop_trading",
    "list_jobs",
    "get_job",
    "cancel_job",
    "wait_for_job",
    "stream_job_until_done",
    "get_indicator_authoring_contract",
    "validate_indicator_code",
    "save_indicator",
    "link_indicator_config",
    "list_indicators",
    "get_indicator",
    "create_strategy",
    "update_strategy",
    "get_strategy_authoring_contract",
    "list_strategy_templates",
    "compile_strategy_code",
    "list_strategy_sources",
    "get_strategy_source",
    "save_strategy_source",
    "list_strategy_source_versions",
    "restore_strategy_source_version",
    "submit_backtest",
    "list_portfolio_positions",
    "list_paper_orders",
    "list_universes",
    "get_universe",
    "list_universe_members",
    "list_factors",
    "get_factor",
    "submit_factor_benchmark",
    "list_watchlist",
    "add_watchlist",
    "remove_watchlist",
    "list_trading_accounts",
    "get_account_snapshot",
    "list_account_positions",
    "list_strategy_positions",
    "list_strategy_trades",
    "list_strategy_pending_orders",
    "list_agent_quick_trades",
    "list_signal_alerts",
    "create_signal_alert",
    "update_signal_alert",
    "set_signal_alert_status",
    "delete_signal_alert",
    "run_signal_alert",
)


def _env(name: str, required: bool = True) -> str:
    value = (os.environ.get(name) or "").strip()
    if not value and required:
        print(f"[quantdinger-mcp] missing required env var: {name}", file=sys.stderr)
        sys.exit(2)
    return value


def _env_float(name: str, default: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        print(f"[quantdinger-mcp] invalid {name}='{raw}', using {default}.", file=sys.stderr)
        return default


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(f"[quantdinger-mcp] invalid {name}='{raw}', using {default}.", file=sys.stderr)
        return default


def _truthy_env(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


BASE_URL = _env("QUANTDINGER_BASE_URL").rstrip("/")
AGENT_TOKEN = _env("QUANTDINGER_AGENT_TOKEN")
TIMEOUT_S = _env_float("QUANTDINGER_TIMEOUT_S", 60.0)
JOB_STREAM_MAX_EVENTS = _env_int("QUANTDINGER_MCP_JOB_STREAM_MAX_EVENTS", 200)
JOB_STREAM_MAX_SECONDS = _env_float("QUANTDINGER_MCP_JOB_STREAM_MAX_SECONDS", 300.0)
JOB_POLL_MAX_SECONDS = _env_float("QUANTDINGER_MCP_JOB_POLL_MAX_SECONDS", 300.0)
MCP_HOST = (os.environ.get("QUANTDINGER_MCP_HOST") or "127.0.0.1").strip()
MCP_PORT = _env_int("QUANTDINGER_MCP_PORT", 8000)
MCP_AUTH_TOKEN = _env("QUANTDINGER_MCP_AUTH_TOKEN", required=False)
MCP_PUBLIC_URL = _env("QUANTDINGER_MCP_PUBLIC_URL", required=False).rstrip("/")


class _StaticTokenVerifier:
    async def verify_token(self, token: str) -> AccessToken | None:
        if not MCP_AUTH_TOKEN or not secrets.compare_digest(token, MCP_AUTH_TOKEN):
            return None
        return AccessToken(
            token=token,
            client_id="quantdinger-mcp-client",
            scopes=["mcp"],
        )


def _http_auth_config() -> tuple[AuthSettings | None, _StaticTokenVerifier | None]:
    if not MCP_AUTH_TOKEN:
        return None, None
    public_url = MCP_PUBLIC_URL or f"http://127.0.0.1:{MCP_PORT}"
    return (
        AuthSettings(
            issuer_url=public_url,
            resource_server_url=public_url,
            required_scopes=["mcp"],
        ),
        _StaticTokenVerifier(),
    )


_client = httpx.Client(
    base_url=BASE_URL,
    timeout=TIMEOUT_S,
    headers={"Authorization": f"Bearer {AGENT_TOKEN}"},
)
_public_client = httpx.Client(base_url=BASE_URL, timeout=min(TIMEOUT_S, 15.0))


def _get(path: str, params: dict | None = None) -> Any:
    return _request("GET", path, params=params or {})


def _post(path: str, json: dict | None = None, headers: dict | None = None) -> Any:
    return _request("POST", path, json=json or {}, headers=headers or {})


def _patch(path: str, json: dict | None = None) -> Any:
    return _request("PATCH", path, json=json or {})


def _patch_with_headers(path: str, json: dict | None = None, headers: dict | None = None) -> Any:
    return _request("PATCH", path, json=json or {}, headers=headers or {})


def _delete(path: str, json: dict | None = None, headers: dict | None = None) -> Any:
    return _request("DELETE", path, json=json or {}, headers=headers or {})


def _idempotency_headers(key: str | None) -> dict[str, str]:
    value = str(key or "").strip()
    if not value:
        raise ValueError("idempotency_key is required for mutating tools")
    if len(value) > 120:
        raise ValueError("idempotency_key must not exceed 120 characters")
    return {"Idempotency-Key": value}


def _request(method: str, path: str, **kwargs: Any) -> Any:
    try:
        return _unwrap(_client.request(method, path, **kwargs))
    except httpx.TimeoutException:
        return {
            "error": True,
            "status": 504,
            "body": {"message": "QuantDinger Agent Gateway request timed out", "retriable": True},
        }
    except httpx.RequestError as exc:
        return {
            "error": True,
            "status": 503,
            "body": {
                "message": "QuantDinger Agent Gateway is unavailable",
                "retriable": True,
                "details": str(exc),
            },
        }


def _unwrap(r: httpx.Response) -> Any:
    try:
        body = r.json()
    except Exception:
        return {"error": True, "status": r.status_code, "text": r.text[:2000]}
    if r.status_code >= 400:
        return redact_secrets({"error": True, "status": r.status_code, "body": body})
    if isinstance(body, dict) and body.get("code") not in (None, 0, 200, "0", "200"):
        return redact_secrets({"error": True, "status": r.status_code, "body": body})
    if isinstance(body, dict) and "data" in body:
        data = body["data"]
        return redact_secrets(data) if isinstance(data, (dict, list)) else data
    return redact_secrets(body) if isinstance(body, (dict, list)) else body


_auth_settings, _token_verifier = _http_auth_config()

# The SDK declares Settings before FastMCP, which its lifespan annotation references.
FastMCPSettings.model_rebuild()
mcp = FastMCP(
    "quantdinger",
    host=MCP_HOST,
    port=MCP_PORT,
    auth=_auth_settings,
    token_verifier=_token_verifier,
    instructions=(
        "Tools for the QuantDinger self-hosted quant platform. "
        "All tools are tenant-scoped via the configured agent token. "
        "Live order placement is available only through place_quick_order with "
        "R and T scopes, verified token identity, confirm_order=true, and confirm_live_trading=true when the "
        "token is not paper-only. Server-side live trading flags still apply. "
        "Runtime overview is available, and stop_strategy can stop a tenant-owned "
        "strategy when the token has T scope. "
        "SECURITY: never log or paste the agent token; responses may include "
        "redacted (***) credential placeholders; do not attempt to recover them. "
        "INDICATOR WORKFLOW: indicators are chart-only. Use "
        "get_indicator_authoring_contract, validate_indicator_code, and "
        "save_indicator for visual indicator code. Do not backtest indicator code "
        "directly. "
        "STRATEGY WORKFLOW: executable strategies use the Strategy API V2 "
        "source-owned manifest, initialize(context), and executable-handler contract. "
        "Fetch get_strategy_authoring_contract before writing source. The source owns "
        "its universe, instrument type, frequency, direction, sizing, entries, exits, "
        "risk rules, and schedules; the run request owns initial capital and date range. "
        "Use list_strategy_templates, compile_strategy_code, and "
        "save_strategy_source before create_strategy. Source versions can be "
        "listed and restored only with explicit confirmation. submit_backtest "
        "accepts Strategy API V2 Python code. "
        "Long jobs: use wait_for_job or stream_job_until_done (bounded). "
        "Never pass natural language to backtest `code`."
    ),
)
mcp._mcp_server.version = __version__
_tool = register_tool(mcp)


# Read-class tools


@_tool
def whoami() -> Any:
    """Return the calling token's identity, scopes, and allowlists."""
    return _get("/api/agent/v1/whoami")


@_tool
def check_health() -> Any:
    """Public liveness probe (no token required). Does not expose tenant data."""
    try:
        r = _public_client.get("/api/agent/v1/health")
    except httpx.TimeoutException:
        return {"error": True, "ok": False, "status": 504, "retriable": True}
    except httpx.RequestError as exc:
        return {"error": True, "ok": False, "status": 503, "retriable": True, "details": str(exc)}
    body = _unwrap(r)
    if not isinstance(body, dict) or (
        not body.get("error") and body.get("status") != "ok" and body.get("ok") is not True
    ):
        return {"error": True, "ok": False, "status": r.status_code, "body": body}
    return body


@_tool
def list_markets() -> Any:
    """List markets the configured token is allowed to query."""
    return _get("/api/agent/v1/markets")


@_tool
def search_symbols(market: str, keyword: str = "", limit: int = 20) -> Any:
    """Find symbols in a market."""
    limit = max(1, min(100, int(limit)))
    return _get(
        f"/api/agent/v1/markets/{market}/symbols",
        params={"keyword": keyword, "limit": limit},
    )


@_tool
def get_klines(
    market: str,
    symbol: str,
    timeframe: str = "1D",
    limit: int = 300,
    before_time: int | None = None,
    exchange_id: str = "",
    market_type: str = "",
) -> Any:
    """Return OHLCV bars for a symbol."""
    limit = max(1, min(2000, int(limit)))
    params = {"market": market, "symbol": symbol, "timeframe": timeframe, "limit": limit}
    if before_time is not None:
        params["before_time"] = int(before_time)
    params.update({key: value for key, value in {"exchange_id": exchange_id, "market_type": market_type}.items() if value})
    return _get("/api/agent/v1/klines", params=params)


@_tool
def get_price(market: str, symbol: str, exchange_id: str = "", market_type: str = "") -> Any:
    """Latest price for a symbol."""
    return _get("/api/agent/v1/price", params={"market": market, "symbol": symbol, "exchange_id": exchange_id, "market_type": market_type})


@_tool
def list_strategies(limit: int = 50) -> Any:
    """List the tenant's strategies (compact projection)."""
    limit = max(1, min(200, int(limit)))
    return _get("/api/agent/v1/strategies", params={"limit": limit})


@_tool
def get_strategy(strategy_id: int) -> Any:
    """Get a strategy by id (tenant-scoped; secrets redacted)."""
    return _get(f"/api/agent/v1/strategies/{int(strategy_id)}")


@_tool
def runtime_overview(view: str = "", scope: str = "", source: str = "", window: str = "",
                     strategy_id: int | None = None, page: int | None = None,
                     symbol: str = "", market: str = "") -> Any:
    """Read-only. Omit arguments for legacy counts. view=system for cross-domain totals,
    assets for USD portfolios (scope=live/paper/both), runtime for deployed strategy health,
    orders for local strategy/quick/agent_paper records (source; window=active/recent).
    For one holding use view=assets, symbol and optional market. Filtered snapshots
    omit portfolio totals and unrelated accounts. Check coverage before inferring absence.
    Use strategy_id for runtime or strategy orders. Detail pages start at 1. Respect stale,
    incomplete and pending flags. Local orders do not confirm venue status. Check leg_counts
    even for stopped deployments. leg_examples sample up to 3 per deployment by portfolio scope.
    """
    params = {k: v for k, v in dict(view=view, scope=scope, source=source, window=window,
                                    strategy_id=strategy_id, page=page, symbol=symbol, market=market).items() if v not in ("", None)}
    if not params:
        return _get("/api/agent/v1/runtime/overview")
    result = _get("/api/agent/v1/runtime/overview", params=params)
    if isinstance(result, dict) and result.get("error"):
        return result
    # Older gateways may silently ignore query parameters and return legacy counts.
    if not view or not isinstance(result, dict) or result.get("view") != view:
        return _unsupported_snapshot()
    if symbol:
        assets = result.get("assets")
        expected = {k: params[k] for k in ("symbol", "market") if k in params}
        if not isinstance(assets, dict) or (assets.get("filter") != expected and
                not (assets.get("status") in ("pending", "not_initialized") and not assets.get("items"))):
            return _unsupported_snapshot()
    return result


def _unsupported_snapshot() -> dict:
    return {"error": True, "status": 501, "body": {
        "message": "The Agent Gateway did not confirm the requested snapshot. Update the backend and check the view and filters."
    }}


@_tool
def stop_strategy(
    strategy_id: int,
    idempotency_key: str = "",
    confirm_stop: bool = False,
) -> Any:
    """Stop one tenant-owned strategy (requires T scope and confirmation)."""
    if not confirm_stop:
        return {
            "error": True,
            "status": 400,
            "body": {
                "message": (
                    "Stopping a strategy changes runtime state. Re-call with "
                    "confirm_stop=true after explicit user approval."
                ),
            },
        }
    return _post(
        f"/api/agent/v1/strategies/{int(strategy_id)}/stop",
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def place_quick_order(
    market: str,
    symbol: str,
    side: str,
    qty: float,
    order_type: str = "market",
    limit_price: float | None = None,
    credential_id: int | None = None,
    market_type: str = "spot",
    leverage: int = 1,
    margin_mode: str | None = None,
    tp_price: float | None = None,
    sl_price: float | None = None,
    trailing_stop_pct: float | None = None,
    trailing_activation_pct: float | None = None,
    idempotency_key: str = "",
    confirm_order: bool = False,
    confirm_live_trading: bool = False,
) -> Any:
    """Place a quick order after identity verification (requires R and T scopes)."""
    if not confirm_order:
        return {
            "error": True,
            "status": 400,
            "body": {
                "message": (
                    "Order placement changes account state. Re-call with "
                    "confirm_order=true after explicit user approval."
                ),
            },
        }

    identity = _get("/api/agent/v1/whoami")
    if isinstance(identity, dict) and (identity.get("error") or identity.get("success") is False or identity.get("ok") is False):
        return identity
    if not isinstance(identity, dict) or not isinstance(identity.get("paper_only"), bool):
        return {"error": True, "status": 502,
                "body": {"message": "Unable to verify the token's paper-only status; no order was submitted."}}
    if identity["paper_only"] is False and not confirm_live_trading:
        return {
            "error": True,
            "status": 400,
            "body": {
                "message": (
                    "This Agent Token is live-capable. Re-call with "
                    "confirm_live_trading=true after explicit user approval."
                ),
            },
        }

    payload: dict[str, Any] = {
        "market": market,
        "symbol": symbol,
        "side": side,
        "qty": float(qty),
        "order_type": order_type,
        "market_type": market_type,
        "leverage": int(leverage or 1),
    }
    if limit_price is not None:
        payload["limit_price"] = float(limit_price)
    if credential_id is not None:
        payload["credential_id"] = int(credential_id)
    if margin_mode:
        payload["margin_mode"] = margin_mode
    if tp_price is not None:
        payload["tp_price"] = float(tp_price)
    if sl_price is not None:
        payload["sl_price"] = float(sl_price)
    if trailing_stop_pct is not None:
        payload["trailing_stop_pct"] = float(trailing_stop_pct)
    if trailing_activation_pct is not None:
        payload["trailing_activation_pct"] = float(trailing_activation_pct)
    headers = _idempotency_headers(idempotency_key)
    return _post("/api/agent/v1/quick-trade/orders", json=payload, headers=headers)


@_tool
def emergency_stop_trading(
    idempotency_key: str = "",
    confirm_emergency_stop: bool = False,
) -> Any:
    """Cancel agent orders best-effort and revoke all tenant T tokens."""
    if not confirm_emergency_stop:
        return {
            "error": True,
            "status": 400,
            "body": {
                "message": (
                    "The emergency stop revokes all tenant T tokens and attempts to cancel "
                    "agent-originated orders. Re-call with confirm_emergency_stop=true."
                ),
            },
        }
    return _post(
        "/api/agent/v1/quick-trade/kill-switch",
        json={"confirm": True},
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def get_job(job_id: str) -> Any:
    """Poll a previously submitted backtest job."""
    return _get(f"/api/agent/v1/jobs/{job_id}")


@_tool
def cancel_job(
    job_id: str,
    idempotency_key: str = "",
    confirm_cancel: bool = False,
) -> Any:
    """Cancel a queued/running tenant job (requires B scope and confirmation)."""
    if not confirm_cancel:
        return {
            "error": True,
            "status": 400,
            "body": {"message": "Re-call with confirm_cancel=true after explicit user approval."},
        }
    return _post(
        f"/api/agent/v1/jobs/{job_id}/cancel",
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def list_jobs(kind: str | None = None, limit: int = 50) -> Any:
    """List recent jobs for this tenant. Optional `kind` filter."""
    limit = max(1, min(200, int(limit)))
    params: dict[str, Any] = {"limit": limit}
    if kind:
        params["kind"] = kind
    return _get("/api/agent/v1/jobs", params=params)


@_tool
def wait_for_job(
    job_id: str,
    timeout_s: float | None = None,
    interval_s: float = 2.0,
) -> Any:
    """Poll a job until it succeeds/fails or timeout."""
    cap = float(timeout_s if timeout_s is not None else JOB_POLL_MAX_SECONDS)
    cap = max(5.0, min(600.0, cap))
    interval = max(0.5, min(30.0, float(interval_s)))
    return poll_job_until_terminal(
        lambda jid: _get(f"/api/agent/v1/jobs/{jid}"),
        job_id,
        timeout_s=cap,
        interval_s=interval,
    )


@_tool
def stream_job_until_done(
    job_id: str,
    since_seq: int = 0,
    max_events: int | None = None,
    max_seconds: float | None = None,
) -> Any:
    """Consume job SSE with hard caps."""
    events_cap = int(max_events if max_events is not None else JOB_STREAM_MAX_EVENTS)
    events_cap = max(1, min(500, events_cap))
    seconds_cap = float(max_seconds if max_seconds is not None else JOB_STREAM_MAX_SECONDS)
    seconds_cap = max(5.0, min(600.0, seconds_cap))
    out = consume_job_stream(
        _client,
        f"/api/agent/v1/jobs/{job_id}/stream",
        since_seq=int(since_seq or 0),
        max_events=events_cap,
        max_seconds=seconds_cap,
    )
    if isinstance(out.get("events"), list):
        out["events"] = redact_secrets(out["events"])
    if isinstance(out.get("result"), dict):
        out["result"] = redact_secrets(out["result"])
    return out


# Indicator workspace


@_tool
def get_indicator_authoring_contract() -> Any:
    """Fetch chart-only indicator I/O contract + starter Python template."""
    return _get("/api/agent/v1/indicators/authoring-contract")


@_tool
def validate_indicator_code(code: str, indicator_params: dict | None = None) -> Any:
    """Sandbox-validate chart-only indicator Python without saving."""
    assert_indicator_code_size(code)
    params = assert_json_dict("indicator_params", indicator_params)
    return _post(
        "/api/agent/v1/indicators/validate",
        json={"code": code, "indicator_params": params},
    )


@_tool
def save_indicator(
    code: str,
    name: str | None = None,
    description: str | None = None,
    indicator_id: int | None = None,
    validate: bool = True,
    idempotency_key: str = "",
) -> Any:
    """Save chart-only indicator code into the user's indicator library."""
    assert_indicator_code_size(code)
    payload: dict[str, Any] = {"code": code, "validate": validate}
    if name:
        payload["name"] = name
    if description:
        payload["description"] = description
    if indicator_id:
        payload["indicator_id"] = int(indicator_id)
    return _post(
        "/api/agent/v1/indicators",
        json=payload,
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def link_indicator_config(
    config: dict,
    idempotency_key: str = "",
) -> Any:
    """Normalize/save an indicator configuration and link its indicator id."""
    return _post(
        "/api/agent/v1/indicators/link-config",
        json={"indicator_config": assert_json_dict("config", config)},
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def list_indicators(limit: int = 50) -> Any:
    """List saved indicators for this tenant (no code bodies)."""
    limit = max(1, min(200, int(limit)))
    return _get("/api/agent/v1/indicators", params={"limit": limit})


@_tool
def get_indicator(indicator_id: int) -> Any:
    """Fetch one chart indicator including its Python source."""
    return _get(f"/api/agent/v1/indicators/{int(indicator_id)}")


# Strategy workspace


@_tool
def create_strategy(
    name: str,
    source_id: int,
    initial_capital: float,
    execution_mode: str = "signal",
    credential_id: int | None = None,
    leverage_enabled: bool = False,
    leverage: float = 1.0,
    params: dict | None = None,
    position_side: str | None = None,
    account_risk: dict | None = None,
    idempotency_key: str = "",
) -> Any:
    """Deploy one saved Strategy API V2 source in stopped state."""
    payload = {
        "name": str(name).strip(),
        "sourceId": int(source_id),
        "initialCapital": float(initial_capital),
        "executionMode": str(execution_mode),
        "credentialId": int(credential_id) if credential_id else None,
        "leverageEnabled": bool(leverage_enabled),
        "leverage": float(leverage),
        "params": assert_json_dict("params", params),
    }
    if position_side:
        payload["positionSide"] = str(position_side)
    if account_risk is not None:
        payload["accountRisk"] = assert_json_dict("account_risk", account_risk)
    return _post(
        "/api/agent/v1/strategies",
        json=payload,
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def update_strategy(strategy_id: int, patch: dict, idempotency_key: str = "") -> Any:
    """Patch the canonical deployment configuration for a strategy (scope W)."""
    body = assert_json_dict("patch", patch)
    return _patch_with_headers(
        f"/api/agent/v1/strategies/{int(strategy_id)}",
        json=body,
        headers=_idempotency_headers(idempotency_key),
    )


# Strategy API V2 source workspace


@_tool
def get_strategy_authoring_contract() -> Any:
    """Fetch the canonical Strategy API V2 runtime contract and starter Python source."""
    return _get("/api/agent/v1/strategy-sources/authoring-contract")


@_tool
def list_strategy_templates(limit: int = 20) -> Any:
    """List system Strategy API V2 templates, including starter source code."""
    limit = max(1, min(100, int(limit)))
    return _get("/api/agent/v1/strategy-sources/templates", params={"limit": limit})


@_tool
def compile_strategy_code(
    code: str | None = None,
    source_id: int | None = None,
    idempotency_key: str = "",
) -> Any:
    """Compile Strategy API V2 code and return its canonical manifest without saving."""
    payload: dict[str, Any] = {}
    if code is not None:
        assert_code_size(code, label="Strategy code")
        payload["code"] = code
    if source_id is not None:
        payload["source_id"] = int(source_id)
    if not payload:
        raise ValueError("code or source_id is required")
    return _post(
        "/api/agent/v1/strategy-sources/compile",
        json=payload,
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def list_strategy_sources(limit: int = 50) -> Any:
    """List saved Strategy API V2 sources without code bodies."""
    limit = max(1, min(200, int(limit)))
    return _get("/api/agent/v1/strategy-sources", params={"limit": limit})


@_tool
def get_strategy_source(source_id: int) -> Any:
    """Get one tenant-owned Strategy API V2 source including code."""
    return _get(f"/api/agent/v1/strategy-sources/{int(source_id)}")


@_tool
def save_strategy_source(
    name: str,
    code: str,
    description: str = "",
    source_id: int | None = None,
    template_key: str | None = None,
    param_schema: dict | None = None,
    metadata: dict | None = None,
    idempotency_key: str = "",
) -> Any:
    """Compile and save a private Strategy API V2 source, creating a version snapshot."""
    assert_code_size(code, label="Strategy code")
    payload: dict[str, Any] = {
        "name": str(name).strip(),
        "description": str(description or ""),
        "code": code,
        "param_schema": assert_json_dict("param_schema", param_schema),
        "metadata": assert_json_dict("metadata", metadata),
    }
    if template_key:
        payload["template_key"] = str(template_key)
    if source_id is None:
        return _post(
            "/api/agent/v1/strategy-sources",
            json=payload,
            headers=_idempotency_headers(idempotency_key),
        )
    return _patch_with_headers(
        f"/api/agent/v1/strategy-sources/{int(source_id)}",
        json=payload,
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def list_strategy_source_versions(source_id: int) -> Any:
    """List immutable version snapshots for one tenant-owned strategy source."""
    return _get(f"/api/agent/v1/strategy-sources/{int(source_id)}/versions")


@_tool
def restore_strategy_source_version(
    source_id: int,
    version_id: int,
    idempotency_key: str = "",
    confirm_restore: bool = False,
) -> Any:
    """Restore one source version after explicit confirmation; creates a new snapshot."""
    if not confirm_restore:
        return {
            "error": True,
            "status": 400,
            "body": {
                "message": (
                    "Restoring a source version overwrites the current draft. Re-call with "
                    "confirm_restore=true after explicit user approval."
                ),
            },
        }
    return _post(
        f"/api/agent/v1/strategy-sources/{int(source_id)}/versions/{int(version_id)}/restore",
        json={"confirm": True},
        headers=_idempotency_headers(idempotency_key),
    )


# Backtests


@_tool
def submit_backtest(
    code: str = "",
    start_date: str = "",
    end_date: str = "",
    initial_capital: float = 10000,
    commission: float = 0.0005,
    slippage: float | None = None,
    leverage_enabled: bool = False,
    leverage: float = 1.0,
    params: dict | None = None,
    idempotency_key: str = "",
    source_id: int | None = None,
    version_id: int | None = None,
    instrument_rules_snapshot_id: str = "",
) -> Any:
    """Submit a Strategy API V2 backtest; its manifest owns market data scope."""
    if code:
        assert_code_size(code, label="Strategy code")
    payload: dict[str, Any] = {
        "code": code,
        "startDate": start_date,
        "endDate": end_date,
        "initialCapital": initial_capital,
        "commission": commission,
        "leverageEnabled": bool(leverage_enabled),
        "leverage": leverage,
        "params": assert_json_dict("params", params),
    }
    if slippage is not None:
        payload["slippage"] = slippage
    if source_id is not None:
        if code:
            raise ValueError("Provide source_id or code, exclusively")
        payload.pop("code")
        payload["sourceId"] = source_id
    if version_id is not None:
        payload["versionId"] = version_id
    if instrument_rules_snapshot_id:
        payload["instrumentRulesSnapshotId"] = instrument_rules_snapshot_id
    headers = _idempotency_headers(idempotency_key)
    return _post("/api/agent/v1/backtest/run", json=payload, headers=headers)


# Portfolio (read-only)


@_tool
def list_portfolio_positions(overview: bool = False) -> Any:
    """Read manual positions. overview=True requests the live USD portfolio (unrestricted markets and instruments, scope R)."""
    if overview:
        result = _get("/api/agent/v1/portfolio/positions", params={"view": "overview"})
        return result if isinstance(result, dict) else _unsupported_snapshot()
    return _get("/api/agent/v1/portfolio/positions")


@_tool
def list_paper_orders() -> Any:
    """Recent paper orders submitted via agent trading APIs (scope R)."""
    return _get("/api/agent/v1/portfolio/paper-orders")


# Research workspace


@_tool
def get_capabilities() -> Any:
    """Discover supported research workflows, scope requirements and billing behavior."""
    return _get("/api/agent/v1/capabilities")


@_tool
def get_strategy_command(strategy_id: int, command_id: int) -> Any:
    """Poll a durable runtime command. A stopping response is not a confirmed stop."""
    return _get(f"/api/agent/v1/strategies/{int(strategy_id)}/commands/{int(command_id)}")


@_tool
def search_assets(market: str, keyword: str, limit: int = 20) -> Any:
    """Search canonical asset IDs for watchlists and product capability discovery."""
    return _get("/api/agent/v1/research/assets", params={"market": market, "keyword": keyword, "limit": limit})


@_tool
def get_asset_capabilities(asset_id: int, exchange_id: str = "") -> Any:
    """Read catalog products and venue specifications for one asset."""
    return _get(f"/api/agent/v1/assets/{int(asset_id)}/capabilities", params={"exchange_id": exchange_id})


@_tool
def get_fundamentals(market: str, symbol: str, as_of: str = "") -> Any:
    """Read a persisted equity snapshot with provenance, availability and freshness; no synchronization."""
    return _get("/api/agent/v1/fundamentals", params={"market": market, "symbol": symbol, "as_of": as_of})


@_tool
def list_ai_models() -> Any:
    """Read enabled model IDs and actual token rates without provider credentials."""
    return _get("/api/agent/v1/billing/ai-models")


@_tool
def list_ai_usage(page: int = 1, page_size: int = 20) -> Any:
    """Read this user's paginated AI usage and settled charges; does not invoke AI."""
    return _get("/api/agent/v1/billing/ai-usage", params={"page": page, "page_size": page_size})


@_tool
def validate_factor_expression(expression: str, default_params: dict | None = None) -> Any:
    """Validate a custom factor expression and return fields, dependencies and warmup."""
    return _post("/api/agent/v1/research/custom-factors/validate",
                 json={"expression": expression, "defaultParams": assert_json_dict("default_params", default_params)})


@_tool
def save_custom_factor(name: str, expression: str, idempotency_key: str,
                       default_params: dict | None = None, description: str = "",
                       direction_hint: str = "neutral") -> Any:
    """Save an owned custom factor to the same library as the web laboratory; no strategy generation."""
    return _post("/api/agent/v1/research/custom-factors",
                 json={"name": name, "expression": expression, "description": description,
                       "directionHint": direction_hint, "defaultParams": assert_json_dict("default_params", default_params)},
                 headers=_idempotency_headers(idempotency_key))


@_tool
def archive_custom_factor(factor_id: int, idempotency_key: str, confirm_archive: bool = False) -> Any:
    """Archive an owned factor after explicit user authorization. Historical research remains readable."""
    if not confirm_archive:
        return {"error": True, "message": "confirm_archive=true is required"}
    return _delete(f"/api/agent/v1/research/custom-factors/{int(factor_id)}", headers=_idempotency_headers(idempotency_key))


@_tool
def submit_factor_study(universe_id: int, factors: list[dict], start_date: str, end_date: str,
                        idempotency_key: str, frequency: str = "1d", groups: int = 5,
                        holding_period: int = 5, commission: float = 0.0005, slippage: float = 0.0005,
                        evaluation_mode: str = "full", combine: bool = False,
                        neutralize_industry: bool = False) -> Any:
    """Submit 1–40 factors. Each definition has factorId, optional factorParams, direction (+1/-1), weight.

    One factor runs an individual study; multiple factors compare on shared data. combine=true also
    evaluates their weighted combination. Single-factor studies use full evaluation. Results persist
    in web history. No AI call or automatic strategy creation. Use jobs to poll or cancel.
    """
    return _post("/api/agent/v1/research/factor-studies", json={
        "universeId": universe_id, "factors": factors, "startDate": start_date, "endDate": end_date,
        "frequency": frequency, "groups": groups, "holdingPeriod": holding_period,
        "commission": commission, "slippage": slippage, "evaluationMode": evaluation_mode,
        "combine": combine, "neutralizeIndustry": neutralize_industry,
    }, headers=_idempotency_headers(idempotency_key))


@_tool
def list_factor_runs(limit: int = 20, offset: int = 0) -> Any:
    """Read saved factor history, including studies run from the web UI."""
    return _get("/api/agent/v1/research/factor-runs", params={"limit": limit, "offset": offset})


@_tool
def get_factor_run(run_id: int, section: str = "summary", limit: int = 50, offset: int = 0) -> Any:
    """Read an owned factor result. Summary lists available sections; arrays are paginated."""
    return _get(f"/api/agent/v1/research/factor-runs/{int(run_id)}", params={"section": section, "limit": limit, "offset": offset})


@_tool
def list_backtest_runs(limit: int = 20, offset: int = 0, source_id: int | None = None,
                       strategy_id: int | None = None, symbol: str = "", market: str = "",
                       timeframe: str = "", start_date: str = "", end_date: str = "",
                       created_from: str = "", created_to: str = "") -> Any:
    """Filter owned history. start/end select overlapping backtest dates; created_from/to are inclusive creation dates. No execution or charge."""
    params = {"limit": limit, "offset": offset}
    params.update({key: value for key, value in {
        "source_id": source_id, "strategy_id": strategy_id, "symbol": symbol, "market": market,
        "timeframe": timeframe, "start_date": start_date, "end_date": end_date,
        "created_from": created_from, "created_to": created_to,
    }.items() if value is not None and value != ""})
    return _get("/api/agent/v1/backtest/runs", params=params)


@_tool
def get_backtest_evidence(run_id: int, include_source: bool = False) -> Any:
    """Read frozen parameters, costs, manifest, coverage, data hashes and execution assumptions. Opt into source code; old records may report unavailable. No AI or charge."""
    return _get(f"/api/agent/v1/backtest/runs/{int(run_id)}/evidence",
                params={"include_source": "true" if include_source else "false"})


@_tool
def compare_backtest_runs(run_ids: list[int], baseline_id: int | None = None, sort_by: str = "return") -> Any:
    """Compare 2–20 owned saved runs with metrics, deltas and comparability flags. First ID is default baseline; sort by return, sharpe or drawdown. No execution or charge."""
    if not 2 <= len(run_ids) <= 20 or len(set(run_ids)) != len(run_ids) or any(value <= 0 for value in run_ids):
        raise ValueError("run_ids must contain 2 to 20 distinct positive IDs")
    if sort_by not in {"return", "sharpe", "drawdown"} or (baseline_id is not None and baseline_id not in run_ids):
        raise ValueError("Invalid baseline_id or sort_by")
    params = {"run_ids": ",".join(str(value) for value in run_ids), "sort_by": sort_by}
    if baseline_id is not None:
        params["baseline_id"] = baseline_id
    return _get("/api/agent/v1/backtest/compare", params=params)


@_tool
def submit_backtest_batch(candidates: list[dict], start_date: str, end_date: str,
                           idempotency_key: str, code: str = "", source_id: int | None = None,
                           version_id: int | None = None, params: dict | None = None,
                           initial_capital: float = 10000, commission: float = 0.0005,
                           slippage: float = 0.0005, leverage_enabled: bool = False, leverage: float = 1,
                           sort_by: str = "return", instrument_rules_snapshot_id: str = "") -> Any:
    """Submit 1–20 explicit parameter objects on shared data/dates/costs, with no platform AI. Each overrides params; first candidate is baseline. Charges ordinary backtest price per candidate. Returns a job ID; read ranking via get_job_result and evidence via saved run IDs. Failed/cancelled batches refund unfinished candidates; completed candidates retain their charge and saved history."""
    if not 1 <= len(candidates) <= 20:
        raise ValueError("candidates must contain 1 to 20 parameter objects")
    if sort_by not in {"return", "sharpe", "drawdown"}:
        raise ValueError("Invalid sort_by")
    payload = {"candidates": [assert_json_dict("candidate", value) for value in candidates],
               "startDate": start_date, "endDate": end_date, "params": assert_json_dict("params", params),
               "initialCapital": initial_capital, "commission": commission, "slippage": slippage,
               "leverageEnabled": leverage_enabled, "leverage": leverage, "sortBy": sort_by}
    if source_id is not None:
        if code:
            raise ValueError("Provide source_id or code, exclusively")
        payload["sourceId"] = source_id
    else:
        assert_code_size(code, label="Strategy code")
        payload["code"] = code
    if version_id is not None:
        payload["versionId"] = version_id
    if instrument_rules_snapshot_id:
        payload["instrumentRulesSnapshotId"] = instrument_rules_snapshot_id
    return _post("/api/agent/v1/backtest/batch", json=payload, headers=_idempotency_headers(idempotency_key))


@_tool
def get_backtest_run(run_id: int, section: str = "summary", limit: int = 50, offset: int = 0) -> Any:
    """Read saved metrics or a named paginated result section. Summary lists the available sections."""
    return _get(f"/api/agent/v1/backtest/runs/{int(run_id)}", params={"section": section, "limit": limit, "offset": offset})


@_tool
def get_job_result(job_id: str, section: str = "summary", limit: int = 50, offset: int = 0) -> Any:
    """Read compact job evidence or paginated candidates/curves. Summary lists section names."""
    return _get(f"/api/agent/v1/jobs/{job_id}/result", params={"section": section, "limit": limit, "offset": offset})


@_tool
def get_evolution_parameter_space(source_id: int) -> Any:
    """Read declared tunable parameters and constraints for an owned strategy source."""
    return _get("/api/agent/v1/research/evolution/parameter-space", params={"source_id": source_id})


@_tool
def estimate_evolution(source_id: int, start_date: str, end_date: str, parameter_space: list[dict],
                       config: dict | None = None) -> Any:
    """Validate parameter domains; estimate actual candidate/backtest budget without AI or backtests.

    config supports method (ai/random/grid/tpe), trials, objective (return/drawdown/balanced),
    evaluationMode (full/segmented). Returns sourceHash to bind a later submission.
    """
    return _post("/api/agent/v1/research/evolution/estimate", json={
        "sourceId": source_id, "startDate": start_date, "endDate": end_date,
        "parameterSpace": parameter_space, "config": assert_json_dict("config", config),
    })


@_tool
def submit_evolution(source_id: int, start_date: str, end_date: str, parameter_space: list[dict],
                     idempotency_key: str, config: dict | None = None, source_hash: str = "",
                     initial_capital: float = 10000, commission: float = 0.0005, slippage: float = 0.0005,
                     goal: str = "", locale: str = "en-US", allow_ai_billing: bool = False) -> Any:
    """Queue bounded strategy evolution using the web engine. Default: TPE, full selected period.

    Estimate first. AI method requires explicit allow_ai_billing after the user authorizes metered
    AI usage; random/grid/TPE do not invoke AI or charge evolution credits. The source is hash-bound.
    Poll/cancel through jobs. This never saves candidate parameters or starts trading automatically.
    """
    return _post("/api/agent/v1/research/evolution", json={
        "sourceId": source_id, "sourceHash": source_hash, "startDate": start_date, "endDate": end_date,
        "parameterSpace": parameter_space, "config": assert_json_dict("config", config),
        "initialCapital": initial_capital, "commission": commission, "slippage": slippage,
        "goal": goal, "locale": locale, "allowAiBilling": allow_ai_billing,
    }, headers=_idempotency_headers(idempotency_key))


@_tool
def list_universes() -> Any:
    """List visible point-in-time universes."""
    return _get("/api/agent/v1/research/universes")


@_tool
def get_universe(universe_id: int) -> Any:
    """Get universe metadata."""
    return _get(f"/api/agent/v1/research/universes/{int(universe_id)}")


@_tool
def list_universe_members(
    universe_id: int,
    as_of: str | None = None,
    limit: int = 200,
    cursor: int = 0,
) -> Any:
    """Resolve universe members as of an optional YYYY-MM-DD date."""
    params: dict[str, Any] = {
        "limit": max(1, min(500, int(limit))),
        "cursor": max(0, int(cursor)),
    }
    if as_of:
        params["as_of"] = as_of
    return _get(f"/api/agent/v1/research/universes/{int(universe_id)}/members", params=params)


@_tool
def list_factors(category: str = "", factor_type: str = "") -> Any:
    """List registered technical and fundamental factor definitions."""
    return _get(
        "/api/agent/v1/research/factors",
        params={"category": category, "factor_type": factor_type},
    )


@_tool
def get_factor(factor_id: str) -> Any:
    """Get one factor definition and parameter schema."""
    return _get(f"/api/agent/v1/research/factors/{factor_id}")


@_tool
def submit_factor_benchmark(
    universe_id: int,
    factor_ids: list[str],
    start_date: str,
    end_date: str,
    idempotency_key: str,
    frequency: str = "1d",
    groups: int = 5,
    holding_period: int = 5,
    commission: float = 0.0005,
    slippage: float = 0.0005,
    neutralize_industry: bool = False,
    train_fraction: float = 0.6,
    false_discovery_rate: float = 0.1,
    minimum_abs_oos_ic: float = 0.02,
) -> Any:
    """Submit a multi-factor out-of-sample benchmark job."""
    cleaned = list(dict.fromkeys(str(item).strip() for item in factor_ids if str(item).strip()))
    if len(cleaned) < 2:
        raise ValueError("factor_ids must contain at least two unique factors")
    return _post(
        "/api/agent/v1/research/factor-benchmarks",
        json={
            "universeId": int(universe_id),
            "factors": [{"factorId": factor_id} for factor_id in cleaned],
            "startDate": start_date,
            "endDate": end_date,
            "frequency": frequency,
            "groups": max(2, min(10, int(groups))),
            "holdingPeriod": max(1, int(holding_period)),
            "commission": max(0.0, float(commission)),
            "slippage": max(0.0, float(slippage)),
            "neutralizeIndustry": bool(neutralize_industry),
            "trainFraction": min(0.8, max(0.5, float(train_fraction))),
            "falseDiscoveryRate": min(0.5, max(0.001, float(false_discovery_rate))),
            "minimumAbsOosIc": max(0.0, float(minimum_abs_oos_ic)),
        },
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def list_watchlist(limit: int = 100, cursor: int = 0) -> Any:
    """List the tenant watchlist."""
    return _get(
        "/api/agent/v1/research/watchlist",
        params={"limit": max(1, min(500, int(limit))), "cursor": max(0, int(cursor))},
    )


@_tool
def add_watchlist(
    market: str = "",
    symbol: str = "",
    idempotency_key: str = "",
    name: str = "",
    exchange_id: str = "",
    market_type: str = "",
    asset_id: int | None = None,
) -> Any:
    """Add a catalog asset by asset_id, or resolve an exact legacy market/symbol."""
    return _post(
        "/api/agent/v1/research/watchlist",
        json={
            **({"asset_id": asset_id} if asset_id is not None else {}),
            "market": market,
            "symbol": symbol,
            "name": name,
            "exchange_id": exchange_id,
            "market_type": market_type,
        },
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def remove_watchlist(
    market: str = "",
    symbol: str = "",
    idempotency_key: str = "",
    confirm_remove: bool = False,
    asset_id: int | None = None,
) -> Any:
    """Remove a watchlist symbol after confirmation."""
    if not confirm_remove:
        return {"error": True, "status": 400, "body": {"message": "confirm_remove=true is required"}}
    return _delete(
        "/api/agent/v1/research/watchlist",
        json={"market": market, "symbol": symbol, **({"asset_id": asset_id} if asset_id is not None else {})},
        headers=_idempotency_headers(idempotency_key),
    )


# Broker and execution observations


@_tool
def list_trading_accounts() -> Any:
    """List safe broker credential metadata; never returns secrets."""
    return _get("/api/agent/v1/trading/accounts")


@_tool
def get_account_snapshot(credential_id: int) -> Any:
    """Fetch live positions and open orders for an owned credential."""
    return _get(f"/api/agent/v1/trading/accounts/{int(credential_id)}/snapshot")


@_tool
def list_account_positions(credential_id: int, market_type: str = "") -> Any:
    """Read the locally mirrored broker-account positions."""
    params = {"market_type": market_type} if market_type else None
    return _get(f"/api/agent/v1/trading/accounts/{int(credential_id)}/positions", params=params)


@_tool
def list_strategy_positions(strategy_id: int) -> Any:
    """Read positions for one tenant strategy."""
    return _get(f"/api/agent/v1/trading/strategies/{int(strategy_id)}/positions")


@_tool
def list_strategy_trades(strategy_id: int, limit: int = 50, cursor: int = 0) -> Any:
    """Read cursor-paginated strategy fills."""
    return _get(
        f"/api/agent/v1/trading/strategies/{int(strategy_id)}/trades",
        params={"limit": max(1, min(200, int(limit))), "cursor": max(0, int(cursor))},
    )


@_tool
def list_strategy_pending_orders(strategy_id: int, limit: int = 50, cursor: int = 0) -> Any:
    """Read cursor-paginated pending orders for one strategy."""
    return _get(
        f"/api/agent/v1/trading/strategies/{int(strategy_id)}/pending-orders",
        params={"limit": max(1, min(200, int(limit))), "cursor": max(0, int(cursor))},
    )


@_tool
def list_agent_quick_trades(limit: int = 50, cursor: int = 0) -> Any:
    """Read quick trades created by Agent Gateway."""
    return _get(
        "/api/agent/v1/trading/quick-trades",
        params={"limit": max(1, min(200, int(limit))), "cursor": max(0, int(cursor))},
    )


# Notification automation


@_tool
def list_signal_alerts(limit: int = 50, cursor: int = 0) -> Any:
    """List indicator signal-alert tasks (scope N)."""
    return _get(
        "/api/agent/v1/notifications/signal-alerts",
        params={"limit": max(1, min(200, int(limit))), "cursor": max(0, int(cursor))},
    )


@_tool
def create_signal_alert(payload: dict, idempotency_key: str = "") -> Any:
    """Create an indicator signal-alert task."""
    return _post(
        "/api/agent/v1/notifications/signal-alerts",
        json=assert_json_dict("payload", payload),
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def update_signal_alert(task_id: int, payload: dict, idempotency_key: str = "") -> Any:
    """Update an owned signal-alert task."""
    return _patch_with_headers(
        f"/api/agent/v1/notifications/signal-alerts/{int(task_id)}",
        json=assert_json_dict("payload", payload),
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def set_signal_alert_status(
    task_id: int,
    status: str,
    idempotency_key: str = "",
) -> Any:
    """Pause or resume a signal-alert task."""
    return _post(
        f"/api/agent/v1/notifications/signal-alerts/{int(task_id)}/status",
        json={"status": status},
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def delete_signal_alert(
    task_id: int,
    idempotency_key: str = "",
    confirm_delete: bool = False,
) -> Any:
    """Delete a signal-alert task after confirmation."""
    if not confirm_delete:
        return {"error": True, "status": 400, "body": {"message": "confirm_delete=true is required"}}
    return _delete(
        f"/api/agent/v1/notifications/signal-alerts/{int(task_id)}",
        headers=_idempotency_headers(idempotency_key),
    )


@_tool
def run_signal_alert(
    task_id: int,
    idempotency_key: str = "",
    confirm_delivery: bool = False,
) -> Any:
    """Evaluate an alert immediately; may deliver notifications."""
    if not confirm_delivery:
        return {"error": True, "status": 400, "body": {"message": "confirm_delivery=true is required"}}
    return _post(
        f"/api/agent/v1/notifications/signal-alerts/{int(task_id)}/run",
        json={"confirm": True},
        headers=_idempotency_headers(idempotency_key),
    )


_TRANSPORTS = {"stdio", "sse", "streamable-http"}


def _resolve_transport() -> str:
    raw = (os.environ.get("QUANTDINGER_MCP_TRANSPORT") or "stdio").strip().lower()
    if raw in ("http", "streaming-http", "streamable_http"):
        raw = "streamable-http"
    if raw not in _TRANSPORTS:
        print(
            f"[quantdinger-mcp] unknown transport '{raw}'. "
            f"Expected one of: {sorted(_TRANSPORTS)} (or http/streaming-http alias).",
            file=sys.stderr,
        )
        sys.exit(2)
    return raw


def _apply_http_settings_from_env() -> None:
    host = (os.environ.get("QUANTDINGER_MCP_HOST") or "").strip()
    port_raw = (os.environ.get("QUANTDINGER_MCP_PORT") or "").strip()
    settings = getattr(mcp, "settings", None)
    if settings is None:
        return
    if host:
        try:
            settings.host = host
        except Exception:
            pass
    if port_raw:
        try:
            settings.port = int(port_raw)
        except Exception:
            print(
                f"[quantdinger-mcp] invalid QUANTDINGER_MCP_PORT='{port_raw}', ignoring.",
                file=sys.stderr,
            )


def _validate_network_security(transport: str) -> None:
    if transport == "stdio":
        return
    host = str(getattr(getattr(mcp, "settings", None), "host", MCP_HOST) or "").strip().lower()
    loopback = host in {"127.0.0.1", "localhost", "::1", "[::1]"}
    if MCP_AUTH_TOKEN:
        if len(MCP_AUTH_TOKEN) < 32:
            print(
                "[quantdinger-mcp] QUANTDINGER_MCP_AUTH_TOKEN must be at least 32 characters.",
                file=sys.stderr,
            )
            sys.exit(2)
        if secrets.compare_digest(MCP_AUTH_TOKEN, AGENT_TOKEN):
            print(
                "[quantdinger-mcp] inbound MCP auth token must differ from the Agent Gateway token.",
                file=sys.stderr,
            )
            sys.exit(2)
        if not loopback:
            if not MCP_PUBLIC_URL.lower().startswith("https://") and not _truthy_env(
                "QUANTDINGER_MCP_ALLOW_HTTP"
            ):
                print(
                    "[quantdinger-mcp] non-loopback authenticated MCP requires an HTTPS "
                    "QUANTDINGER_MCP_PUBLIC_URL. Set QUANTDINGER_MCP_ALLOW_HTTP=true only "
                    "behind a trusted TLS-terminating private proxy.",
                    file=sys.stderr,
                )
                sys.exit(2)
        return
    if loopback:
        return
    if _truthy_env("QUANTDINGER_MCP_ALLOW_INSECURE_HTTP"):
        print(
            "[quantdinger-mcp] WARNING: unauthenticated MCP HTTP is enabled on a non-loopback host.",
            file=sys.stderr,
        )
        return
    print(
        "[quantdinger-mcp] refusing unauthenticated MCP HTTP on a non-loopback host. "
        "Set QUANTDINGER_MCP_AUTH_TOKEN or explicitly set "
        "QUANTDINGER_MCP_ALLOW_INSECURE_HTTP=true behind a trusted private proxy.",
        file=sys.stderr,
    )
    sys.exit(2)


def main() -> None:
    """Entrypoint."""
    transport = _resolve_transport()
    if transport in ("sse", "streamable-http"):
        _apply_http_settings_from_env()
        _validate_network_security(transport)
    mcp.run(transport=transport)


if __name__ == "__main__":
    main()
