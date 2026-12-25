"""Keep the account view current while manual exits await explicit review."""

import time

from app.services.exchange_execution import resolve_exchange_config
from app.services.live_trading.account_positions import (
    account_position_market_type, persist_fresh_account_mirror, snapshot_rows_to_account_legs,
)
from app.services.live_trading.account_snapshot import fetch_account_snapshot
from app.services.live_trading.factory import create_client
from app.services.live_trading.position_ownership import refresh_account_ownership_from_snapshot
from app.services.strategy_runtime.exit_residuals import reconcile_spot_exit_residuals
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)


def _refresh(user_id, credential_id, positions):
    started = time.time()
    snapshot = fetch_account_snapshot(user_id=user_id, credential_id=credential_id)
    if snapshot.get("error") or snapshot.get("partial") or snapshot.get("warnings"):
        return
    venue = snapshot["exchange_id"]
    buckets = {}
    for position in positions:
        market = account_position_market_type(position["market_type"], venue)
        buckets.setdefault(market, set()).add(position["strategy_id"])
    for market, strategies in buckets.items():
        raw = snapshot.get(f"{market}_positions")
        if not isinstance(raw, list):
            continue
        rows = snapshot_rows_to_account_legs(raw, strict=True)
        if any(row["market_type"] != market for row in rows):
            continue
        persist_fresh_account_mirror(rows=rows, user_id=user_id, credential_id=credential_id,
                                     exchange_id=venue, market_type=market)
        refresh_account_ownership_from_snapshot(
            user_id=user_id, credential_id=credential_id, exchange_id=venue,
            market_type=market, account_rows=rows, snapshot_started_at=started,
        )
        if market != "spot" or venue not in {"gate", "gateio", "binance", "bitget", "bybit", "okx", "okex", "htx"}:
            continue
        config = resolve_exchange_config({"credential_id": credential_id}, user_id=user_id)
        client = create_client(config, market_type=market, user_id=user_id)
        for sid in strategies:
            reconcile_spot_exit_residuals(strategy_id=sid, exchange_id=venue, client=client, snapshot_from_cache=False)


def refresh_retained_accounts():
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""
            SELECT DISTINCT s.user_id, p.credential_id, p.strategy_id, p.market_type
            FROM qd_strategy_positions p JOIN qd_strategies_trading s ON p.strategy_id = s.id
            WHERE s.execution_mode = 'live' AND s.status IN ('stopped','paused')
              AND p.size > 0 AND p.credential_id > 0 AND p.user_id = s.user_id
              AND COALESCE(NULLIF(s.exchange_config::jsonb->>'credential_id', ''),
                           s.exchange_config::jsonb->>'credentials_id') = p.credential_id::text
              AND LOWER(p.market_type) IN ('spot','swap','hkstock','usstock')
              AND COALESCE(s.exchange_config::jsonb->>'api_family','') NOT IN ('stock','reality')
              AND NOT EXISTS (
                  SELECT 1 FROM jsonb_array_elements(
                      CASE WHEN jsonb_typeof(s.trading_config->'instrument_products') = 'array'
                           THEN s.trading_config->'instrument_products' ELSE '[]'::jsonb END) product
                  WHERE product->>'api_family' IN ('stock','reality'))
        """)
        accounts = {}
        for row in cur.fetchall():
            accounts.setdefault((row["user_id"], row["credential_id"]), []).append(row)
        cur.close()
    for (user_id, credential_id), positions in accounts.items():
        try:
            _refresh(user_id, credential_id, positions)
        except Exception:
            logger.warning("Stopped inventory check unavailable credential=%s", credential_id, exc_info=True)
