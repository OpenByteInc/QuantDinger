"""Serialize live starts and credential removal across all execution adapters."""

ACCOUNT_REF = """COALESCE(NULLIF(strategy.exchange_config->>'credential_id', ''),
                          NULLIF(strategy.exchange_config->>'credentials_id', ''))"""
MISSING_ACCOUNT = f"""(strategy.execution_mode = 'live'
    AND ({ACCOUNT_REF} IS NOT NULL OR COALESCE(strategy.exchange_config->>'exchange_id','') = '')
    AND NOT EXISTS (SELECT 1 FROM qd_exchange_credentials c
                    WHERE c.user_id = strategy.user_id AND c.id::text = {ACCOUNT_REF}))"""

ACTIVE_ORDERS = """('pending','processing','open','sent','syncing','unknown','reconciling',
                    'submitted','partial','partially_filled','cancel_pending','submitting','new')"""


def lock_account(cur, user_id, credential_id, *, removing=False):
    lock = "UPDATE" if removing else "KEY SHARE"
    cur.execute(f"SELECT id FROM qd_exchange_credentials WHERE user_id = %s AND id = %s FOR {lock}",
                (int(user_id), int(credential_id)))
    return bool(cur.fetchone())


def account_in_use(cur, user_id, credential_id, *, strategy_id=None):
    """Run after locking the account for removal or the strategy for reassignment."""
    from app.services.live_trading.fill_accounting import (
        GRID_ORDER_HAS_UNPROCESSED_FILL, PENDING_ORDER_HAS_UNPOSTED_FILL,
    )

    cur.execute(f"""
        WITH target AS (SELECT %s::int AS uid, %s::int AS cid, %s::int AS sid),
        bound AS (
            SELECT strategy.id, strategy.status FROM qd_strategies_trading strategy, target t
            WHERE strategy.user_id = t.uid AND strategy.execution_mode = 'live'
              AND ((t.sid IS NULL AND {ACCOUNT_REF} = t.cid::text) OR strategy.id = t.sid)
        )
        SELECT 1 FROM target t WHERE
            EXISTS (SELECT 1 FROM bound b WHERE b.status = 'running'
                    OR EXISTS (SELECT 1 FROM qd_strategy_runtime_leases l
                               WHERE l.strategy_id = b.id AND l.lease_expires_at >= NOW())
                    OR EXISTS (SELECT 1 FROM qd_strategy_commands c WHERE c.strategy_id = b.id
                               AND c.status IN ('pending','processing')))
         OR EXISTS (SELECT 1 FROM qd_strategy_positions p WHERE p.user_id = t.uid AND p.size <> 0
                    AND NOT (COALESCE(p.market_type, '') = 'spot' AND p.position_state = 'exit_residual' AND p.tradable_size = 0)
                    AND ((t.sid IS NULL AND p.credential_id = t.cid) OR p.strategy_id IN (SELECT id FROM bound)))
         OR EXISTS (SELECT 1 FROM pending_orders WHERE user_id = t.uid AND execution_mode = 'live'
                    AND ((t.sid IS NULL AND credential_id = t.cid) OR strategy_id IN (SELECT id FROM bound))
                    AND (status IN {ACTIVE_ORDERS} OR (
                         status IN ('filled', 'cancelled')
                         AND (COALESCE(exchange_order_id, '') <> '' OR COALESCE(client_order_id, '') <> '')
                         AND ((filled > 0 AND {PENDING_ORDER_HAS_UNPOSTED_FILL})
                              OR (status = 'filled' AND COALESCE(filled, 0) <= 0)))))
         OR EXISTS (SELECT 1 FROM strategy_order_intents i JOIN bound b ON b.id = i.strategy_id
                    WHERE i.status IN ('intent_created', 'dispatching', 'submitting', 'queued', 'pending',
                                       'submitted', 'sent', 'partially_filled', 'cancel_requested') AND NOT EXISTS (
                        SELECT 1 FROM pending_orders p WHERE p.order_intent_id = i.id AND p.strategy_id = i.strategy_id))
         OR EXISTS (SELECT 1 FROM qd_grid_resting_orders g JOIN bound b ON b.id = g.strategy_id
                    WHERE g.status IN {ACTIVE_ORDERS} OR {GRID_ORDER_HAS_UNPROCESSED_FILL})
         OR EXISTS (SELECT 1 FROM qd_quick_trades q
                    CROSS JOIN LATERAL (SELECT COALESCE(q.raw_result->'_quick_trade', q.raw_result) AS meta) trade
                    WHERE t.sid IS NULL AND q.user_id = t.uid AND q.credential_id = t.cid
                      AND (q.status IN {ACTIVE_ORDERS}
                           OR meta->>'protection_status' = 'dispatching'
                           OR (q.filled_amount > 0 AND meta->>'protection_status' = 'pending_fill')
                           OR (meta->>'protection_status' = 'attached'
                               AND q.filled_amount > GREATEST(0, CASE
                                   WHEN jsonb_typeof(meta->'protected_filled_qty') = 'number'
                                   THEN (meta->>'protected_filled_qty')::numeric ELSE 0 END) + 1e-8)))
    """, (int(user_id), int(credential_id), strategy_id))
    return bool(cur.fetchone())
