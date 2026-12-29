"""Owner-scoped checks for deleting a stopped investment deployment."""

import hashlib
import json


class StrategyDeleteBlocked(Exception):
    def __init__(self, message="strategyV2.stopBeforeDelete"):
        super().__init__(message)


def lock_deletion(cur, strategy_id):
    # Serialize the final check with command enqueue and fill accounting.
    cur.execute("SELECT pg_advisory_xact_lock(7413, %s)", (strategy_id,))
    cur.execute("SELECT pg_advisory_xact_lock(248, %s)", (strategy_id,))


def check_stopped(cur, strategy, *, executing_command=None):
    sid = strategy["id"]
    if strategy.get("status", "stopped") != "stopped":
        raise StrategyDeleteBlocked()
    cur.execute(
        """SELECT 1 FROM qd_strategy_runtime_leases
           WHERE strategy_id = %s AND lease_expires_at >= NOW() LIMIT 1""", (sid,),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked()
    cur.execute(
        """SELECT 1 FROM qd_strategy_commands
           WHERE strategy_id = %s AND id IS DISTINCT FROM %s
             AND ((status = 'processing' AND COALESCE(lease_expires_at, NOW()) >= NOW())
                  OR (status IN ('pending', 'processing') AND %s))
           LIMIT 1""", (sid, executing_command, bool(strategy.get("investment"))),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked()


def investment_state(cur, strategy):
    sid = strategy["id"]
    cur.execute(
        """SELECT 1 FROM pending_orders
           WHERE (strategy_id = %s OR NULLIF(payload_json, '')::jsonb ->> 'strategy_id' = %s)
             AND COALESCE(status, '') NOT IN ('filled','cancelled','canceled','rejected','failed','expired')
           LIMIT 1""", (sid, str(sid)),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked("strategyV2.deletePendingOrders")
    cur.execute(
        """SELECT 1 FROM qd_live_order_bindings b JOIN qd_execution_events e
             ON e.credential_id = b.credential_id AND LOWER(e.exchange_id) = LOWER(b.exchange_id)
            AND ((b.exchange_order_id <> '' AND e.exchange_order_id = b.exchange_order_id)
              OR (b.client_order_id <> '' AND e.client_order_id = b.client_order_id))
           WHERE b.strategy_id = %s AND e.processed_at IS NULL LIMIT 1""", (sid,),
    )
    if cur.fetchone():
        raise StrategyDeleteBlocked("strategyV2.deletePendingOrders")
    cur.execute(
        """SELECT id, symbol, side, size, credential_id FROM qd_strategy_positions
           WHERE strategy_id = %s AND COALESCE(position_state, 'open') <> 'exit_residual'
             AND size <> 0 ORDER BY symbol, side, id""", (sid,),
    )
    rows = cur.fetchall() or []
    positions = [{"symbol": r["symbol"], "side": r["side"], "size": str(r["size"])} for r in rows]
    # Prices change independently of what the owner agrees to close or retain.
    identity = [sid, strategy["user_id"], strategy["desired_runtime_epoch"], strategy["execution_mode"],
                strategy["market_category"], [(r["id"], r["credential_id"]) for r in rows], positions]
    snapshot = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    return {
        "id": sid, "positions": positions, "snapshot": snapshot,
        "can_keep": bool(rows) and strategy["execution_mode"] == "live"
        and strategy["market_category"] in ("USStock", "HKStock"),
    }


def check_snapshot(state, snapshot):
    if not snapshot or state["snapshot"] != snapshot:
        raise StrategyDeleteBlocked("strategyV2.deleteStateChanged")
