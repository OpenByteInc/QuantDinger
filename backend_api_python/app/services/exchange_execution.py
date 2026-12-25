"""
Exchange execution helpers (local deployment).

This module provides helpers for resolving exchange configs and safe logging.

This module resolves encrypted credential references and normalizes broker
configuration before the pending-order worker selects a live adapter.
"""

from __future__ import annotations

import json
from typing import Any, Dict

from app.utils.db import get_db_connection
from app.utils.db_postgres import order_step_connection
from app.utils.logger import get_logger
from app.utils.credential_crypto import decrypt_credential_blob
from app.services.live_trading.capabilities import canonical_exchange_id, supported_crypto_exchange_ids

logger = get_logger(__name__)


def _safe_json_loads(value: Any, default: Any) -> Any:
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str):
        return default
    s = value.strip()
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default


# Map exchange_id -> implied market_category, used as a safety net so we never
# silently route stock strategies through the crypto data source just
# because `market_category` was missing from the row.
#
# Keep this list in sync with:
#   - app/services/live_trading/factory.py::create_client
#   - app/services/pending_order_worker.py::_execute_live_order validation
#   - app/services/strategy.py validators (create / update / batch_create)
_EXCHANGE_TO_MARKET: Dict[str, str] = {
    "ibkr": "USStock",
    "alpaca": "USStock",  # Alpaca primarily for US stocks; crypto is opt-in via market_category override
}
_CRYPTO_EXCHANGES = supported_crypto_exchange_ids()


def _infer_market_category_from_exchange(exchange_id: str) -> str:
    """
    Best-effort inference when market_category is missing on a strategy row.

    Returns 'Crypto' as the legacy default only if exchange_id is empty or unknown.
    """
    eid = canonical_exchange_id(exchange_id)
    if not eid:
        return "Crypto"
    if eid in _EXCHANGE_TO_MARKET:
        return _EXCHANGE_TO_MARKET[eid]
    if eid in _CRYPTO_EXCHANGES:
        return "Crypto"
    return "Crypto"


def mask_secret(s: str, keep: int = 4) -> str:
    """Return a masked representation of a secret for safe logs."""
    if not s:
        return ""
    s = str(s)
    if len(s) <= keep * 2:
        return s[: max(1, keep)] + "***"
    return f"{s[:keep]}...{s[-keep:]}"


def safe_exchange_config_for_log(cfg: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(cfg, dict):
        return {}
    from app.services.live_trading.partner_attribution import (
        redact_partner_attribution,
        strip_partner_config,
    )

    out = redact_partner_attribution(strip_partner_config(cfg))
    for key in ("private_key", "privateKey", "trade_password", "tradePassword"):
        if key in out:
            out[key] = "[redacted]"
    for k in ["api_key", "secret_key", "passphrase", "apiKey", "secret", "password"]:
        if k in out and out.get(k):
            out[k] = mask_secret(str(out.get(k)))
    return out


def load_strategy_configs(strategy_id: int) -> Dict[str, Any]:
    """Load strategy config fields needed for live execution."""
    with order_step_connection(get_db_connection, single_statement=True) as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, user_id, symbol, exchange_config, trading_config, market_type,
                   leverage, execution_mode, market_category, status
            FROM qd_strategies_trading
            WHERE id = %s
            """,
            (int(strategy_id),),
        )
        row = cur.fetchone()
        cur.close()

    if not row:
        raise LookupError("strategyV2.strategyNotFound")

    exchange_config = _safe_json_loads(row.get("exchange_config"), {})
    trading_config = _safe_json_loads(row.get("trading_config"), {})

    market_type = (row.get("market_type") or exchange_config.get("market_type") or "swap").strip()
    leverage = float(row.get("leverage") or trading_config.get("leverage") or exchange_config.get("leverage") or 1.0)
    execution_mode = (row.get("execution_mode") or "signal").strip().lower()

    # market_category MUST come from the strategy row; if it's empty (legacy or
    # corrupt rows), infer from exchange_id rather than silently defaulting to
    # Crypto; otherwise an equity symbol could be sent to a crypto venue.
    raw_mc = (row.get("market_category") or "").strip()
    if raw_mc:
        market_category = raw_mc
    else:
        ex_id = ""
        if isinstance(exchange_config, dict):
            ex_id = str(exchange_config.get("exchange_id") or exchange_config.get("exchangeId") or "").strip().lower()
        market_category = _infer_market_category_from_exchange(ex_id)
        logger.warning(
            "Strategy %s has empty market_category — inferred '%s' from exchange_id=%r. "
            "Please re-save the strategy with an explicit market_category to silence this warning.",
            strategy_id, market_category, ex_id,
        )

    user_id = int(row.get("user_id") or 1)

    row_symbol = str(row.get("symbol") or "").strip()
    tc_symbol = str((trading_config or {}).get("symbol") or "").strip()
    symbol = row_symbol or tc_symbol

    return {
        "strategy_id": int(strategy_id),
        "user_id": user_id,
        "symbol": symbol,
        "exchange_config": exchange_config if isinstance(exchange_config, dict) else {},
        "trading_config": trading_config if isinstance(trading_config, dict) else {},
        "market_type": market_type,
        "leverage": leverage,
        "execution_mode": execution_mode,
        "market_category": market_category,
        "status": str(row.get("status") or "").strip().lower(),
    }


def _load_credential_config(credential_id: int, user_id: int = 1) -> Dict[str, Any]:
    """Load credential JSON from qd_exchange_credentials (Fernet via SECRET_KEY)."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT exchange_id, encrypted_config
            FROM qd_exchange_credentials
            WHERE id = %s AND user_id = %s
            """,
            (int(credential_id), int(user_id)),
        )
        row = cur.fetchone() or {}
        cur.close()
    raw = row.get("encrypted_config")
    try:
        plain = decrypt_credential_blob(raw)
    except ValueError as e:
        logger.warning(f"decrypt credential_id={credential_id}: {e}")
        return {}
    config = _safe_json_loads(plain, {}) or {}
    if not isinstance(config, dict):
        config = {}
    exchange_id = str(row.get("exchange_id") or "").strip().lower()
    if exchange_id:
        config.setdefault("exchange_id", exchange_id)
    return config


def resolve_exchange_config(exchange_config: Dict[str, Any], user_id: int = 1) -> Dict[str, Any]:
    """
    Resolve exchange config.

    Supports:
    - direct inline config: {exchange_id, api_key, secret_key, passphrase?}
    - credential reference: {credential_id: 123, ...overrides}
    """
    if not isinstance(exchange_config, dict):
        return {}

    merged: Dict[str, Any] = {}
    credential_id = exchange_config.get("credential_id") or exchange_config.get("credentials_id")
    try:
        if credential_id:
            base = _load_credential_config(int(credential_id), user_id=user_id)
            if isinstance(base, dict):
                merged.update(base)
    except Exception as e:
        logger.warning(f"Failed to load credential_id={credential_id}: {e}")

    from app.services.live_trading.partner_attribution import strip_partner_config

    credential_owned_keys = {
        "exchange_id", "exchangeId", "exchange",
        "api_key", "apiKey", "secret_key", "secret", "passphrase", "password",
        "environment", "network", "env", "gateway_environment",
        "market_scope", "marketScope",
        "enable_demo_trading", "enableDemoTrading", "simulated_trading", "simulatedTrading",
        "use_testnet", "is_testnet", "isTestnet", "sandbox", "paper_trading", "paperTrading",
        "base_url", "baseUrl", "futures_base_url", "futuresBaseUrl",
    }

    if merged.get("exchange_id") == "forthright":
        credential_owned_keys.update({"trade_password", "tradePassword", "trade_authorization"})

    # Overlay strategy-level settings, excluding credential-owned and revenue fields.
    for k, v in strip_partner_config(exchange_config).items():
        if credential_id and k in credential_owned_keys:
            continue
        if v is None:
            continue
        if isinstance(v, str) and not v.strip():
            continue
        merged[k] = v

    return merged


def coalesce_exchange_config_from_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Build a single exchange_config dict from all common payload shapes.

    Historical clients (and some UI flows) put ``exchange_id`` / ``credential_id``
    on the request root or inside ``trading_config`` instead of ``exchange_config``.
    ``TradingExecutor._live_crypto_kline_params`` already reads trading_config as
    a fallback at runtime; create/update must do the same so live strategies
    validate and persist the broker binding correctly.
    """
    if not isinstance(payload, dict):
        return {}

    raw_ex = payload.get("exchange_config")
    ex_cfg: Dict[str, Any] = dict(raw_ex) if isinstance(raw_ex, dict) else {}

    tc = payload.get("trading_config")
    trading_config = tc if isinstance(tc, dict) else {}

    from app.services.live_trading.factory import merge_root_exchange_config_overlay

    ex_cfg = merge_root_exchange_config_overlay(root=payload, exchange_config=ex_cfg)

    def _first_str(*candidates: Any) -> str:
        for c in candidates:
            if c is None:
                continue
            s = str(c).strip()
            if s:
                return s
        return ""

    if not _first_str(ex_cfg.get("exchange_id"), ex_cfg.get("exchangeId"), ex_cfg.get("exchange")):
        hit = _first_str(
            trading_config.get("exchange_id"),
            trading_config.get("exchangeId"),
            trading_config.get("exchange"),
            payload.get("exchange_id"),
            payload.get("exchangeId"),
            payload.get("exchange"),
        )
        if hit:
            ex_cfg["exchange_id"] = hit

    if not _first_str(ex_cfg.get("credential_id"), ex_cfg.get("credentials_id")):
        cred = _first_str(
            trading_config.get("credential_id"),
            trading_config.get("credentials_id"),
            payload.get("credential_id"),
            payload.get("credentials_id"),
        )
        if cred:
            ex_cfg["credential_id"] = cred

    return ex_cfg

