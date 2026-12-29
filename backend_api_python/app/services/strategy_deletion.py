"""Owner-scoped checks shared by preview, close and deletion of stopped strategies."""

import hashlib
import json

from app.services.live_trading.fill_accounting import (
    GRID_ORDER_HAS_UNPROCESSED_FILL,
    PENDING_ORDER_HAS_UNPOSTED_FILL,
)


class StrategyDeleteBlocked(Exception):
    def __init__(self, message="strategyV2.stopBeforeDelete"):
        super().__init__(message)


def lock_deletion(cur, strategy_id):
    # Serialize the final check with command enqueue and fill accounting.
    cur.execute("SELECT pg_advisory_xact_lock(7413, %s)", (strategy_id,))
    cur.execute("SELECT pg_advisory_xact_lock(248, %s)", (strategy_id,))


def load_stopped_strategy(cur, strategy_id, user_id, *, lock=False, executing_command=None):
    if lock:
        lock_deletion(cur, strategy_id)
    cur.execute(
        """SELECT id, user_id, source_version_id, status, desired_runtime_epoch, execution_mode, market_category,
                  COALESCE(NULLIF(NULLIF(exchange_config::text, '')::jsonb->>'credential_id', ''),
                           NULLIF(exchange_config::text, '')::jsonb->>'credentials_id') AS account_ref,
                  trading_config->'ai_investment' AS investment
           FROM qd_strategies_trading WHERE id = %s"""
        + (" AND user_id = %s" if user_id is not None else "")
        + (" FOR UPDATE" if lock else ""),
        (strategy_id, user_id) if user_id is not None else (strategy_id,),
    )
    strategy = cur.fetchone()
    if not strategy:
        return None
    sid = strategy["id"]
    if strategy["status"] != "stopped":
        raise StrategyDeleteBlocked()
    cur.execute(
        """SELECT 1 FROM qd_strategy_runtime_leases
           WHERE strategy_id = %s AND lease_expires_at >= NOW() LIMIT 1""", (sid,),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked()
    # An expired processing lease can be reclaimed by another worker.
    cur.execute(
        """SELECT 1 FROM qd_strategy_commands
           WHERE strategy_id = %s AND id IS DISTINCT FROM %s
             AND status IN ('pending', 'processing')
           LIMIT 1""", (sid, executing_command),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked()
    return strategy


def check_settled(cur, sid):
    # Legacy signal notifications stay 'sent'. Resting virtual orders have their own ledger.
    cur.execute(
        f"""SELECT 1 FROM pending_orders
           WHERE (strategy_id = %s OR NULLIF(payload_json, '')::jsonb ->> 'strategy_id' = %s)
             AND ((COALESCE(status, '') NOT IN ('filled','cancelled','canceled','rejected','failed','expired')
                   AND NOT (COALESCE(execution_mode, '') = 'signal' AND COALESCE(status, '') = 'sent'
                            AND COALESCE(exchange_order_id, '') = '' AND COALESCE(filled, 0) = 0))
                  OR (execution_mode = 'live' AND filled > 0 AND {PENDING_ORDER_HAS_UNPOSTED_FILL})
                  OR (execution_mode = 'live' AND status = 'filled' AND COALESCE(filled, 0) <= 0
                      AND (COALESCE(exchange_order_id, '') <> '' OR COALESCE(client_order_id, '') <> '')))
           UNION ALL SELECT 1 FROM qd_strategy_virtual_orders
           WHERE strategy_id = %s AND status NOT IN ('filled','cancelled','canceled','rejected','failed','expired')
           UNION ALL SELECT 1 FROM qd_grid_resting_orders
           WHERE strategy_id = %s AND (status NOT IN ('filled','cancelled','canceled','rejected','failed','expired')
                                        OR {GRID_ORDER_HAS_UNPROCESSED_FILL})
           UNION ALL SELECT 1 FROM strategy_order_intents i
           WHERE i.strategy_id = %s AND i.status IN ('intent_created','dispatching','submitting','queued','pending',
               'submitted','sent','partially_filled','cancel_requested')
             AND NOT EXISTS (SELECT 1 FROM pending_orders p WHERE p.strategy_id = i.strategy_id AND p.order_intent_id = i.id)
           LIMIT 1""", (sid, str(sid), sid, sid, sid),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked("strategyV2.deletePendingOrders")
    cur.execute(
        """SELECT 1 FROM qd_live_order_bindings b JOIN qd_execution_events e
             ON e.credential_id = b.credential_id AND LOWER(e.exchange_id) = LOWER(b.exchange_id)
            AND ((b.exchange_order_id <> '' AND e.exchange_order_id = b.exchange_order_id)
              OR (b.client_order_id <> '' AND e.client_order_id = b.client_order_id)
              OR EXISTS (SELECT 1 FROM qd_live_order_binding_identifiers i
                         WHERE i.binding_id = b.id AND i.identifier_value <> ''
                           AND ((i.identifier_type = 'exchange_order_id' AND i.identifier_value = e.exchange_order_id)
                             OR (i.identifier_type = 'client_order_id' AND i.identifier_value = e.client_order_id))))
           WHERE b.strategy_id = %s AND e.processed_at IS NULL LIMIT 1""", (sid,),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked("strategyV2.deletePendingOrders")


def deletion_state(cur, strategy):
    sid = strategy["id"]
    check_settled(cur, sid)
    cur.execute(
        """SELECT id, symbol, side, size::text AS size, credential_id, strategy_run_id, market_type, 'live' AS ledger
           FROM qd_strategy_positions
           WHERE strategy_id = %s AND size <> 0
             AND NOT (market_type = 'spot' AND COALESCE(position_state, 'open') = 'exit_residual')
           UNION ALL
           SELECT id, symbol, side, size::text, NULL, strategy_run_id, market_type, 'signal'
           FROM qd_strategy_virtual_positions WHERE strategy_id = %s AND size <> 0
           ORDER BY symbol, side, id""", (sid, sid),
    )
    rows = cur.fetchall() or []
    if any(r["ledger"] != strategy["execution_mode"] for r in rows):
        raise StrategyDeleteBlocked("strategyV2.deleteStateChanged")
    positions = [{"symbol": r["symbol"], "side": r["side"], "size": r["size"]} for r in rows]
    # Prices change independently of what the owner agrees to close or retain.
    identity = [sid, strategy["user_id"], strategy["desired_runtime_epoch"], strategy["execution_mode"],
                strategy["market_category"], strategy["account_ref"],
                [(r["id"], r["credential_id"], r["strategy_run_id"], r["market_type"]) for r in rows], positions]
    snapshot = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return {
        "id": sid, "positions": positions, "snapshot": snapshot,
        "execution_mode": strategy["execution_mode"],
        "can_keep": bool(rows) and strategy["execution_mode"] == "live",
    }


def check_snapshot(state, snapshot):
    if not snapshot or state["snapshot"] != snapshot:
        raise StrategyDeleteBlocked("strategyV2.deleteStateChanged")
