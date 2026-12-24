"""Recovery helpers for submitted live-order reconciliation."""

from __future__ import annotations

from typing import Any, Dict

from app.services.live_trading.fill_accounting import PENDING_ORDER_HAS_UNPOSTED_FILL
from app.services.pending_orders.alpaca_sync_persistence import STOCK_BROKERS_SQL
from app.utils.db import get_db_connection
from app.utils.logger import get_logger


logger = get_logger(__name__)


_PRIOR_STATUS = """CASE dispatch_note
    WHEN 'live_fill_sync:claim:filled' THEN 'filled'
    WHEN 'live_fill_sync:claim:cancelled' THEN 'cancelled'
    ELSE 'sent' END"""

REQUEUE_STALE_SQL = f"""
    UPDATE pending_orders
    SET status = {_PRIOR_STATUS}, dispatch_note = 'live_fill_sync:requeued_stale_sync', updated_at = NOW()
    WHERE status = 'syncing'
      AND LOWER(COALESCE(exchange_id, '')) NOT IN {STOCK_BROKERS_SQL}
      AND LOWER(COALESCE(exchange_id, '')) <> 'futu'
      AND updated_at < NOW() - (%s * INTERVAL '1 second')
"""

_FEE_PENDING = """EXISTS (
    SELECT 1 FROM qd_strategy_trades t
    WHERE t.pending_order_id = pending_orders.id
      AND COALESCE(t.fee_status, 'pending') = 'pending'
)"""

# The list and atomic claim must agree, including after another worker retries a read.
_ELIGIBLE = f"""
    (COALESCE(dispatch_note, '') <> 'live_fill_sync:retry_error'
        OR updated_at < NOW() - (%s * INTERVAL '1 second'))
    AND (
        status = 'sent'
        OR (status IN ('filled', 'cancelled') AND {PENDING_ORDER_HAS_UNPOSTED_FILL})
        OR (status = 'filled' AND COALESCE(filled, 0) <= 0 AND COALESCE(avg_price, 0) <= 0)
        OR (status = 'filled' AND COALESCE(filled, 0) > 0
            AND (COALESCE(dispatch_note, '') NOT IN ('live_fee_sync:no_fee', 'live_fee_sync:retry')
                 OR updated_at < NOW() - (%s * INTERVAL '1 second'))
            AND {_FEE_PENDING})
    )
    AND LOWER(COALESCE(exchange_id, '')) NOT IN {STOCK_BROKERS_SQL}
    AND LOWER(COALESCE(exchange_id, '')) <> 'futu'
    AND COALESCE(exchange_id, '') <> ''
    AND (COALESCE(exchange_order_id, '') <> '' OR COALESCE(client_order_id, '') <> '')
"""

FETCH_LIVE_SQL = f"""
    SELECT pending_orders.*, {_FEE_PENDING} AS fee_reconciliation_needed
    FROM pending_orders WHERE {_ELIGIBLE}
    ORDER BY CASE WHEN status = 'sent' AND dispatch_note IN
        ('live_order_sent', 'ibkr_order_sent') THEN 0 ELSE 1 END,
        updated_at ASC NULLS FIRST, sent_at ASC NULLS FIRST, id ASC
    LIMIT %s
"""

CLAIM_LIVE_SQL = f"""
    UPDATE pending_orders
    SET status = 'syncing', dispatch_note = 'live_fill_sync:claim:' || status, updated_at = NOW()
    WHERE id = %s AND {_ELIGIBLE}
    RETURNING *
"""


def restore_live_sent_order_after_sync_error(row: Dict[str, Any], exc: Exception) -> None:
    """Release a reconciliation claim so a later poll can retry it."""
    order_id = int(row.get("id") or 0)
    claimed_at = row.get("sync_claimed_at")
    if order_id <= 0 or claimed_at is None:
        return
    error = str(exc).strip() or type(exc).__name__
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"""
                UPDATE pending_orders
                SET status = {_PRIOR_STATUS},
                    dispatch_note = 'live_fill_sync:retry_error',
                    last_error = %s,
                    updated_at = NOW()
                WHERE id = %s AND status = 'syncing' AND updated_at = %s
                  AND dispatch_note IN ('live_fill_sync:claim:sent', 'live_fill_sync:claim:filled',
                                        'live_fill_sync:claim:cancelled')
                """,
                (error[:1000], order_id, claimed_at),
            )
            db.commit()
            cur.close()
    except Exception as restore_exc:
        logger.error(
            "Live fill sync recovery failed: pending_id=%s exchange=%s err=%s",
            order_id,
            row.get("exchange_id"),
            restore_exc,
            exc_info=True,
        )
