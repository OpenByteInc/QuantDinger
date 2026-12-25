"""Database persistence helpers for stock broker reconciliation."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.services.live_trading.fill_accounting import PENDING_ORDER_HAS_UNPOSTED_FILL
from app.utils.db import get_db_connection
from app.services.strategy_lifecycle import record_pending_order_outcome
from app.utils.logger import get_logger


logger = get_logger(__name__)
STOCK_BROKERS = ("alpaca", "tiger", "webull", "forthright")
STOCK_BROKERS_SQL = "(" + ", ".join(f"'{name}'" for name in STOCK_BROKERS) + ")"

_READ_DELAYS = {"broker_fill_sync:retry": 5, "broker_fill_sync:retry_30": 30,
                "broker_fill_sync:retry_120": 120, "broker_fill_sync:retry_900": 900}


def broker_retry_note(row, *, missing=False):
    """Pace old, unresolved submissions without delaying fresh orders or known broker IDs."""
    regular = "broker_fill_sync:retry"
    if ((not missing and row.get("exchange_id") != "forthright") or row.get("exchange_order_id")
            or not row.get("client_order_id") or row.get("dispatch_note") != "broker_fill_sync:sent"
            or "strategy_cancel_requested" in str(row.get("payload_json") or "")):
        return regular
    sent = row.get("sent_at") or row.get("processed_at") or row.get("created_at")
    if not isinstance(sent, datetime):
        return regular
    age = (datetime.now(timezone.utc) - (sent if sent.tzinfo else sent.replace(tzinfo=timezone.utc))).total_seconds()
    for threshold, delay in ((86400, 900), (3600, 120), (900, 30)):
        if age >= threshold:
            return f"{regular}_{delay}"
    return regular


_READ_DUE = " AND ".join(
    f"(COALESCE(dispatch_note, '') <> '{note}' OR updated_at < NOW() - (%s * INTERVAL '1 second')"
    + (" OR COALESCE(exchange_order_id, '') <> ''" if delay > 5 else "") + ")"
    for note, delay in _READ_DELAYS.items()
)

# Keep fee-only recovery distinct from a still-working order, even on read failure.
_BROKER_READ_STATUS = """CASE dispatch_note
    WHEN 'broker_fill_sync:filled' THEN 'filled'
    WHEN 'broker_fill_sync:cancelled' THEN 'cancelled'
    ELSE 'sent' END"""
_BROKER_READ_ELIGIBLE = f"""
    {_READ_DUE}
    AND (
        status = 'sent'
        OR (status = 'filled' AND (COALESCE(filled, 0) <= 0 OR COALESCE(avg_price, 0) <= 0))
        OR (status IN ('filled', 'cancelled') AND {PENDING_ORDER_HAS_UNPOSTED_FILL})
        OR (
            status IN ('filled', 'cancelled') AND COALESCE(filled, 0) > 0
            AND updated_at < NOW() - (%s * INTERVAL '1 second')
            AND EXISTS (
                SELECT 1 FROM qd_strategy_trades t
                WHERE t.pending_order_id = pending_orders.id
                  AND COALESCE(t.fee_status, 'pending') = 'pending'
            )
        )
    )
    AND LOWER(COALESCE(exchange_id, '')) IN {STOCK_BROKERS_SQL}
    AND (COALESCE(exchange_order_id, '') <> '' OR COALESCE(client_order_id, '') <> '')
"""


class AlpacaOrderSyncPersistenceMixin:
    def _fetch_alpaca_sent_orders(self, limit: int = 50) -> List[Dict[str, Any]]:
        try:
            try:
                stale_sec = int(self._stale_processing_sec or 0)
            except Exception:
                stale_sec = 0
            if stale_sec > 0:
                with get_db_connection() as db:
                    cur = db.cursor()
                    cur.execute(
                        f"""
                        UPDATE pending_orders
                        SET status = {_BROKER_READ_STATUS},
                            dispatch_note = 'alpaca_fill_sync:requeued_stale_sync',
                            updated_at = NOW()
                        WHERE status = 'syncing'
                          AND LOWER(COALESCE(exchange_id, '')) IN {STOCK_BROKERS_SQL}
                          AND updated_at < NOW() - (%s * INTERVAL '1 second')
                        """,
                        (stale_sec,),
                    )
                    db.commit()
                    cur.close()
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    f"""
                    SELECT *
                    FROM pending_orders
                    WHERE {_BROKER_READ_ELIGIBLE}
                    ORDER BY CASE WHEN status = 'sent' AND dispatch_note IN
                               ('forthright_order_sent', 'alpaca_order_sent', 'tiger_order_sent', 'webull_order_sent')
                               THEN 0 ELSE 1 END,
                             updated_at ASC NULLS FIRST, sent_at ASC NULLS FIRST, id ASC
                    LIMIT %s
                    """,
                    (*_READ_DELAYS.values(), int(self._fee_sync_retry_sec), int(limit)),
                )
                rows = cur.fetchall() or []
                cur.close()
            return rows
        except Exception as exc:
            logger.warning("fetch_alpaca_sent_orders failed: %s", exc)
            return []

    def _claim_alpaca_sent_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        """Atomically claim one broker order for fill or fee reconciliation."""
        if int(order_id or 0) <= 0:
            return None
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    f"""
                    UPDATE pending_orders
                    SET status = 'syncing',
                        dispatch_note = 'broker_fill_sync:' || status,
                        updated_at = NOW()
                    WHERE id = %s
                      AND {_BROKER_READ_ELIGIBLE}
                    RETURNING *
                    """,
                    (int(order_id), *_READ_DELAYS.values(), int(self._fee_sync_retry_sec)),
                )
                row = cur.fetchone()
                db.commit()
                cur.close()
            return row if isinstance(row, dict) else None
        except Exception as exc:
            logger.warning("claim_alpaca_sent_order failed: pending_id=%s err=%s", order_id, exc)
            return None

    def _release_broker_read(self, claimed: dict, *, missing=False) -> None:
        """Retry a failed status read without resubmitting or stealing a newer claim."""
        if not claimed.get("updated_at"):
            return
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"""
                UPDATE pending_orders SET status = {_BROKER_READ_STATUS}, updated_at = NOW(),
                    dispatch_note = %s
                WHERE id = %s AND status = 'syncing' AND updated_at = %s
                  AND dispatch_note IN ('broker_fill_sync:sent', 'broker_fill_sync:filled', 'broker_fill_sync:cancelled')
                """,
                (broker_retry_note(claimed, missing=missing), claimed["id"], claimed["updated_at"]),
            )
            db.commit()
            cur.close()

    def _update_alpaca_sent_order_snapshot(
        self,
        *,
        order_id: int,
        status: str,
        exchange_status: str,
        filled: float,
        avg_price: float,
        exchange_response_json: str,
        final: bool,
        fee_status: str = "pending",
        fee_source: str = "",
    ) -> None:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT * FROM pending_orders WHERE id = %s FOR UPDATE", (int(order_id),))
            previous = cur.fetchone() or {}
            # A stream event can settle the order while the REST read is in flight.
            if previous.get("status") in {"filled", "failed", "cancelled"}:
                cur.close()
                return
            # A new fee read can already own the row. Only the original claimant may release it.
            note = previous.get("dispatch_note")
            if (float(previous.get("filled") or 0) > filled
                    or note == "broker_fill_sync:filled" and status != "filled"
                    or note == "broker_fill_sync:cancelled" and status not in {"cancelled", "filled"}):
                cur.close()
                raise ValueError("broker_fill_sync_stale_snapshot")
            cur.execute(
                """
                UPDATE pending_orders
                SET status = %s,
                    last_error = CASE WHEN %s = 'failed' THEN %s ELSE '' END,
                    dispatch_note = %s,
                    filled = %s,
                    avg_price = %s,
                    fee_status = CASE
                        WHEN %s IN ('actual', 'actual_zero') THEN %s
                        ELSE fee_status
                    END,
                    fee_source = CASE
                        WHEN %s IN ('actual', 'actual_zero') THEN %s
                        ELSE fee_source
                    END,
                    exchange_response_json = %s,
                    executed_at = CASE WHEN %s THEN COALESCE(executed_at, NOW()) ELSE executed_at END,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    str(status or "sent"),
                    str(status or "sent"),
                    str(exchange_status or ""),
                    f"alpaca_fill_sync:{exchange_status or 'unknown'}",
                    float(filled or 0.0),
                    float(avg_price or 0.0),
                    str(fee_status or "pending"),
                    str(fee_status or "pending"),
                    str(fee_status or "pending"),
                    str(fee_source or ""),
                    str(exchange_response_json or ""),
                    bool(final and float(filled or 0.0) > 0),
                    int(order_id),
                ),
            )
            cur.execute(
                """
                UPDATE strategy_order_intents soi
                SET status = CASE
                        WHEN %s = 'filled' THEN 'filled'
                        WHEN %s = 'failed' THEN 'rejected'
                        WHEN %s = 'cancelled' THEN 'cancelled'
                        WHEN %s > 0 THEN 'partially_filled'
                        ELSE 'submitted'
                    END,
                    exchange_order_id = COALESCE(NULLIF(po.exchange_order_id, ''), soi.exchange_order_id),
                    updated_at = NOW()
                FROM pending_orders po
                WHERE po.id = %s
                  AND po.order_intent_id = soi.id
                """,
                (
                    str(status or "sent"),
                    str(status or "sent"),
                    str(status or "sent"),
                    float(filled or 0.0),
                    int(order_id),
                ),
            )
            if filled > 0 or exchange_status in {"new", "open", "accepted", "partially_filled", "filled"}:
                record_pending_order_outcome(cur, {**previous, "filled": filled}, accepted=True)
            elif exchange_status in {"rejected", "inactive"} and previous.get("status") not in {"failed", "cancelled", "filled"}:
                from app.services.pending_orders.error_classification import order_rejection_reason
                record_pending_order_outcome(cur, previous, accepted=False, reason=order_rejection_reason(exchange_response_json))
            db.commit()
            cur.close()
        from app.services.account_changes import publish_order_snapshot_change
        publish_order_snapshot_change(previous, status, filled)
