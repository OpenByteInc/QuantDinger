"""Atomic pending-order claim operations."""

from __future__ import annotations

import time

from app.services.pending_orders.execution_contract import ExecutionContractError, decode_queued_execution_payload

from app.utils.db import get_db_connection
from app.utils.db_postgres import PostgresConnection
from app.utils.logger import get_logger


logger = get_logger(__name__)

_HEADS_SQL = """
    WITH eligible AS (
        -- Keep payloads out of window sorts. Read them only for selected heads.
        SELECT id, credential_id, symbol, priority, last_error, updated_at, {venue_columns}
               CASE WHEN %s THEN COALESCE(credential_id, 0) ELSE id END AS dispatch_account
        FROM pending_orders
        WHERE status = 'pending'
          AND (LOWER(BTRIM(COALESCE(execution_mode, ''))) = 'live') = %s
          AND COALESCE(last_error, '') <> 'strategyV2.cancellationNeedsReconciliation'
          AND attempts < max_attempts
    ), instruments AS (
        -- Preserve instrument dependencies only within an identified account.
        -- Legacy rows share a dispatch slot, but may belong to unrelated accounts.
        SELECT eligible.*, ROW_NUMBER() OVER (
            PARTITION BY dispatch_account, CASE WHEN COALESCE(credential_id, 0) > 0
                THEN {symbol_key} ELSE CAST(id AS TEXT) END
            ORDER BY id
        ) AS symbol_rank FROM eligible
    ), ready AS (
        SELECT instruments.*, ROW_NUMBER() OVER (
            PARTITION BY dispatch_account ORDER BY priority DESC, id ASC
        ) AS dispatch_rank FROM instruments WHERE symbol_rank = 1
          AND id <> ALL(%s::bigint[])
          AND (COALESCE(last_error, '') <> 'forthright.readThrottled'
               OR updated_at < NOW() - INTERVAL '10 seconds')
          AND (COALESCE(last_error, '') NOT IN
               ('positionOwnership.accountBusy', 'positionOwnership.ordersPending')
               OR updated_at < NOW() - INTERVAL '5 seconds')
    ), selected AS (
        SELECT id, priority, dispatch_rank, {venue_rank} AS venue_rank
        FROM ready WHERE dispatch_rank = 1 {extra_exits}
        ORDER BY priority DESC, venue_rank, dispatch_rank, id ASC
        LIMIT %s
    )
    SELECT p.*{version}
    FROM selected s JOIN pending_orders p ON p.id = s.id
    ORDER BY s.priority DESC, s.venue_rank, s.dispatch_rank, s.id ASC
"""

PENDING_ACCOUNT_HEADS_SQL = _HEADS_SQL.format(
    symbol_key="UPPER(BTRIM(symbol))", extra_exits="", version="", venue_columns="", venue_rank="0",
)
# A busy symbol must not hide the next eligible protection on this credential.
_CRYPTO_SQL = "LOWER(exchange_id) IN ('binance','okx','bitget','bybit','gate','htx')"
PENDING_WITH_EXITS_SQL = _HEADS_SQL.format(
    venue_columns="exchange_id, signal_type,",
    version=", p.xmin::text AS dispatch_version",
    venue_rank="""CASE WHEN priority = 0 THEN ROW_NUMBER() OVER (
        PARTITION BY priority, LOWER(exchange_id) ORDER BY id
    ) ELSE 0 END""",
    symbol_key=f"""
    CASE WHEN {_CRYPTO_SQL}
         THEN TRANSLATE(SPLIT_PART(UPPER(BTRIM(symbol)), ':', 1), '/_-', '')
         ELSE UPPER(BTRIM(symbol)) END
""", extra_exits=f"""
    OR (dispatch_rank <= 3 AND credential_id > 0 AND priority > 0
        AND {_CRYPTO_SQL}
        AND LOWER(signal_type) IN ('close_long','close_short','reduce_long','reduce_short'))
""")


def reconciliation_rows(rows, wake):
    """Yield to a fresh query between recovery reads. No later row has been claimed yet."""
    for index, row in enumerate(rows):
        if (index and wake is not None and wake.is_set()
                and (row.get("status") in {"filled", "cancelled"}
                     or row.get("dispatch_note") == "client_lookup_pending"
                     or str(row.get("dispatch_note") or "").startswith("broker_fill_sync:retry_"))):
            break
        yield row


def _waiting_for_retry(row, now_ts):
    payload = row.get("payload_json")
    # Full contract validation still runs after the claim. Escaped keys need decoding.
    if isinstance(payload, str) and "leverage_retry_not_before" not in payload and "\\u" not in payload:
        return False
    try:
        _, not_before = decode_queued_execution_payload(payload)
    except ExecutionContractError:
        # Reject malformed payloads only after the dispatch loop claims them.
        return False
    return not_before > now_ts


def _ready_heads(cur, sql, live, limit):
    cur.execute(sql, (live, live, [], limit))
    rows = cur.fetchall() or []
    now_ts = time.time()
    if not any(_waiting_for_retry(row, now_ts) for row in rows):
        return rows

    # Only the backoff path needs a second pass. Exclude delayed heads after
    # symbol ranking but before account ranking and LIMIT, preserving FIFO.
    cur.execute("""
        SELECT id, payload_json FROM pending_orders
        WHERE status = 'pending'
          AND (LOWER(BTRIM(COALESCE(execution_mode, ''))) = 'live') = %s
          AND payload_json LIKE '%%leverage_retry_not_before%%'
    """, (live,))
    delayed = [r["id"] for r in cur.fetchall() if _waiting_for_retry(r, now_ts)]
    cur.execute(sql, (live, live, delayed, limit))
    return [r for r in cur.fetchall() if not _waiting_for_retry(r, now_ts)]


def fetch_pending_orders(worker, *, limit, live, open_db):
    try:
        # Best-effort: requeue stale "processing" rows to avoid deadlocks after crashes.
        try:
            stale_sec = int(worker._stale_processing_sec or 0)
        except Exception:
            stale_sec = 0
        now = time.monotonic()
        if stale_sec > 0 and now >= worker._next_stale_check.get(live, 0):
            worker._next_stale_check[live] = now + min(5.0, max(1.0, stale_sec / 10))
            if live:
                worker._recover_stale_submissions(stale_sec)
            with open_db() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    UPDATE pending_orders
                    SET status = 'pending',
                        updated_at = NOW(),
                        attempts = CASE
                            WHEN attempts >= max_attempts
                                 AND COALESCE(payload_json, '') LIKE '%%leverage_retry%%'
                            THEN GREATEST(0, max_attempts - 1)
                            ELSE attempts
                        END,
                        dispatch_note = CASE
                            WHEN dispatch_note IS NULL OR dispatch_note = '' THEN 'requeued_stale_processing'
                            ELSE dispatch_note
                        END
                    WHERE status = 'processing'
                      AND (LOWER(BTRIM(COALESCE(execution_mode, ''))) = 'live') = %s
                      AND COALESCE(client_order_id, '') = ''
                      AND (updated_at IS NULL OR updated_at < NOW() - (%s * INTERVAL '1 second'))
                      AND (
                          attempts < max_attempts
                          OR COALESCE(payload_json, '') LIKE '%%leverage_retry%%'
                      )
                    """,
                    (live, stale_sec),
                )
                db.commit()
                cur.close()

        with open_db() as db:
            parallel = live and getattr(worker, "_dispatch_scheduler", None) is not None
            if parallel and isinstance(db, PostgresConnection):
                db.retain_dispatch_connections(getattr(worker._dispatch_scheduler, "capacity", 0))
                cur = db.batch_read_cursor()
            else:
                cur = db.cursor()
            sql = PENDING_WITH_EXITS_SQL if parallel else PENDING_ACCOUNT_HEADS_SQL
            rows = _ready_heads(cur, sql, live, int(limit))
            cur.close()
        return rows
    except Exception as e:
        logger.warning(f"fetch_pending_orders failed: {e}")
        return []


def claim_pending_order(order_id: int) -> bool:
    return int(order_id) in _claim_orders([int(order_id)], [None])


def claim_pending_batch(rows):
    """Claim only the exact queue revisions for which dispatch slots are reserved."""
    if not rows:
        return {}
    return _claim_orders([int(r["id"]) for r in rows], [str(r["dispatch_version"]) for r in rows])


def release_unsent_claim(order_id, revision):
    """Undo only this worker's exact claim when it stops before calling dispatch."""
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("""
                UPDATE pending_orders
                SET status='pending', attempts=GREATEST(0, attempts - 1),
                    processed_at=NULL, updated_at=NOW()
                WHERE id=%s AND status='processing' AND xmin::text=%s
                  AND COALESCE(client_order_id, '') = ''
            """, (order_id, revision))
            db.commit()
            cur.close()
    except Exception:
        logger.exception("Failed to release unsent order %s", order_id)


def _claim_orders(ids, versions):
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                WITH candidates AS (
                    SELECT p.id FROM pending_orders p
                    JOIN unnest(%s::bigint[], %s::text[]) AS wanted(id, revision)
                      ON wanted.id = p.id
                    WHERE p.status = 'pending'
                      AND (wanted.revision IS NULL OR p.xmin::text = wanted.revision)
                    ORDER BY p.id FOR UPDATE OF p SKIP LOCKED
                ), claimed AS (
                UPDATE pending_orders AS pending
                SET status = 'processing',
                    attempts = COALESCE(attempts, 0) + 1,
                    processed_at = NOW(),
                    updated_at = NOW()
                FROM candidates
                WHERE pending.id = candidates.id AND pending.status = 'pending'
                  AND NOT EXISTS (
                      SELECT 1 FROM strategy_runtime_state state
                      WHERE state.strategy_id = pending.strategy_id
                        AND state.strategy_run_id = pending.strategy_run_id
                        AND state.state_key = 'exchange_failures'
                        AND (state.state_json->>'count')::integer >= 5
                  )
                  AND (
                      COALESCE(pending.runtime_fencing_token, 0) = 0
                      OR EXISTS (
                          SELECT 1
                          FROM qd_strategy_runtime_leases AS lease
                          WHERE lease.strategy_id = pending.strategy_id
                            AND lease.fencing_token = pending.runtime_fencing_token
                            AND lease.lease_expires_at >= NOW()
                      )
                  )
                RETURNING pending.id, pending.xmin::text AS revision
                )
                SELECT candidates.id, claimed.revision
                FROM candidates LEFT JOIN claimed USING (id)
                """,
                (ids, versions),
            )
            results = cur.fetchall()
            claimed = {r["id"]: r["revision"] for r in results if r["revision"] is not None}
            rejected = [r["id"] for r in results if r["revision"] is None]
            if rejected:
                cur.execute(
                    """
                    UPDATE pending_orders AS pending
                    SET status = 'cancelled', last_error = 'strategy_auto_stopped_after_order_failures',
                        updated_at = NOW()
                    WHERE pending.id = ANY(%s) AND pending.status = 'pending'
                      AND EXISTS (
                          SELECT 1 FROM strategy_runtime_state state
                          WHERE state.strategy_id = pending.strategy_id
                            AND state.strategy_run_id = pending.strategy_run_id
                            AND state.state_key = 'exchange_failures'
                            AND (state.state_json->>'count')::integer >= 5
                      )
                    """,
                    (rejected,),
                )
                cur.execute(
                    """
                    UPDATE strategy_order_intents intent SET status = 'cancelled', updated_at = NOW()
                    FROM pending_orders pending
                    WHERE pending.id = ANY(%s) AND pending.status = 'cancelled'
                      AND pending.order_intent_id = intent.id
                    """,
                    (rejected,),
                )
                cur.execute(
                    """
                    UPDATE pending_orders AS pending
                    SET status = 'failed',
                        last_error = 'strategyRuntime.staleFencingToken',
                        dispatch_note = 'runtime_fence_rejected',
                        processed_at = NOW(), updated_at = NOW()
                    WHERE pending.id = ANY(%s) AND pending.status = 'pending'
                      AND COALESCE(pending.runtime_fencing_token, 0) > 0
                      AND NOT EXISTS (
                          SELECT 1
                          FROM qd_strategy_runtime_leases AS lease
                          WHERE lease.strategy_id = pending.strategy_id
                            AND lease.fencing_token = pending.runtime_fencing_token
                            AND lease.lease_expires_at >= NOW()
                      )
                    """,
                    (rejected,),
                )
            db.commit()
            cur.close()
        return claimed
    except Exception as exc:
        logger.warning("mark_processing failed: ids=%s, err=%s", ids, exc)
        return {}


__all__ = ["claim_pending_batch", "claim_pending_order", "release_unsent_claim"]
