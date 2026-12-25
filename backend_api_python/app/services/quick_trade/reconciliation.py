"""Bounded, rotating Quick Trade lookups, independent of order submission."""

from app.services.pending_orders.unresolved import ClientOrderMissing, lookup_exchange_id, lookup_overdue
from app.utils.db import get_db_connection


def reconciliation_batch(after, limit, epsilon):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT *
            FROM qd_quick_trades
            WHERE (
                    status IN ('submitted', 'partially_filled')
                    OR raw_result->'_quick_trade'->>'protection_status' IN ('pending_fill', 'dispatching')
                    OR (
                        raw_result->'_quick_trade'->>'protection_status' = 'attached'
                        AND COALESCE(filled_amount, 0) > GREATEST(0, COALESCE(
                            (raw_result->'_quick_trade'->>'protected_filled_qty')::numeric, 0)) + %s
                    )
                    OR (
                        status = 'filled'
                        AND COALESCE(filled_amount, 0) > 0
                        AND COALESCE(commission_quote, 0) <= 0
                        AND COALESCE(raw_result->'_quick_trade'->>'fee_status', 'pending') = 'pending'
                    )
                  )
              AND (
                    COALESCE(exchange_order_id, '') <> ''
                    OR COALESCE(client_order_id, '') <> ''
                  )
              AND (created_at >= NOW() - INTERVAL '7 days'
                   OR status IN ('submitted','partially_filled')
                   OR raw_result->'_quick_trade'->>'protection_status' IN ('pending_fill','dispatching'))
              AND status <> 'expired'
            ORDER BY (id <= %s), id
            LIMIT %s
            """,
            (epsilon, after, int(limit)),
        )
        rows = cur.fetchall() or []
        cur.close()
    return rows


def recover_quick_order(client, row, config, metadata=None):
    """Only bind the original record. A late fill or another binding wins the race."""
    if row.get("exchange_order_id") or not row.get("client_order_id"):
        return True
    if (row.get("filled_amount") and row.get("avg_fill_price")
            and (metadata or {}).get("protection_status") in {"pending_fill", "dispatching"}):
        return True
    identity = (row["id"], row["user_id"], row["credential_id"], row["exchange_id"], row["client_order_id"])
    try:
        native = lookup_exchange_id(client, row, config)
    except ClientOrderMissing:
        if row.get("filled_amount"):
            return True
        if row.get("status") != "submitted" or not lookup_overdue(row):
            return False
        native = None
    with get_db_connection() as db:
        cur = db.cursor()
        if native:
            cur.execute(
                """UPDATE qd_quick_trades SET exchange_order_id=%s
                   WHERE id=%s AND user_id=%s AND credential_id=%s AND exchange_id=%s
                     AND client_order_id=%s AND COALESCE(exchange_order_id,'')=''
                     AND status=%s RETURNING id""", (native, *identity, row["status"]),
            )
        else:
            cur.execute(
                """UPDATE qd_quick_trades SET status='expired',
                       raw_result=jsonb_set(COALESCE(raw_result,'{}'::jsonb), '{_quick_trade}',
                           COALESCE(raw_result->'_quick_trade','{}'::jsonb)
                           || '{"lookup_expired":true,"protection_status":"not_requested"}'::jsonb)
                   WHERE id=%s AND user_id=%s AND credential_id=%s AND exchange_id=%s
                     AND client_order_id=%s AND COALESCE(exchange_order_id,'')=''
                     AND status='submitted' AND created_at < NOW() - INTERVAL '24 hours'
                     AND COALESCE(filled_amount,0)=0 AND COALESCE(avg_fill_price,0)=0
                     AND COALESCE(commission,0)=0 AND COALESCE(commission_quote,0)=0
                     AND LOWER(COALESCE(raw_result->'_quick_trade'->>'exchange_status',''))
                         NOT IN ('filled','partial','partially_filled','partiallyfilled','closed','completed')
                     AND COALESCE(raw_result->'_quick_trade'->>'protection_status','')
                         IN ('','pending_fill','not_requested')
                     AND COALESCE(raw_result->'_quick_trade'->'native_protection','[]'::jsonb)='[]'::jsonb
                     AND COALESCE((raw_result->'_quick_trade'->>'protected_filled_qty')::numeric,0)=0
                   RETURNING id""", identity,
            )
        updated = cur.fetchone()
        db.commit()
        cur.close()
    if not native or not updated:
        return False
    row["exchange_order_id"] = native
    return True
