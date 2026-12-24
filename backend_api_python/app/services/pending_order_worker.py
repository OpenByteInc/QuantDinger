"""
Pending order worker.

This worker polls `pending_orders` periodically and dispatches orders based on `execution_mode`:
- signal: fill the isolated virtual account and send notifications.
- live: dispatch normalized live orders through exchange and broker clients.
"""

from __future__ import annotations

import hashlib
import json
import math
from app.services.strategy_runtime.cancellations import dispatch_requested_cancel
import os
import threading
import time
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from app.services.account_changes import publish_account_change, publish_order_snapshot_change
from app.services.signal_notifier import SignalNotifier
from app.services.instrument_rules import get_instrument_rules_provider
from app.services.exchange_execution import load_strategy_configs, resolve_exchange_config, safe_exchange_config_for_log
from app.services.live_trading.factory import create_client
from app.services.live_trading.records import ensure_position_ledger_schema
from app.services.live_trading.account_configuration import (
    requires_derivatives_account_configuration,
    resolve_derivatives_margin_mode,
)
from app.services.live_trading.adapters import LiveOrderPhaseAdapter
from app.services.live_trading.contracts import OrderIntent
from app.services.live_trading.executors import (
    LimitThenMarketExecutor,
    MarketOrderExecutor,
    RestingLimitExecutor,
)
from app.services.live_trading.leg_context import credential_id_from_exchange_config
from app.services.live_trading.position_query import resolve_reduce_only_quantity
from app.services.live_trading.position_ownership import supports_position_coexistence
from app.utils.numeric_precision import format_decimal
from app.services.live_trading.base import LiveTradingError
from app.services.market_schedule import EquityOrderSessionError, equity_order_session_error
from app.services.pending_orders.fill_records import (
    persist_strategy_fill, proportional_spot_position_fill_quantity,
    trade_close_reason_from_payload,
)
from app.services.pending_orders.fee_reconciliation import (
    allow_fee_reconciliation_attempt,
    commission_snapshot as _commission_snapshot,
    fee_breakdown_snapshot as _fee_breakdown_snapshot,
    fee_breakdown_to_quote,
    fee_storage_values,
    incremental_fees,
    previous_commission as _previous_commission,
    previous_fee_breakdown as _previous_fee_breakdown,
)
from app.services.pending_orders.live_order_support import (
    FillAccumulator,
    LiveOrderNotifier,
    LiveOrderRejected,
    apply_execution_result,
    bind_instrument_product_contract,
    build_live_order_context,
    console_print,
    make_client_order_id,
    signal_to_side_pos_reduce,
)
from app.services.pending_orders.live_order_phases import (
    maker_limit_price,
    wait_live_order_fill,
)
from app.services.pending_orders.alpaca_sync_persistence import (
    AlpacaOrderSyncPersistenceMixin, STOCK_BROKERS,
)
from app.services.pending_orders.broker_fills import ForthrightFillBatch
from app.services.pending_orders.entry_position_guard import (
    evaluate_entry_position_guard,
    strategy_allows_simultaneous_legs as _strategy_allows_simultaneous_legs,  # noqa: F401 - compatibility export
)
from app.services.grid.exchange_orders import query_grid_order_fill
from app.services.pending_order_position_sync import PendingOrderPositionSyncMixin
from app.services.pending_orders.sent_order_recovery import (
    is_final_fill, is_final_reconciled_fill, normalize_live_order_status, reconciled_close_snapshot, tracked_fill_baseline)
from app.services.pending_orders.live_sync_recovery import (
    CLAIM_LIVE_SQL, FETCH_LIVE_SQL, REQUEUE_STALE_SQL, restore_live_sent_order_after_sync_error,
)
from app.services.pending_orders.order_quantities import (
    exchange_quantity_snapshot,
    quick_trade_status_quantity,
    reconciled_queue_status,
)
from app.services.pending_orders.broker_support import (
    broker_order_type as _broker_order_type,
    broker_protection_prices as _broker_protection_prices, native_stock_protection_allowed as _stock_protection,
    redact_exchange_json as _redact_exchange_json,
    submit_broker_order,
)
from app.services.pending_orders.submission_recovery import SubmissionRecoveryMixin
from app.services.pending_orders.broker_order_status import FINAL_BROKER_STATUSES, broker_queue_status, broker_terminal_notice
from app.services.pending_orders.claims import claim_pending_order, PENDING_ACCOUNT_HEADS_SQL
from app.utils.json_helpers import json_object
from app.services.pending_orders.execution_contract import (
    ExecutionContractError,
    decode_queued_execution_payload,
    resolve_queued_execution_contract,
    validate_persisted_strategy_mode,
)
from app.services.live_trading.binance import BinanceFuturesClient
from app.services.live_trading.execution_lock import serialized_live_dispatch
from app.utils.db import get_db_connection
from app.services.pending_order_loops import PendingOrderLoops
from app.utils.logger import get_logger
from app.utils.request_priority import request_priority
from app.observability.trading import order_path
from app.services.trade_service import trade_service
from app.utils.strategy_runtime_logs import append_strategy_log
from app.services.strategy_lifecycle import auto_stop_live_strategy, is_fatal_exchange_error, record_pending_order_outcome

# Load optional broker SDKs only when the corresponding client is requested.
IBKRClient = None
AlpacaClient = None
FutuClient = None

logger = get_logger(__name__)

ALPACA_FILL_DELTA_EPSILON = 1e-8
FUTU_FILL_DELTA_EPSILON = 1e-8


def _reconciliation_rows(rows, wake):
    """Yield to a fresh query between recovery reads. No later row has been claimed yet."""
    for index, row in enumerate(rows):
        if index and row.get("status") in {"filled", "cancelled"} and wake is not None and wake.is_set():
            break
        yield row


_serialized_live_dispatch = lambda func: serialized_live_dispatch(func, strategy_loader=lambda strategy_id: load_strategy_configs(strategy_id))


class PendingOrderWorker(
    AlpacaOrderSyncPersistenceMixin,
    SubmissionRecoveryMixin,
    PendingOrderLoops,
    PendingOrderPositionSyncMixin,
):
    def __init__(self, poll_interval_sec: float = 1.0, batch_size: int = 50):
        self.poll_interval_sec = float(poll_interval_sec)
        self.batch_size = int(batch_size)
        self._stop_event = threading.Event()
        self._init_dispatch()
        self._threads: Dict[str, threading.Thread] = {}
        self.lease_guard = None
        self._lock = threading.Lock()
        self._notifier = SignalNotifier()
        self._instrument_rules = get_instrument_rules_provider()

        # Reclaim stuck orders (e.g. if the worker crashed after claiming an order).
        try:
            self._stale_processing_sec = int(os.getenv("PENDING_ORDER_STALE_SEC", "90"))
        except Exception:
            self._stale_processing_sec = 90
        self._fee_sync_retry_sec = max(60, int(os.getenv("LIVE_FEE_SYNC_RETRY_SEC", "300")))
        self._fee_sync_batch_per_account = max(1, int(os.getenv("LIVE_FEE_SYNC_BATCH_PER_ACCOUNT", "5")))
        # Position sync self-check (best-effort): keep local positions aligned with exchange.
        self._position_sync_enabled = os.getenv("POSITION_SYNC_ENABLED", "true").lower() == "true"
        self._position_sync_interval_sec = float(os.getenv("POSITION_SYNC_INTERVAL_SEC", "30"))
        self._last_position_sync_ts = 0.0
        self._exchange_catchups: set[tuple[str, int, str]] = set()
        self._last_stream_audit: Dict[tuple[str, int, str, int], float] = {}
        self._stream_audit_sec = max(10.0, float(os.getenv("EXECUTION_STREAM_REST_AUDIT_SEC", "30")))
        logger.info(f"PendingOrderWorker: sync_enabled={self._position_sync_enabled}, interval={self._position_sync_interval_sec}s")

    def request_exchange_catchup(
        self,
        *,
        exchange_id: str,
        credential_id: int,
        market_type: str,
    ) -> None:
        key = (
            str(exchange_id or "").lower(),
            int(credential_id or 0),
            str(market_type or "").lower(),
        )
        if key[0] in STOCK_BROKERS:
            self._broker_sync_wake.set()
            return
        if key[0] == "futu" and hasattr(self, "_futu_sync_wake"):
            self._futu_sync_wake.set()
            return
        with self._lock:
            self._exchange_catchups.add(key)
        if hasattr(self, "_sync_wake"):
            self._sync_wake.set()

    def start(self) -> bool:
        with self._lock:
            targets = (
                ("PendingOrderLive", self._run_loop, (True,)),
                ("PendingOrderSignal", self._run_loop, (False,)),
                ("PendingOrderReconciliation", self._run_sync_loop, ()),
                ("PendingOrderBrokerReconciliation", self._run_broker_sync_loop, ()),
                ("PendingOrderExchangeReconciliation", self._run_exchange_sync_loop, ()),
                ("PendingOrderFutuReconciliation", self._run_futu_sync_loop, ()),
                ("PendingOrderBatches", self._run_batch_loop, ()),
                ("PendingOrderWakeup", self._run_wakeup_loop, ()),
            )
            running = {name for name, thread in self._threads.items() if thread.is_alive()}
            if self._stop_event.is_set() and running:
                return False
            if all(name in running for name, _, _ in targets):
                return True
            if not running and not self._start_dispatch():
                return False
            try:
                ensure_position_ledger_schema()
            except Exception as e:
                logger.warning("ensure_position_ledger_schema failed: %s", e)
            self._stop_event.clear()
            for name, target, args in targets:
                if name not in running:
                    thread = threading.Thread(target=target, args=args, name=name, daemon=True)
                    self._threads[name] = thread
                    thread.start()
            logger.info("PendingOrderWorker started")
            return True

    def stop(self, timeout_sec: float = 5.0) -> None:
        with self._lock:
            self._stop_event.set()
            self._wake_dispatch()
            self._sync_wake.set()
            self._broker_sync_wake.set()
            if hasattr(self, "_futu_sync_wake"):
                self._futu_sync_wake.set()
            threads = tuple(self._threads.values())
        for thread in threads:
            if thread.is_alive():
                thread.join(timeout=timeout_sec)
        if self._dispatch_scheduler is not None:
            self._dispatch_scheduler.close(timeout=timeout_sec)
        try:
            from app.services.futu_trading.session_pool import get_futu_session_pool

            get_futu_session_pool().drain()
        except Exception:
            pass
        logger.info("PendingOrderWorker stopped")

    def _sync_quick_trade_orders(self, limit: int = 50) -> None:
        """Reconcile Quick Trade fills, protection, and late exchange fees."""
        try:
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
                      AND created_at >= NOW() - INTERVAL '7 days'
                    ORDER BY created_at ASC, id ASC
                    LIMIT %s
                    """,
                    (ALPACA_FILL_DELTA_EPSILON, int(limit)),
                )
                rows = cur.fetchall() or []
                cur.close()
        except Exception as exc:
            logger.debug("Quick Trade reconciliation query failed: %s", exc)
            return

        for raw_row in rows:
            row = dict(raw_row)
            try:
                from app.services.live_trading.execution_lock import trade_execution_key, trade_execution_lock
                key = trade_execution_key(
                    user_id=int(row.get("user_id") or 0), credential_id=int(row.get("credential_id") or 0),
                    market_type=str(row.get("market_type") or "swap"), symbol=str(row.get("symbol") or ""),
                )
                with trade_execution_lock(key, timeout_sec=0):
                    with get_db_connection() as db:
                        cur = db.cursor()
                        cur.execute("SELECT * FROM qd_quick_trades WHERE id = %s", (row["id"],))
                        fresh = cur.fetchone()
                        cur.close()
                    if fresh:
                        self._sync_one_quick_trade_order(dict(fresh))
            except Exception as exc:
                logger.warning(
                    "Quick Trade reconciliation failed trade_id=%s: %s",
                    row.get("id"),
                    exc,
                )

    @request_priority()
    def _sync_one_quick_trade_order(self, row: Dict[str, Any]) -> None:
        from app.services.quick_trade.credentials import build_exchange_config, create_exchange_client
        from app.services.quick_trade.orders import (
            attach_quick_trade_protection,
            enrich_fill,
            quick_order_status,
        )

        trade_id = int(row.get("id") or 0)
        user_id = int(row.get("user_id") or 0)
        credential_id = int(row.get("credential_id") or 0)
        if trade_id <= 0 or user_id <= 0 or credential_id <= 0:
            return
        market_type = str(row.get("market_type") or "swap").strip().lower()
        stored_raw = row.get("raw_result") or {}
        if isinstance(stored_raw, str):
            try:
                stored_raw = json.loads(stored_raw) or {}
            except Exception:
                stored_raw = {}
        if not isinstance(stored_raw, dict):
            stored_raw = {"raw": stored_raw}
        metadata = stored_raw.get("_quick_trade")
        if not isinstance(metadata, dict):
            metadata = {}
        margin_mode = str(metadata.get("margin_mode") or "cross").strip().lower()
        exchange_config = build_exchange_config(
            credential_id,
            user_id,
            {"market_type": market_type, "margin_mode": margin_mode, "td_mode": margin_mode},
        )
        client = create_exchange_client(exchange_config, market_type=market_type, user_id=user_id)
        enrich = enrich_fill(
            client,
            order_id=str(row.get("exchange_order_id") or ""),
            symbol=str(row.get("symbol") or ""),
            market_type=market_type,
            max_wait_sec=0.25,
        )
        observed_filled = max(0.0, float(enrich.get("filled") or 0.0))
        cumulative_avg = max(0.0, float(enrich.get("avg_price") or row.get("avg_fill_price") or 0.0))
        previous_filled = max(0.0, float(row.get("filled_amount") or 0.0))
        cumulative_filled = max(previous_filled, observed_filled)
        if observed_filled + ALPACA_FILL_DELTA_EPSILON < previous_filled:
            cumulative_avg = float(row.get("avg_fill_price") or 0.0)
        from app.services.quick_trade.protection_submission import reconcile_filled_protection
        outcome = reconcile_filled_protection(
            row, metadata, client, cumulative_filled=cumulative_filled, cumulative_avg=cumulative_avg,
            epsilon=ALPACA_FILL_DELTA_EPSILON, exchange_config=exchange_config,
            market_type=market_type, margin_mode=margin_mode,
            client_order_id=self._protection_client_order_id(trade_id, cumulative_filled),
            submit=attach_quick_trade_protection,
        )
        if outcome is None:
            return
        metadata_changed, protection_error = outcome
        blocked = metadata.get("protection_status") in {"failed", "dispatching"}

        status_qty, quantity_changed = quick_trade_status_quantity(
            client, row=row, metadata=metadata, market_type=market_type,
            exchange_config=exchange_config,
        )
        metadata_changed = metadata_changed or quantity_changed
        status = quick_order_status(
            requested_qty=status_qty,
            filled_qty=cumulative_filled,
            exchange_status=str(enrich.get("status") or ""),
        )
        if status in {"cancelled", "failed"} and cumulative_filled <= 0 and not blocked:
            metadata["protection_status"] = "not_requested"
            metadata_changed = True
        metadata["exchange_status"] = str(enrich.get("status") or "")
        metadata["last_reconciled_at"] = int(time.time())
        avg_to_store = cumulative_avg or float(row.get("avg_fill_price") or 0.0)
        fee_to_store = max(float(row.get("commission") or 0.0), float(enrich.get("fee") or 0.0))
        fee_ccy = str(enrich.get("fee_ccy") or row.get("commission_ccy") or "").strip().upper()
        from app.services.quick_trade.fee_reconciliation import fee_update_from_fill
        fee_update = fee_update_from_fill(
            client,
            str(row.get("symbol") or ""),
            enrich,
            fallback_price=avg_to_store,
        )
        fee_changed = bool(fee_update) and (
            str(metadata.get("fee_status") or "pending") != str(fee_update.get("fee_status") or "pending")
            or float(row.get("commission_quote") or 0.0) != float(fee_update.get("commission_quote") or 0.0)
        )
        if fee_update:
            fee_to_store = float(fee_update.get("commission") or 0.0)
            fee_ccy = str(fee_update.get("commission_ccy") or "")
            fee_quote = fee_update.get("commission_quote")
            metadata["fee_status"] = fee_update["fee_status"]
            metadata["fees_by_ccy"] = fee_update["fees_by_ccy"]
        else:
            from app.services.live_trading.fee_quote import fee_to_quote
            fee_quote = fee_to_quote(
                client,
                symbol=str(row.get("symbol") or ""),
                fee=fee_to_store,
                fee_ccy=fee_ccy,
                fill_price=avg_to_store,
            )
        if fee_quote is None and row.get("commission_quote") is not None:
            fee_quote = float(row.get("commission_quote") or 0.0)
        error_msg = protection_error or str(row.get("error_msg") or "")

        if (
            cumulative_filled <= previous_filled + ALPACA_FILL_DELTA_EPSILON
            and status == str(row.get("status") or "")
            and not protection_error
            and not metadata_changed
            and not fee_changed
        ):
            return
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                UPDATE qd_quick_trades
                SET status = CASE WHEN status IN ('filled', 'cancelled', 'failed') THEN status ELSE %s END,
                    filled_amount = GREATEST(COALESCE(filled_amount, 0), %s),
                    avg_fill_price = CASE WHEN COALESCE(filled_amount, 0) <= %s THEN %s ELSE avg_fill_price END,
                    commission = %s,
                    commission_ccy = %s,
                    commission_quote = %s,
                    error_msg = %s,
                    raw_result = jsonb_set(COALESCE(raw_result, '{}'::jsonb), '{_quick_trade}',
                        COALESCE(raw_result->'_quick_trade', '{}'::jsonb) || %s::jsonb)
                WHERE id = %s
                  AND status IN ('submitted', 'partially_filled', 'filled', 'cancelled', 'failed')
                """,
                (
                    status,
                    cumulative_filled,
                    cumulative_filled,
                    avg_to_store,
                    fee_to_store,
                    fee_ccy,
                    fee_quote,
                    error_msg,
                    json.dumps(metadata, ensure_ascii=False),
                    trade_id,
                ),
            )
            db.commit()
            cur.close()
        publish_account_change(row.get("user_id"), row.get("credential_id"))

    from app.services.pending_orders.account_maintenance import maybe_sync_positions as _maybe_sync_positions

    def _sync_futu_sent_orders(self, limit: int = 50) -> None:
        rows = self._fetch_futu_sent_orders(limit=limit)
        for row in rows:
            try:
                self._sync_one_futu_sent_order(row)
            except Exception as e:
                self._release_futu_sync_claim(
                    int(row.get("id") or 0),
                    f"unexpected_error:{type(e).__name__}",
                )
                logger.warning(
                    "Futu fill sync failed: pending_id=%s err=%s",
                    row.get("id"),
                    e,
                )

    def _fetch_futu_sent_orders(self, limit: int = 50) -> List[Dict[str, Any]]:
        try:
            try:
                stale_sec = int(self._stale_processing_sec or 0)
            except Exception:
                stale_sec = 0
            if stale_sec > 0:
                with get_db_connection() as db:
                    cur = db.cursor()
                    cur.execute(
                        """
                        UPDATE pending_orders
                        SET status = 'sent',
                            dispatch_note = 'futu_fill_sync:requeued_stale_sync',
                            updated_at = NOW()
                        WHERE status = 'syncing'
                          AND LOWER(COALESCE(exchange_id, '')) = 'futu'
                          AND updated_at < NOW() - (%s * INTERVAL '1 second')
                        """,
                        (stale_sec,),
                    )
                    db.commit()
                    cur.close()
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    SELECT *
                    FROM pending_orders
                    WHERE status = 'sent'
                      AND LOWER(COALESCE(exchange_id, '')) = 'futu'
                      AND COALESCE(exchange_order_id, '') <> ''
                    ORDER BY sent_at ASC NULLS FIRST, id ASC
                    LIMIT %s
                    """,
                    (int(limit),),
                )
                rows = cur.fetchall() or []
                cur.close()
            return rows
        except Exception as e:
            logger.warning("fetch_futu_sent_orders failed: %s", e)
            return []

    def _claim_futu_sent_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        if int(order_id or 0) <= 0:
            return None
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    UPDATE pending_orders
                    SET status = 'syncing',
                        dispatch_note = 'futu_fill_sync:syncing',
                        updated_at = NOW()
                    WHERE id = %s
                      AND status = 'sent'
                      AND LOWER(COALESCE(exchange_id, '')) = 'futu'
                      AND COALESCE(exchange_order_id, '') <> ''
                    RETURNING *
                    """,
                    (int(order_id),),
                )
                row = cur.fetchone()
                db.commit()
                cur.close()
            return row if isinstance(row, dict) else None
        except Exception as e:
            logger.warning("claim_futu_sent_order failed: pending_id=%s err=%s", order_id, e)
            return None

    def _release_futu_sync_claim(self, order_id: int, reason: str) -> None:
        """Return a non-finalized Futu sync claim to the retryable sent state."""
        if int(order_id or 0) <= 0:
            return
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    UPDATE pending_orders
                    SET status = 'sent',
                        dispatch_note = %s,
                        updated_at = NOW()
                    WHERE id = %s
                      AND status = 'syncing'
                      AND LOWER(COALESCE(exchange_id, '')) = 'futu'
                    """,
                    (
                        f"futu_fill_sync:retry:{str(reason or 'unknown')[:160]}",
                        int(order_id),
                    ),
                )
                db.commit()
                cur.close()
        except Exception as e:
            logger.warning(
                "release_futu_sync_claim failed: pending_id=%s err=%s",
                order_id,
                e,
            )

    def _sync_one_futu_sent_order(self, row: Dict[str, Any]) -> None:
        order_id = int(row.get("id") or 0)
        if order_id <= 0:
            return
        claimed = self._claim_futu_sent_order(order_id)
        if not claimed:
            return
        row = claimed
        finalized = False
        try:
            finalized = self._sync_claimed_futu_order(row)
        finally:
            if not finalized:
                self._release_futu_sync_claim(order_id, "not_finalized")

    def _futu_sync_client(self, exchange_config: Dict[str, Any]) -> Any:
        """Borrow a trade-only OpenD session from the process pool."""
        return create_client(exchange_config, market_type="spot", need_quote=False)

    def _discard_futu_sync_client(self, exchange_config: Dict[str, Any], client: Any) -> None:
        if client is None:
            return
        try:
            client.disconnect()
        except Exception:
            pass

    def _sync_claimed_futu_order(self, row: Dict[str, Any]) -> bool:
        """Sync one already-claimed row; return True once its DB state is finalized."""
        order_id = int(row.get("id") or 0)
        exchange_order_id = str(row.get("exchange_order_id") or "").strip()
        if not exchange_order_id:
            return False

        payload = {}
        payload_json = row.get("payload_json") or ""
        if isinstance(payload_json, str) and payload_json.strip():
            try:
                payload = json.loads(payload_json) or {}
            except Exception:
                payload = {}

        strategy_id = int(payload.get("strategy_id") or row.get("strategy_id") or 0)
        if strategy_id <= 0:
            return False

        sc = load_strategy_configs(strategy_id)
        exchange_config = resolve_exchange_config(sc.get("exchange_config") or {}, user_id=int(sc.get("user_id") or 1))
        if str(exchange_config.get("exchange_id") or "").strip().lower() != "futu":
            return False

        client = None
        try:
            client = self._futu_sync_client(exchange_config)
        except Exception as e:
            logger.warning("Futu fill sync create_client failed: pending_id=%s err=%s", order_id, e)
            return False

        try:
            global FutuClient
            if FutuClient is None:
                try:
                    from app.services.futu_trading import FutuClient as _FutuClient
                    FutuClient = _FutuClient
                except Exception:
                    FutuClient = None
            if FutuClient is None or not isinstance(client, FutuClient):
                return False

            result = client.get_order_status(exchange_order_id)
            if not result.success:
                logger.warning(
                    "Futu order status unavailable: pending_id=%s order_id=%s err=%s",
                    order_id,
                    exchange_order_id,
                    result.message,
                )
                return False

            status = str(result.status or "").strip().lower()
            cumulative_filled = float(result.filled or 0.0)
            cumulative_avg = float(result.avg_price or 0.0)
            previous_filled = float(row.get("filled") or 0.0)
            previous_avg = float(row.get("avg_price") or 0.0)
            if cumulative_filled + FUTU_FILL_DELTA_EPSILON < previous_filled:
                logger.warning(
                    "Ignoring regressive Futu fill snapshot: pending_id=%s previous=%s current=%s",
                    order_id,
                    previous_filled,
                    cumulative_filled,
                )
                cumulative_filled = previous_filled
                cumulative_avg = previous_avg

            raw_json = json.dumps(result.raw or {}, ensure_ascii=False)
            cumulative_commission, commission_ccy = _commission_snapshot(result.raw)
            commission_delta = max(0.0, cumulative_commission - _previous_commission(row))

            # Derive the recordable delta from the durable trade ledger, not
            # only pending_orders.filled. If trade persistence succeeded but
            # the pending-order snapshot failed, a retry must not book it twice.
            delta = self._unrecorded_pending_fill(
                order_id,
                cumulative_filled,
                fail_closed=True,
                include_stream_events=True,
            )
            if delta > FUTU_FILL_DELTA_EPSILON and cumulative_avg > 0:
                delta_avg = cumulative_avg
                if previous_filled > 0 and previous_avg > 0:
                    delta_notional = cumulative_filled * cumulative_avg - previous_filled * previous_avg
                    if delta_notional > 0:
                        delta_avg = delta_notional / delta

                signal_type = payload.get("signal_type") or row.get("signal_type")
                symbol = payload.get("symbol") or row.get("symbol")
                market_category = str(
                    sc.get("market_category")
                    or (sc.get("trading_config") or {}).get("market_category")
                    or "HKStock"
                )
                market_type_for_client = "HKStock" if market_category == "HKStock" else "USStock"
                from app.services.live_trading.fee_quote import fee_to_quote
                commission_quote = fee_to_quote(
                    client,
                    symbol=str(symbol or ""),
                    fee=commission_delta,
                    fee_ccy=commission_ccy,
                    fill_price=delta_avg,
                )
                profit, _matched_entry = persist_strategy_fill(
                    strategy_id=strategy_id,
                    symbol=str(symbol or ""),
                    signal_type=str(signal_type or ""),
                    filled=float(delta),
                    avg_price=float(delta_avg),
                    exchange_config=exchange_config,
                    market_type=market_type_for_client,
                    order_id=order_id,
                    fill_source="worker_futu_fill_sync",
                    commission=commission_delta,
                    commission_ccy=commission_ccy,
                    commission_quote=commission_quote,
                    close_reason=trade_close_reason_from_payload(payload, str(signal_type or "")),
                    strategy_run_id=int(payload.get("strategy_run_id") or row.get("strategy_run_id") or 0),
                    order_intent_id=int(payload.get("order_intent_id") or row.get("order_intent_id") or 0),
                    exchange_id="futu",
                    exchange_order_id=str(exchange_order_id or ""),
                    raw_fill=result.raw or {},
                )
                _pstr = f", profit={profit:.4f}" if profit is not None else ""
                append_strategy_log(
                    strategy_id,
                    "trade",
                    f"Futu fill synced: {signal_type} {symbol} filled={delta:.6f} @ {delta_avg:.6f}{_pstr}",
                )

            final_statuses = {"filled", "canceled", "cancelled", "rejected", "expired"}
            new_status = "sent"
            if status == "filled":
                new_status = "filled"
            elif status in ("canceled", "cancelled"):
                new_status = "cancelled"
            elif status in ("rejected", "expired"):
                new_status = "failed"

            self._update_futu_sent_order_snapshot(
                order_id=order_id,
                status=new_status,
                exchange_status=status,
                filled=cumulative_filled,
                avg_price=cumulative_avg,
                exchange_response_json=raw_json,
                final=status in final_statuses,
            )
            return True
        finally:
            self._discard_futu_sync_client(exchange_config, client)

    def _update_futu_sent_order_snapshot(
        self,
        *,
        order_id: int,
        status: str,
        exchange_status: str,
        filled: float,
        avg_price: float,
        exchange_response_json: str,
        final: bool,
    ) -> None:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                UPDATE pending_orders
                SET status = %s,
                    last_error = CASE WHEN %s = 'failed' THEN %s ELSE '' END,
                    dispatch_note = %s,
                    filled = %s,
                    avg_price = %s,
                    exchange_response_json = %s,
                    executed_at = CASE WHEN %s THEN NOW() ELSE executed_at END,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    str(status or "sent"),
                    str(status or "sent"),
                    str(exchange_status or ""),
                    f"futu_fill_sync:{exchange_status or 'unknown'}",
                    float(filled or 0.0),
                    float(avg_price or 0.0),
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
            db.commit()
            cur.close()

    def _sync_alpaca_sent_orders(self, limit: int = 50) -> None:
        rows = self._fetch_alpaca_sent_orders(limit=limit)
        batch = ForthrightFillBatch(rows, getattr(self, "_forthright_batch_retry", None))
        self._forthright_batch_retry = batch.retry_after
        for row in _reconciliation_rows(rows, getattr(self, "_broker_sync_wake", None)):
            if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
                break
            try:
                self._sync_one_alpaca_sent_order(row, batch=batch)
            except Exception as e:
                logger.warning(
                    "Broker fill sync failed: pending_id=%s err=%s",
                    row.get("id"),
                    type(e).__name__,
                )

    @request_priority()
    def _sync_one_alpaca_sent_order(self, row: Dict[str, Any], *, batch=None) -> None:
        order_id = int(row.get("id") or 0)
        if order_id <= 0:
            return
        claimed = self._claim_alpaca_sent_order(order_id)
        if not claimed:
            return
        try:
            self._reconcile_broker_claim(claimed, batch=batch)
        except Exception:
            self._release_broker_read(claimed)
            raise

    def _reconcile_broker_claim(self, row, *, batch):
        order_id = int(row["id"])
        exchange_order_id = str(row.get("exchange_order_id") or "").strip()
        client_order_id = str(row.get("client_order_id") or "").strip()
        if not exchange_order_id and not client_order_id:
            return

        payload = json_object(row.get("payload_json"))

        strategy_id = int(payload.get("strategy_id") or row.get("strategy_id") or 0)
        if strategy_id <= 0:
            return

        sc = load_strategy_configs(strategy_id)
        exchange_config = resolve_exchange_config(sc.get("exchange_config") or {}, user_id=int(sc.get("user_id") or 1))
        exchange_id = str(exchange_config.get("exchange_id") or row.get("exchange_id") or "").strip().lower()
        if exchange_id not in STOCK_BROKERS:
            raise ValueError("broker_fill_sync_unsupported_exchange")
        if (row.get("exchange_id") and str(row["exchange_id"]).lower() != exchange_id
                or row.get("user_id") and int(row["user_id"]) != int(sc.get("user_id") or 0)
                or row.get("credential_id") and int(row["credential_id"]) != credential_id_from_exchange_config(exchange_config)):
            raise ValueError("broker_fill_sync_identity_mismatch")

        from app.services.alpaca_trading.prepared import reconciliation_scope

        with reconciliation_scope(exchange_id == "alpaca" and not payload.get("strategy_cancel_requested")):
            client = create_client(exchange_config)

        global AlpacaClient
        if AlpacaClient is None:
            try:
                from app.services.alpaca_trading import AlpacaClient as _AlpacaClient
                AlpacaClient = _AlpacaClient
            except Exception:
                AlpacaClient = None
        from app.services.openapi_brokers import TigerClient, WebullClient, ForthrightClient
        supported = (TigerClient, WebullClient, ForthrightClient)
        if not isinstance(client, supported) and (AlpacaClient is None or not isinstance(client, AlpacaClient)):
            raise ValueError("broker_fill_sync_unsupported_client")

        dispatch_requested_cancel(client, row, payload, exchange_config)
        read_started = time.monotonic()
        result = None
        if exchange_id == "forthright" and isinstance(client, ForthrightClient) and batch is not None:
            result = batch.lookup(client, row, payload)
        batched = result is not None
        if result is None:
            result = (
                client.get_order_status(exchange_order_id)
                if exchange_order_id
                else client.get_order_status_by_client_id(client_order_id)
            )
        read_ms = (time.monotonic() - read_started) * 1000
        if not exchange_order_id and str(result.order_id or "").strip():
            exchange_order_id = str(result.order_id)
            self._bind_reconciled_exchange_order_id(
                order_id=order_id,
                exchange_id=exchange_id,
                market_type=str(row.get("market_type") or "USStock"),
                client_order_id=client_order_id,
                exchange_order_id=exchange_order_id,
                observed_filled=float(result.filled or 0.0),
            )
        status = str(result.status or "").strip().lower()
        new_status = broker_queue_status(status)
        if (row.get("dispatch_note") == "broker_fill_sync:filled" and new_status != "filled"
                or row.get("dispatch_note") == "broker_fill_sync:cancelled" and new_status == "sent"):
            raise ValueError("broker_fill_sync_stale_terminal_read")
        cumulative_filled = float(result.filled or 0.0)
        cumulative_avg = float(result.avg_price or 0.0)
        previous_filled = float(row.get("filled") or 0.0)
        previous_avg = float(row.get("avg_price") or 0.0)
        if (not math.isfinite(cumulative_filled) or cumulative_filled < 0
                or (new_status == "filled" and cumulative_filled <= 0)
                or cumulative_filled + ALPACA_FILL_DELTA_EPSILON < previous_filled
                or not math.isfinite(cumulative_avg) or (cumulative_filled > 0 and cumulative_avg <= 0)):
            raise ValueError("broker_fill_sync_invalid_cumulative_fill")
        raw_json = json.dumps(result.raw or {}, ensure_ascii=False)
        fee_status = str((result.raw or {}).get("fee_status") or "pending").strip().lower()
        if fee_status not in {"actual", "actual_zero"}:
            fee_status = "pending"
        cumulative_fees = _fee_breakdown_snapshot(result.raw or {})
        cumulative_commission, commission_ccy = _commission_snapshot(result.raw)
        commission_delta = max(0.0, cumulative_commission - _previous_commission(row))
        cumulative_commission_quote = (result.raw or {}).get("commission_quote")
        try:
            cumulative_commission_quote = (
                float(cumulative_commission_quote)
                if cumulative_commission_quote is not None
                else None
            )
        except (TypeError, ValueError):
            cumulative_commission_quote = None
        if cumulative_commission_quote is None and cumulative_fees:
            cumulative_commission_quote = fee_breakdown_to_quote(
                client,
                symbol=str(payload.get("symbol") or row.get("symbol") or ""),
                fees=cumulative_fees,
                fill_price=cumulative_avg,
            )

        delta = cumulative_filled - previous_filled
        if cumulative_filled > ALPACA_FILL_DELTA_EPSILON and cumulative_avg > 0:
            delta_avg = cumulative_avg
            if delta > ALPACA_FILL_DELTA_EPSILON and previous_filled > 0 and previous_avg > 0:
                delta_notional = cumulative_filled * cumulative_avg - previous_filled * previous_avg
                if delta_notional > 0:
                    delta_avg = delta_notional / delta

            signal_type = payload.get("signal_type") or row.get("signal_type")
            symbol = payload.get("symbol") or row.get("symbol")
            market_category = str(
                sc.get("market_category")
                or (sc.get("trading_config") or {}).get("market_category")
                or "USStock"
            )
            market_type_for_client = "crypto" if market_category.lower() in ("crypto", "cryptocurrency") else market_category
            from app.services.live_trading.fee_quote import fee_to_quote
            commission_quote = fee_to_quote(
                client,
                symbol=str(symbol or ""),
                fee=commission_delta,
                fee_ccy=commission_ccy,
                fill_price=delta_avg,
            )
            profit, _matched_entry = persist_strategy_fill(
                strategy_id=strategy_id,
                symbol=str(symbol or ""),
                signal_type=str(signal_type or ""),
                filled=float(delta),
                cumulative_filled=cumulative_filled,
                cumulative_average_price=cumulative_avg,
                cumulative_fees=cumulative_fees,
                cumulative_commission_quote=cumulative_commission_quote,
                avg_price=float(delta_avg),
                exchange_config=exchange_config,
                market_type=market_type_for_client,
                order_id=order_id,
                fill_source=f"worker_{exchange_id}_fill_sync",
                commission=commission_delta,
                commission_ccy=commission_ccy,
                commission_quote=commission_quote,
                fee_status=fee_status,
                fee_source="rest" if fee_status in {"actual", "actual_zero"} else "",
                close_reason=trade_close_reason_from_payload(payload, str(signal_type or "")),
                strategy_run_id=int(payload.get("strategy_run_id") or row.get("strategy_run_id") or 0),
                order_intent_id=int(payload.get("order_intent_id") or row.get("order_intent_id") or 0),
                exchange_id=exchange_id,
                exchange_order_id=str(exchange_order_id or ""),
                raw_fill=result.raw or {},
            )
            if delta > ALPACA_FILL_DELTA_EPSILON:
                logger.info(
                    "Broker fill timing pending_id=%s exchange=%s batch=%s read_ms=%.1f persist_ms=%.1f",
                    order_id, exchange_id, batched, read_ms, (time.monotonic() - read_started) * 1000 - read_ms,
                )
                _pstr = f", profit={profit:.4f}" if profit is not None else ""
                append_strategy_log(
                    strategy_id,
                    "trade",
                    f"Broker fill synced: {signal_type} {symbol} filled={delta:.12g} @ {delta_avg:.12g}{_pstr} "
                    f"(exchange={exchange_id}, pending_id={order_id}, cumulative_filled={cumulative_filled:.12g})",
                )

        terminal_notice = broker_terminal_notice(
            exchange_id=exchange_id, row=row, payload=payload, raw=result.raw,
            status=status, filled=cumulative_filled, order_id=order_id,
        )

        self._update_alpaca_sent_order_snapshot(
            order_id=order_id,
            status=new_status,
            exchange_status=status,
            filled=cumulative_filled,
            avg_price=cumulative_avg,
            exchange_response_json=raw_json,
            final=status in FINAL_BROKER_STATUSES,
            fee_status=fee_status,
            fee_source="rest" if fee_status in {"actual", "actual_zero"} else "",
        )
        if terminal_notice:
            append_strategy_log(strategy_id, *terminal_notice)

    def _sync_live_sent_orders(self, limit: int = 50) -> None:
        """Reconcile submitted crypto orders, including durable resting limits."""
        rows = self._fetch_live_sent_orders(limit=limit)
        fee_attempts: Dict[tuple[str, int, str], int] = {}
        for row in _reconciliation_rows(rows, getattr(self, "_sync_wake", None)):
            if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
                break
            if not allow_fee_reconciliation_attempt(row, fee_attempts, self._fee_sync_batch_per_account):
                continue
            if not self._should_rest_reconcile(row):
                continue
            try:
                self._sync_one_live_sent_order(row)
            except Exception as exc:
                restore_live_sent_order_after_sync_error(row, exc)
                logger.warning(
                    "Live fill sync failed: pending_id=%s exchange=%s err=%s",
                    row.get("id"),
                    row.get("exchange_id"),
                    exc,
                    exc_info=True,
                )

    def _should_rest_reconcile(self, row: Dict[str, Any]) -> bool:
        if bool(row.get("fee_reconciliation_needed")):
            return True
        exchange_id = str(row.get("exchange_id") or "").lower()
        credential_id = int(row.get("credential_id") or 0)
        market_type = str(row.get("market_type") or "").lower()
        key = (exchange_id, credential_id, market_type)
        audit_key = (*key, int(row.get("id") or 0))
        with self._lock:
            for scope in (key, (exchange_id, credential_id, "all")):
                if scope not in self._exchange_catchups:
                    continue
                # Invalidate every matching order, including later query pages.
                self._last_stream_audit = {
                    order_key: checked_at
                    for order_key, checked_at in self._last_stream_audit.items()
                    if not (order_key[:2] == scope[:2] and
                            (scope[2] == "all" or order_key[2] == scope[2]))
                }
                self._exchange_catchups.discard(scope)
        try:
            from app.startup import get_execution_stream_supervisor

            healthy = get_execution_stream_supervisor().is_healthy(
                exchange_id=exchange_id,
                credential_id=credential_id,
                market_type=market_type,
            )
        except Exception:
            healthy = False
        if not healthy:
            return True
        now = time.monotonic()
        with self._lock:
            last = self._last_stream_audit.get(audit_key)
            if last is None or now - last >= self._stream_audit_sec:
                self._last_stream_audit[audit_key] = now
                # Completed orders eventually leave the query; bound the cache
                # without delaying audits for newly discovered orders.
                if len(self._last_stream_audit) > 10000:
                    self._last_stream_audit = {
                        order_key: checked_at
                        for order_key, checked_at in self._last_stream_audit.items()
                        if now - checked_at < self._stream_audit_sec
                    }
                return True
        return False

    def _fetch_live_sent_orders(self, limit: int = 50) -> List[Dict[str, Any]]:
        try:
            stale_sec = max(0, int(self._stale_processing_sec or 0))
            with get_db_connection() as db:
                cur = db.cursor()
                if stale_sec > 0:
                    cur.execute(REQUEUE_STALE_SQL, (stale_sec,))
                    db.commit()
                cur.execute(
                    FETCH_LIVE_SQL,
                    (stale_sec, int(self._fee_sync_retry_sec), int(limit)),
                )
                rows = cur.fetchall() or []
                cur.close()
            return rows
        except Exception as exc:
            logger.warning("fetch_live_sent_orders failed: %s", exc)
            return []

    def _claim_live_sent_order(self, order_id: int) -> Optional[Dict[str, Any]]:
        if int(order_id or 0) <= 0:
            return None
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                CLAIM_LIVE_SQL,
                (int(order_id), int(self._stale_processing_sec), int(self._fee_sync_retry_sec)),
            )
            row = cur.fetchone()
            db.commit()
            cur.close()
        return row if isinstance(row, dict) else None

    @request_priority()
    def _sync_one_live_sent_order(self, row: Dict[str, Any]) -> None:
        order_id = int(row.get("id") or 0)
        claimed = self._claim_live_sent_order(order_id)
        if not claimed:
            return
        row["sync_claimed_at"] = claimed.get("updated_at")
        row = claimed
        payload = json_object(row.get("payload_json"))

        strategy_id = int(payload.get("strategy_id") or row.get("strategy_id") or 0)
        symbol = str(payload.get("symbol") or row.get("symbol") or "").strip()
        market_type = str(payload.get("market_type") or row.get("market_type") or "swap").strip().lower()
        exchange_order_id = str(row.get("exchange_order_id") or "").strip()
        client_order_id = str(row.get("client_order_id") or "").strip()
        exchange_id = str(row.get("exchange_id") or "").strip().lower()
        if strategy_id <= 0 or not symbol or (not exchange_order_id and not client_order_id):
            self._mark_failed(order_id=order_id, error="live_fill_sync_invalid_order_context")
            return

        sc = load_strategy_configs(strategy_id)
        exchange_config = resolve_exchange_config(
            sc.get("exchange_config") or {},
            user_id=int(sc.get("user_id") or row.get("user_id") or 1),
        )
        try:
            exchange_config = bind_instrument_product_contract(
                exchange_config, sc.get("trading_config") if isinstance(sc.get("trading_config"), dict) else {}, symbol=symbol,
                exchange_id=exchange_id or str(exchange_config.get("exchange_id") or ""),
                market_type=market_type)
            client = create_client(exchange_config, market_type=market_type, user_id=int(sc.get("user_id") or 0))
            dispatch_requested_cancel(client, row, payload, exchange_config)
            sync_raw: Dict[str, Any] = {}
            if exchange_id == "ibkr" and hasattr(client, "get_order_status"):
                broker_result = (
                    client.get_order_status(exchange_order_id)
                    if exchange_order_id
                    else client.get_order_status_by_client_id(client_order_id)
                )
                if not exchange_order_id and str(broker_result.order_id or "").strip():
                    exchange_order_id = str(broker_result.order_id)
                    self._bind_reconciled_exchange_order_id(
                        order_id=order_id,
                        exchange_id=exchange_id,
                        market_type=market_type,
                        client_order_id=client_order_id,
                        exchange_order_id=exchange_order_id,
                        observed_filled=float(broker_result.filled or 0.0),
                    )
                cumulative_filled = float(broker_result.filled or 0.0)
                cumulative_avg = float(broker_result.avg_price or 0.0)
                exchange_status = normalize_live_order_status(broker_result.status)
                broker_raw = getattr(broker_result, "raw", {})
                sync_raw = broker_raw if isinstance(broker_raw, dict) else {}
            else:
                cumulative_filled, cumulative_avg, exchange_status = query_grid_order_fill(
                    client,
                    symbol=symbol,
                    market_type=market_type,
                    exchange_order_id=exchange_order_id,
                    client_order_id=client_order_id,
                    exchange_config=exchange_config,
                )
                if cumulative_filled > 0:
                    try:
                        sync_raw = wait_live_order_fill(
                            client=client,
                            symbol=symbol,
                            order_id=exchange_order_id,
                            client_order_id=client_order_id,
                            market_type=market_type,
                            exchange_config=exchange_config,
                            max_wait_sec=0.0,
                            phase="reconcile",
                        )
                    except Exception as fee_exc:
                        logger.debug(
                            "Live fee reconciliation unavailable: pending_id=%s exchange=%s err=%s",
                            order_id,
                            exchange_id,
                            fee_exc,
                        )
                        sync_raw = {}
        except Exception as exc:
            if row.get("dispatch_note") in {"live_fill_sync:claim:filled", "live_fill_sync:claim:cancelled"}:
                raise
            self._update_live_sent_order_snapshot(
                order_id=order_id,
                status="sent",
                exchange_status="sync_error",
                filled=float(row.get("filled") or 0.0),
                avg_price=float(row.get("avg_price") or 0.0),
                exchange_response_json=json.dumps({"error": str(exc)}, ensure_ascii=False),
            )
            return

        cumulative_filled = max(0.0, float(cumulative_filled or 0.0))
        cumulative_avg = max(0.0, float(cumulative_avg or 0.0))
        exchange_status = str(exchange_status or "unknown").strip().lower()
        previous_filled = max(0.0, float(row.get("filled") or 0.0))
        previous_avg = max(0.0, float(row.get("avg_price") or 0.0))
        tracked_previous_filled, tracked_previous_avg = tracked_fill_baseline(
            row,
            exchange_order_id=exchange_order_id,
            previous_filled=previous_filled,
            previous_avg=previous_avg,
        )
        delta = cumulative_filled - tracked_previous_filled
        aggregate_filled = previous_filled
        aggregate_avg = previous_avg
        evidence_quantity = float(sync_raw.get('filled') or 0)
        if evidence_quantity > 0 and evidence_quantity + 1e-12 < cumulative_filled:
            sync_raw = {}
        cumulative_fees = _fee_breakdown_snapshot(sync_raw)
        from app.services.execution_streams.fill_snapshot import combine_pending_snapshot
        combined, _ = combine_pending_snapshot(dict(exchange_order_id=exchange_order_id,
            cumulative_quantity=cumulative_filled, cumulative_average_price=cumulative_avg,
            order_status=exchange_status, _snapshot_fees=cumulative_fees), row)
        other_fees = combined.get('_other_fees', {})
        aggregate_fees = dict(cumulative_fees)
        for currency, value in other_fees.items():
            aggregate_fees[currency] = aggregate_fees.get(currency, 0.0) + value
        previous_fees = _previous_fee_breakdown(row)
        fee_deltas = incremental_fees(cumulative_fees, previous_fees)
        commission_delta, commission_ccy = fee_storage_values(fee_deltas)

        if cumulative_filled > ALPACA_FILL_DELTA_EPSILON and cumulative_avg > 0:
            delta_avg = cumulative_avg
            if delta > ALPACA_FILL_DELTA_EPSILON and tracked_previous_filled > 0 and tracked_previous_avg > 0:
                delta_notional = (
                    cumulative_filled * cumulative_avg
                    - tracked_previous_filled * tracked_previous_avg
                )
                if delta_notional > 0:
                    delta_avg = delta_notional / delta
            if previous_filled > 0 and previous_avg > 0:
                aggregate_notional = previous_filled * previous_avg + delta * delta_avg
                aggregate_filled = previous_filled + delta
                aggregate_avg = aggregate_notional / aggregate_filled
            else:
                aggregate_filled = previous_filled + delta
                aggregate_avg = delta_avg
            if '_other_fees' in combined:
                aggregate_filled = combined['cumulative_quantity']
                aggregate_avg = combined['cumulative_average_price']
            if delta <= ALPACA_FILL_DELTA_EPSILON:
                delta = 0.0
                aggregate_filled = previous_filled
                aggregate_avg = previous_avg
            signal_type = str(payload.get("signal_type") or row.get("signal_type") or "")
            commission_quote = fee_breakdown_to_quote(
                client,
                symbol=symbol,
                fees=fee_deltas,
                fill_price=delta_avg,
            )
            protection_result: List[Dict[str, Any]] = []
            try:
                protection_result = self._attach_native_protection(
                    client=client,
                    payload=payload,
                    symbol=symbol,
                    signal_type=signal_type,
                    quantity=max(0.0, delta),
                    entry_price=delta_avg,
                    exchange_config=exchange_config,
                    market_type=market_type,
                    client_order_id=self._protection_client_order_id(order_id, aggregate_filled),
                )
                self._register_native_protection_bindings(
                    order_id=order_id,
                    responses=protection_result,
                    exchange_id=exchange_id,
                    market_type=market_type,
                )
            except Exception as exc:
                append_strategy_log(
                    strategy_id,
                    "error",
                    f"Native protection placement failed; runtime protection remains active: {symbol}: {exc}",
                )
            persist_strategy_fill(
                strategy_id=strategy_id,
                symbol=symbol,
                signal_type=signal_type,
                filled=delta,
                cumulative_filled=aggregate_filled,
                cumulative_average_price=aggregate_avg,
                cumulative_fees=aggregate_fees,
                cumulative_commission_quote=fee_breakdown_to_quote(client, symbol=symbol, fees=aggregate_fees, fill_price=aggregate_avg),
                avg_price=delta_avg,
                exchange_config=exchange_config,
                market_type=market_type,
                order_id=order_id,
                fill_source="worker_live_fill_sync",
                commission=commission_delta,
                commission_ccy=commission_ccy,
                commission_quote=commission_quote,
                close_reason=trade_close_reason_from_payload(payload, signal_type),
                strategy_run_id=int(payload.get("strategy_run_id") or row.get("strategy_run_id") or 0),
                order_intent_id=int(payload.get("order_intent_id") or row.get("order_intent_id") or 0),
                exchange_id=exchange_id,
                exchange_order_id=exchange_order_id,
                raw_fill={
                    "status": exchange_status,
                    "cumulative_filled": cumulative_filled,
                    "native_protection": protection_result,
                },
            )
            if delta > 0:
                append_strategy_log(
                    strategy_id,
                    "trade",
                    f"Exchange fill synced: {signal_type} {symbol} filled={delta:.12g} @ {delta_avg:.12g}",
                )

        if delta > ALPACA_FILL_DELTA_EPSILON and cumulative_avg <= 0:
            exchange_status = "fill_price_missing"

        if delta <= ALPACA_FILL_DELTA_EPSILON:
            aggregate_filled = previous_filled
            aggregate_avg = previous_avg

        fee_backfilled = 0

        synced_fee_status = str(sync_raw.get("fee_status") or "").strip().lower()
        if synced_fee_status not in {"actual", "actual_zero"}:
            if cumulative_fees:
                synced_fee_status = (
                    "actual"
                    if any(abs(float(value or 0.0)) > 1e-18 for value in cumulative_fees.values())
                    else "actual_zero"
                )
            else:
                synced_fee_status = "pending"

        requested_qty = max(
            0.0,
            float(payload.get("amount") or row.get("amount") or aggregate_filled or 0.0),
        )
        queue_status, executable_qty = reconciled_queue_status(
            client,
            exchange_id=exchange_id,
            symbol=symbol,
            market_type=market_type,
            requested=requested_qty,
            filled=aggregate_filled,
            avg_price=aggregate_avg,
            exchange_status=exchange_status,
            exchange_config=exchange_config if isinstance(exchange_config, dict) else {},
        )

        queue_status, response_snapshot = reconciled_close_snapshot(
            row=row, queue_status=queue_status, exchange_status=exchange_status,
            aggregate_filled=aggregate_filled, aggregate_avg=aggregate_avg,
            requested_qty=requested_qty, executable_qty=executable_qty,
            cumulative_filled=cumulative_filled, cumulative_avg=cumulative_avg,
            cumulative_fees=cumulative_fees,
        )

        self._update_live_sent_order_snapshot(
            order_id=order_id,
            status=queue_status,
            exchange_status=exchange_status,
            filled=aggregate_filled,
            avg_price=aggregate_avg,
            exchange_response_json=json.dumps(response_snapshot, ensure_ascii=False),
            dispatch_note=(
                "live_fee_sync:retry"
                if queue_status == "filled" and not cumulative_fees and delta <= ALPACA_FILL_DELTA_EPSILON
                else ""
            ),
            fee_status=synced_fee_status,
            fee_source="rest" if synced_fee_status in {"actual", "actual_zero"} else "",
        )

        if fee_backfilled:
            append_strategy_log(
                strategy_id,
                "info",
                f"Exchange fee reconciled: {symbol} rows={fee_backfilled}",
            )

    @staticmethod
    def _protection_client_order_id(order_id: int, cumulative_filled: float) -> str:
        scope = f"{int(order_id)}:{max(0.0, float(cumulative_filled or 0.0)):.12f}"
        digest = hashlib.blake2s(scope.encode("utf-8"), digest_size=5).hexdigest()
        return f"qdprot{int(order_id)}-{digest}"

    @staticmethod
    def _attach_native_protection(
        *,
        client: Any,
        payload: Dict[str, Any],
        symbol: str,
        signal_type: str,
        quantity: float,
        entry_price: float,
        exchange_config: Dict[str, Any],
        market_type: str,
        client_order_id: str,
    ) -> List[Dict[str, Any]]:
        if quantity <= 0:
            return []
        sig = str(signal_type or "").strip().lower()
        if sig not in {"open_long", "add_long", "open_short", "add_short"}:
            return []
        if str(market_type or "").strip().lower() != "swap":
            return []

        from app.services.live_trading.native_protection import (
            NativeProtectionRequest,
            place_native_protection_orders,
            protection_prices_from_payload,
        )

        pos_side = "short" if "short" in sig else "long"
        stop, take, trailing, activation = protection_prices_from_payload(
            payload,
            entry_price=float(entry_price or 0.0),
            pos_side=pos_side,
        )
        if stop <= 0 and take <= 0 and trailing <= 0:
            return []
        margin_mode = str(
            payload.get("margin_mode")
            or payload.get("marginMode")
            or exchange_config.get("margin_mode")
            or exchange_config.get("marginMode")
            or "cross"
        ).strip().lower()
        request = NativeProtectionRequest(
            symbol=str(symbol),
            pos_side=pos_side,
            quantity=float(quantity or 0.0),
            entry_price=float(entry_price or 0.0),
            stop_loss_price=stop,
            take_profit_price=take,
            trailing_stop_pct=trailing,
            trailing_activation_pct=activation,
            margin_mode="isolated" if margin_mode in ("isolated", "iso") else "cross",
            leverage=float(payload.get("leverage") or exchange_config.get("leverage") or 1.0),
            product_type=str(
                payload.get("product_type")
                or payload.get("productType")
                or exchange_config.get("product_type")
                or exchange_config.get("productType")
                or "USDT-FUTURES"
            ),
            margin_coin=str(
                payload.get("margin_coin")
                or payload.get("marginCoin")
                or exchange_config.get("margin_coin")
                or exchange_config.get("marginCoin")
                or "USDT"
            ),
            client_order_id=str(client_order_id or ""),
        )
        return place_native_protection_orders(client, request)

    def _update_live_sent_order_snapshot(
        self,
        *,
        order_id: int,
        status: str,
        exchange_status: str,
        filled: float,
        avg_price: float,
        exchange_response_json: str,
        dispatch_note: str = "",
        fee_status: str = "pending",
        fee_source: str = "",
    ) -> None:
        exchange_response_json = _redact_exchange_json(exchange_response_json)
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT * FROM pending_orders WHERE id = %s FOR UPDATE", (int(order_id),))
            previous = cur.fetchone() or {}
            if previous.get("status") in {"filled", "failed", "cancelled"}:
                cur.close()
                return
            note = previous.get("dispatch_note")
            if (float(previous.get("filled") or 0) > filled
                    or note == "live_fill_sync:claim:filled" and status != "filled"
                    or note == "live_fill_sync:claim:cancelled" and status not in {"cancelled", "filled"}):
                cur.close()
                raise ValueError("live_fill_sync_stale_snapshot")
            cur.execute(
                """
                UPDATE pending_orders
                SET status = %s,
                    dispatch_note = %s,
                    last_error = CASE WHEN %s = 'failed' THEN 'exchange order rejected' ELSE '' END,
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
                    exchange_response_json = (COALESCE(NULLIF(exchange_response_json, ''), '{}')::jsonb || %s::jsonb)::text,
                    executed_at = CASE WHEN %s > 0 THEN COALESCE(executed_at, NOW()) ELSE executed_at END,
                    updated_at = NOW()
                WHERE id = %s AND COALESCE(filled, 0) <= %s
                """,
                (
                    str(status or "sent"),
                    str(dispatch_note or f"live_fill_sync:{exchange_status or 'unknown'}"),
                    str(status or "sent"),
                    float(filled or 0.0),
                    float(avg_price or 0.0),
                    str(fee_status or "pending"),
                    str(fee_status or "pending"),
                    str(fee_status or "pending"),
                    str(fee_source or ""),
                    str(exchange_response_json or ""),
                    float(filled or 0.0),
                    int(order_id),
                    float(filled or 0.0),
                ),
            )
            cur.execute(
                """
                UPDATE strategy_order_intents soi
                SET status = CASE
                        WHEN %s = 'filled' THEN 'filled'
                        WHEN %s = 'cancelled' THEN 'cancelled'
                        WHEN po.status = 'failed' THEN 'rejected'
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
                    float(filled or 0.0),
                    int(order_id),
                ),
            )
            if filled > 0 or exchange_status in {"new", "open", "live", "accepted", "partial", "filled", "submitted"}:
                record_pending_order_outcome(cur, {**previous, "filled": filled}, accepted=True)
            elif exchange_status == "rejected" and previous.get("status") not in {"failed", "cancelled", "filled"}:
                from app.services.pending_orders.error_classification import order_rejection_reason
                record_pending_order_outcome(cur, previous, accepted=False, reason=order_rejection_reason(exchange_response_json))
            db.commit()
            cur.close()
        publish_order_snapshot_change(previous, status, filled)

    def _fetch_pending_orders(self, limit: int = 50, *, live: bool) -> List[Dict[str, Any]]:
        try:
            # Best-effort: requeue stale "processing" rows to avoid deadlocks after crashes.
            try:
                stale_sec = int(self._stale_processing_sec or 0)
            except Exception:
                stale_sec = 0
            if stale_sec > 0:
                if live:
                    self._recover_stale_submissions(stale_sec)
                with get_db_connection() as db:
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

            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(PENDING_ACCOUNT_HEADS_SQL, (live, live, int(limit)))
                rows = cur.fetchall() or []
                cur.close()
            now_ts = time.time()
            eligible: List[Dict[str, Any]] = []
            for row in rows:
                try:
                    _, not_before = decode_queued_execution_payload(row.get("payload_json"))
                except ExecutionContractError:
                    # Reject this row only after the dispatch loop claims it.
                    not_before = 0.0
                if not_before > now_ts:
                    continue
                eligible.append(row)
            return eligible
        except Exception as e:
            logger.warning(f"fetch_pending_orders failed: {e}")
            return []

    def _mark_processing(self, order_id: int) -> bool:
        return claim_pending_order(order_id)

    @order_path("strategy")
    @_serialized_live_dispatch
    @trade_service.command()
    def _dispatch_one(self, order_row: Dict[str, Any]) -> None:
        from app.services.strategy_runtime.cancellations import intercept_cancelled_dispatch
        order_id = int(order_row["id"])
        try:
            payload, _retry_at = decode_queued_execution_payload(order_row.get("payload_json"))
        except ExecutionContractError as exc:
            self._mark_failed(order_id=order_id, error=f"execution_contract:{exc.code}")
            return
        if intercept_cancelled_dispatch(order_row):
            return

        try:
            contract = resolve_queued_execution_contract(order_row, payload)
            validate_persisted_strategy_mode(contract, load_strategy_configs)
        except ExecutionContractError as exc:
            self._mark_failed(order_id=order_id, error=f"execution_contract:{exc.code}")
            return
        except Exception:
            self._mark_failed(order_id=order_id, error="execution_contract:strategy_unavailable")
            return

        mode = contract.mode
        signal_type = contract.signal_type
        symbol = contract.symbol
        strategy_id = contract.strategy_id
        price = float(payload.get("price") or order_row.get("price") or 0.0)
        amount = float(payload.get("amount") or order_row.get("amount") or 0.0)
        direction = "short" if "short" in str(signal_type) else "long"
        notification_config = payload.get("notification_config") or {}
        strategy_name = str(payload.get("strategy_name") or "").strip()
        if not strategy_name:
            # Best-effort: load from DB for nicer notifications.
            strategy_name = self._load_strategy_name(int(strategy_id or 0)) if strategy_id else ""
        if not strategy_name:
            strategy_name = f"Strategy_{strategy_id}"

        if mode == "signal":
            from app.services.pending_orders.signal_execution import dispatch_virtual_signal_order

            dispatch_virtual_signal_order(
                worker=self,
                order_row=order_row,
                payload=payload,
                order_id=order_id,
                strategy_id=strategy_id,
                strategy_name=strategy_name,
                signal_type=signal_type,
                symbol=symbol,
                price=price,
                amount=amount,
                direction=direction,
                notification_config=notification_config,
                append_log=append_strategy_log,
                logger=logger,
            )
            return

        if mode == "live":
            self._execute_live_order(order_id=order_id, order_row=order_row, payload=payload)
            return

        self._mark_failed(order_id=order_id, error=f"unsupported_execution_mode:{mode}")

    def _load_notification_config(self, strategy_id: int) -> Dict[str, Any]:
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    "SELECT notification_config FROM qd_strategies_trading WHERE id = ?",
                    (int(strategy_id),),
                )
                row = cur.fetchone() or {}
                cur.close()
            s = row.get("notification_config") or ""
            if isinstance(s, dict):
                return s
            if isinstance(s, str) and s.strip():
                try:
                    obj = json.loads(s)
                    return obj if isinstance(obj, dict) else {}
                except Exception:
                    return {}
            return {}
        except Exception:
            return {}

    @staticmethod
    def _as_float(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except Exception:
            return float(default)

    def _estimate_min_order_notional(
        self,
        client: Any,
        *,
        symbol: str,
        price: float,
        exchange_id: str,
        market_type: str,
        market_order: bool = True,
    ) -> Tuple[float, float]:
        """Best-effort estimate from the shared exchange-native rule provider."""
        del market_order
        px = float(price or 0.0)
        if px <= 0 or client is None:
            return 0.0, 0.0
        try:
            rules = self._instrument_rules.get_rules(
                symbol,
                exchange_id=exchange_id,
                market_type=market_type,
                client=client,
            )
            min_qty = max(0.0, float(rules.min_amount or 0.0))
            min_notional = max(0.0, float(rules.min_notional or 0.0))
            if min_qty > 0:
                min_notional = max(min_notional, min_qty * px)
            return max(0.0, min_qty), max(0.0, min_notional)
        except Exception:
            return 0.0, 0.0

    def _friendly_order_error(
        self,
        error: Any,
        *,
        client: Any,
        exchange_id: str,
        market_type: str = "swap",
        symbol: str,
        signal_type: str,
        amount: float,
        price: float,
        payload: Dict[str, Any],
    ) -> str:
        raw = str(error or "")
        from app.services.pending_orders.error_classification import classify_exchange_order_error

        classification = classify_exchange_order_error(raw)
        category = str(classification.get("category") or "exchange_rejected")
        if category == "transport":
            return (
                "Temporary exchange/network failure; the order was not confirmed. "
                f"The exchange order state must be reconciled before any retry. Details: {raw}"
            )
        if category == "insufficient_funds":
            return (
                "Insufficient free balance or margin for this order. "
                "Reduce the strategy allocation or free account collateral. "
                f"Details: {raw}"
            )
        if category != "order_size":
            return raw

        px = float(price or payload.get("ref_price") or 0.0)
        qty = float(amount or 0.0)
        actual_notional = qty * px if px > 0 else 0.0
        min_qty, min_notional = self._estimate_min_order_notional(
            client,
            symbol=str(symbol or ""),
            price=px,
            exchange_id=exchange_id,
            market_type=market_type,
            market_order=True,
        )
        sizing = payload.get("sizing") if isinstance(payload, dict) else {}
        sizing = sizing if isinstance(sizing, dict) else {}
        source = str(sizing.get("source") or "unknown")
        entry_pct = sizing.get("entry_pct")
        capital = sizing.get("current_equity")
        if capital is None:
            capital = sizing.get("initial_capital")
        leverage = sizing.get("leverage") or payload.get("leverage")

        parts = [
            raw,
            (
                f"actual notional is about {actual_notional:.4f} USDT"
                if actual_notional > 0
                else f"actual order quantity is {format_decimal(qty)}"
            ),
        ]
        if min_notional > 0:
            parts.append(f"minimum notional is about {min_notional:.4f} USDT at the current price")
        elif min_qty > 0:
            parts.append(f"exchange minimum quantity is about {format_decimal(min_qty)}")
        if capital is not None or entry_pct is not None or leverage is not None:
            parts.append(
                "sizing="
                f"capital={self._as_float(capital, 0.0):.4f}, "
                f"entry_pct={self._as_float(entry_pct, 0.0):.4f}%, "
                f"leverage={self._as_float(leverage, 1.0):.4f}x, "
                f"source={source}"
            )
        parts.append(
            (
                "The remaining strategy position is below the exchange lot/minimum size; "
                "reconcile the residual position instead of increasing capital or leverage."
                if str(signal_type or "").startswith(("close_", "reduce_"))
                else "Increase capital, entry percentage, or leverage, or choose a symbol "
                "that meets the minimum order size."
            )
        )
        return "; ".join(parts)

    def _log_live_order_sizing(
        self,
        *,
        strategy_id: int,
        client: Any,
        exchange_id: str,
        market_type: str,
        symbol: str,
        signal_type: str,
        reduce_only: bool,
        amount: float,
        ref_price: float,
        leverage: float,
        payload: Dict[str, Any],
        phases: Dict[str, Any],
    ) -> None:
        if reduce_only or signal_type not in ("open_long", "open_short", "add_long", "add_short"):
            return
        try:
            min_qty, min_notional = self._estimate_min_order_notional(
                client,
                symbol=str(symbol or ""),
                price=float(ref_price or 0.0),
                exchange_id=exchange_id,
                market_type=market_type,
                market_order=True,
            )
            sizing = payload.get("sizing") if isinstance(payload, dict) else {}
            sizing = sizing if isinstance(sizing, dict) else {}
            capital = sizing.get("current_equity")
            if capital is None:
                capital = sizing.get("initial_capital")
            append_strategy_log(
                strategy_id,
                "info",
                (
                    "Live order sizing: "
                    f"capital={self._as_float(capital, 0.0):.4f}, "
                    f"entry_pct={self._as_float(sizing.get('entry_pct'), 0.0):.4f}%, "
                    f"leverage={self._as_float(sizing.get('leverage') or leverage, 1.0):.4f}x, "
                    f"price={format_decimal(ref_price, decimal_places=8)}, "
                    f"final_qty={format_decimal(amount)}, "
                    f"min_qty={format_decimal(min_qty)}, "
                    f"min_notional={float(min_notional or 0.0):.4f}, "
                    f"source={sizing.get('source') or 'unknown'}"
                ),
            )
            phases["sizing_check"] = {
                "amount": float(amount or 0.0),
                "ref_price": float(ref_price or 0.0),
                "min_qty": float(min_qty or 0.0),
                "min_notional": float(min_notional or 0.0),
                "sizing": sizing,
            }
        except Exception:
            return

    def _load_strategy_name(self, strategy_id: int) -> str:
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute("SELECT strategy_name FROM qd_strategies_trading WHERE id = ?", (int(strategy_id),))
                row = cur.fetchone() or {}
                cur.close()
            return str(row.get("strategy_name") or "").strip()
        except Exception:
            return ""

    def _execute_stock_broker_order(
        self,
        *,
        order_id: int,
        order_row: Dict[str, Any],
        payload: Dict[str, Any],
        client: Any,
        ctx: Any,
        exchange_id: str,
        notify,
        console,
    ) -> None:
        client_order_id = make_client_order_id(
            exchange_id=exchange_id,
            strategy_id=ctx.strategy_id,
            order_id=order_id,
        )
        self._execute_alpaca_order(
            order_id=order_id,
            order_row=order_row,
            payload=payload,
            client=client,
            strategy_id=ctx.strategy_id,
            exchange_config=ctx.exchange_config,
            market_category=ctx.market_category,
            exchange_id=exchange_id,
            client_order_id=client_order_id,
            prepare_submission=self._broker_submission_preparer(
                order_id=order_id,
                exchange_id=exchange_id,
                market_type=ctx.market_type,
                client_order_id=client_order_id,
            ),
            _notify_live_best_effort=notify,
            _console_print=console,
        )

    def _reject_equity_session_order(self, order_id: int, strategy_id: int, error: str) -> None:
        self._mark_failed(order_id=order_id, error=error)
        append_strategy_log(
            strategy_id, "info",
            f"Unsubmitted equity instruction expired ({error}); no automatic replay at next open. "
            f"The strategy will evaluate fresh conditions during trading hours. pending_id={order_id}",
        )

    def _live_order_notifier(self, order_id: int, order_row: dict, payload: dict, ctx) -> LiveOrderNotifier:
        return LiveOrderNotifier(
            order_id=order_id, strategy_id=ctx.strategy_id,
            order_row=order_row, payload=payload,
            notifier=self._notifier,
            load_notification_config=self._load_notification_config,
            load_strategy_name=self._load_strategy_name,
            resolved_exchange_id=ctx.exchange_id,
            resolved_credential_id=int(credential_id_from_exchange_config(ctx.exchange_config) or 0),
        )

    @staticmethod
    def _connect_live_order_client(ctx, order_id: int):
        from app.services.live_trading.order_warmup import prepare_dispatch_client
        return prepare_dispatch_client(ctx, order_id, create_client)

    def _execute_live_order(self, *, order_id: int, order_row: Dict[str, Any], payload: Dict[str, Any]) -> None:
        """
        Execute a pending order using direct exchange REST clients.
        """
        _console_print = console_print

        try:
            ctx = build_live_order_context(
                order_id=order_id,
                order_row=order_row,
                payload=payload,
                load_strategy_configs=load_strategy_configs,
                resolve_exchange_config=resolve_exchange_config,
                safe_exchange_config_for_log=safe_exchange_config_for_log,
            )
        except LiveOrderRejected as rejected:
            self._mark_failed(order_id=order_id, error=rejected.error)
            if rejected.console_message:
                _console_print(rejected.console_message)
            if rejected.strategy_id > 0:
                live_notifier = LiveOrderNotifier(
                    order_id=order_id,
                    strategy_id=rejected.strategy_id,
                    order_row=order_row,
                    payload=payload,
                    notifier=self._notifier,
                    load_notification_config=self._load_notification_config,
                    load_strategy_name=self._load_strategy_name,
                )
                live_notifier.notify(status="failed", error=rejected.error)
                if rejected.strategy_log:
                    append_strategy_log(rejected.strategy_id, "error", rejected.strategy_log)
            return

        strategy_id = ctx.strategy_id
        signal_type = ctx.signal_type
        symbol = ctx.symbol
        amount = ctx.amount
        cfg = ctx.cfg
        exchange_config = ctx.exchange_config
        safe_cfg = ctx.safe_exchange_config
        exchange_id = ctx.exchange_id
        market_category = ctx.market_category
        market_type = ctx.market_type

        session_error = equity_order_session_error(market_category, queued_at=order_row.get("created_at"))
        if session_error:
            self._reject_equity_session_order(order_id, strategy_id, session_error)
            return

        live_notifier = self._live_order_notifier(order_id, order_row, payload, ctx)
        _notify_live_best_effort = live_notifier.notify

        try:
            client = self._connect_live_order_client(ctx, order_id)
        except Exception as e:
            self._mark_failed(order_id=order_id, error=f"create_client_failed:{e}")
            _console_print(f"[worker] create_client_failed: strategy_id={strategy_id} pending_id={order_id} err={e}")
            _notify_live_best_effort(status="failed", error=f"create_client_failed:{e}")
            append_strategy_log(strategy_id, "error", f"Exchange client creation failed ({exchange_id}): {e}")
            if is_fatal_exchange_error(str(e)):
                auto_stop_live_strategy(int(strategy_id), str(e), source="pending_order_client")
            return

        # Check if this is an IBKR client (US stocks)
        global IBKRClient
        if IBKRClient is None:
            try:
                from app.services.ibkr_trading import IBKRClient as _IBKRClient
                IBKRClient = _IBKRClient
            except ImportError:
                pass

        if IBKRClient is not None and isinstance(client, IBKRClient):
            broker_client_oid = make_client_order_id(
                exchange_id="ibkr", strategy_id=strategy_id, order_id=order_id,
            )
            # Execute IBKR order (separate flow for stocks)
            self._execute_ibkr_order(
                order_id=order_id,
                order_row=order_row,
                payload=payload,
                client=client,
                strategy_id=strategy_id,
                exchange_config=exchange_config,
                client_order_id=broker_client_oid,
                market_category=market_category,
                prepare_submission=self._broker_submission_preparer(
                    order_id=order_id, exchange_id="ibkr", market_type=market_type,
                    client_order_id=broker_client_oid,
                ),
                _notify_live_best_effort=_notify_live_best_effort,
                _console_print=_console_print,
            )
            return

        global AlpacaClient
        if AlpacaClient is None:
            try:
                from app.services.alpaca_trading import AlpacaClient as _AlpacaClient
                AlpacaClient = _AlpacaClient
            except ImportError:
                pass

        from app.services.openapi_brokers import TigerClient, WebullClient, ForthrightClient
        stock_broker_id = ""
        if AlpacaClient is not None and isinstance(client, AlpacaClient):
            stock_broker_id = "alpaca"
        elif isinstance(client, (TigerClient, WebullClient, ForthrightClient)):
            stock_broker_id = exchange_id
        if stock_broker_id:
            self._execute_stock_broker_order(
                order_id=order_id,
                order_row=order_row,
                payload=payload,
                client=client,
                ctx=ctx,
                exchange_id=stock_broker_id,
                notify=_notify_live_best_effort,
                console=_console_print,
            )
            return

        global FutuClient
        if FutuClient is None:
            try:
                from app.services.futu_trading import FutuClient as _FutuClient
                FutuClient = _FutuClient
            except ImportError:
                pass

        if FutuClient is not None and isinstance(client, FutuClient):
            try:
                self._execute_futu_order(
                    order_id=order_id,
                    order_row=order_row,
                    payload=payload,
                    client=client,
                    strategy_id=strategy_id,
                    exchange_config=exchange_config,
                    market_category=market_category,
                    _notify_live_best_effort=_notify_live_best_effort,
                    _console_print=_console_print,
                )
            finally:
                try:
                    client.disconnect()
                except Exception:
                    pass
            return

        sig = str(signal_type or "").strip().lower()
        # Spot does not support short signals in this system.
        if market_type == "spot" and "short" in sig:
            self._mark_failed(order_id=order_id, error="spot_market_does_not_support_short_signals")
            _console_print(f"[worker] order rejected: strategy_id={strategy_id} pending_id={order_id} spot short not supported")
            _notify_live_best_effort(status="failed", error="spot_market_does_not_support_short_signals")
            append_strategy_log(strategy_id, "error", f"Order rejected: spot market does not support short signals ({symbol} {signal_type})")
            return

        # Unified maker->market fallback settings
        # Priority: payload config > environment variable > default value
        _default_order_mode = os.getenv("ORDER_MODE", "market").strip().lower()
        _default_maker_wait_sec = float(os.getenv("MAKER_WAIT_SEC", "10"))
        _default_maker_offset_bps = float(os.getenv("MAKER_OFFSET_BPS", "2"))

        order_mode = str(payload.get("order_mode") or payload.get("orderMode") or _default_order_mode).strip().lower()
        execution_algo = str(payload.get("execution_algo") or "").strip().lower()
        if execution_algo == "market":
            order_mode = "market"
        elif execution_algo in ("limit_then_market", "maker", "maker_then_market"):
            order_mode = "maker_then_market"
        elif execution_algo == "limit":
            order_mode = "limit"
        maker_wait_sec = float(payload.get("maker_wait_sec") or payload.get("makerWaitSec") or _default_maker_wait_sec)
        maker_offset_bps = float(payload.get("maker_offset_bps") or payload.get("makerOffsetBps") or _default_maker_offset_bps)
        if maker_wait_sec <= 0:
            maker_wait_sec = _default_maker_wait_sec if _default_maker_wait_sec > 0 else 10.0
        if maker_offset_bps < 0:
            maker_offset_bps = 0.0
        maker_offset = maker_offset_bps / 10000.0

        ref_price = float(payload.get("ref_price") or payload.get("price") or order_row.get("price") or 0.0)

        side, pos_side, reduce_only = signal_to_side_pos_reduce(signal_type)

        from app.services.live_trading.position_query import query_exchange_position_size

        # Leverage handling (best-effort):
        # - For OKX swap, leverage must be set via private endpoint; otherwise exchange defaults apply.
        # - For other exchanges, leverage setting is not implemented yet in this local client.
        leverage = payload.get("leverage")
        if leverage is None:
            leverage = cfg.get("leverage")
        try:
            leverage = float(leverage or 1.0)
        except Exception:
            leverage = 1.0
        if leverage <= 0:
            leverage = 1.0

        # Reconciliation owns the full-account mirror. Dispatch validates this
        # order against a fresh exchange read and the strategy allocation ledger.
        preflight_started = time.monotonic()
        pre_position_qty = 0.0
        try:
            pre_position_qty = float(
                query_exchange_position_size(
                    client=client,
                    symbol=str(symbol),
                    pos_side=str(pos_side or ""),
                    market_type=str(market_type or "swap"),
                    exchange_config=exchange_config if isinstance(exchange_config, dict) else {},
                    strict=True,
                )
                or 0.0
            )
        except Exception as e:
            error = f"position_snapshot_failed:{e}"
            self._mark_failed(order_id=order_id, error=error)
            _notify_live_best_effort(status="failed", error=error)
            append_strategy_log(strategy_id, "error", f"Order rejected because the exchange position snapshot failed: {symbol}")
            return

        ownership_enabled = supports_position_coexistence(market_type, exchange_id)
        if not reduce_only and ownership_enabled:
            credential_id = credential_id_from_exchange_config(exchange_config)
            guard = evaluate_entry_position_guard(
                client=client,
                strategy_id=int(strategy_id),
                user_id=int(cfg.get("user_id") or order_row.get("user_id") or 1),
                credential_id=int(credential_id or 0),
                exchange_id=str(exchange_id or ""),
                market_type=str(market_type),
                symbol=str(symbol),
                side=str(pos_side),
                strategy_config=cfg,
                exchange_config=exchange_config if isinstance(exchange_config, dict) else {},
                account_qty=float(pre_position_qty),
                reference_price=float(ref_price or 0.0),
            )
            phases_ownership = guard.ownership
            if guard.error:
                self._mark_failed(order_id=order_id, error=guard.error)
                _notify_live_best_effort(status="failed", error=guard.error)
                if guard.log_message:
                    append_strategy_log(strategy_id, guard.log_level, guard.log_message)
                return

        # Collect raw exchange interactions / intermediate states for debugging & persistence.
        phases: Dict[str, Any] = {"pre_position_qty": pre_position_qty}
        if not reduce_only and ownership_enabled:
            phases["position_ownership"] = phases_ownership

        # Close/reduce: the strategy ledger is the ownership boundary.  The
        # exchange position/balance may only reduce the requested quantity.
        if reduce_only:
            try:
                amount, close_meta = resolve_reduce_only_quantity(
                    strategy_id=int(strategy_id),
                    symbol=str(symbol or ""),
                    pos_side=str(pos_side or ""),
                    requested_amount=float(amount or 0.0),
                    client=client,
                    market_type=str(market_type or "swap"),
                    exchange_config=exchange_config,
                    allow_exchange_fallback=False,
                    user_id=int(cfg.get("user_id") or order_row.get("user_id") or 1),
                    credential_id=int(credential_id_from_exchange_config(exchange_config) or 0),
                    exchange_position_qty=pre_position_qty,
                )
                if close_meta:
                    phases["close_size_resolve"] = close_meta
            except Exception as e:
                error = f"protected_position_check_failed:{e}"
                logger.error(f"[RiskControl] Failed to resolve close quantity: {e}")
                phases["close_size_resolve_error"] = str(e)
                self._mark_failed(order_id=order_id, error=error)
                _notify_live_best_effort(status="failed", error=error)
                append_strategy_log(
                    strategy_id,
                    "error",
                    f"Close rejected because protected inventory could not be verified: {symbol}",
                )
                return

        # Ensure ref price exists (used by maker pricing, fallbacks, and local DB snapshots).
        logger.info(
            "Order position preflight order_id=%s elapsed_ms=%.1f",
            order_id, (time.monotonic() - preflight_started) * 1000,
        )
        if ref_price <= 0:
            try:
                if isinstance(client, BinanceFuturesClient):
                    ref_price = float(client.get_mark_price(symbol=str(symbol)) or 0.0)
            except Exception:
                pass

        if requires_derivatives_account_configuration(
            market_type=market_type,
            reduce_only=reduce_only,
        ):
            try:
                from app.services.live_trading.account_configuration import configure_derivatives_account

                margin_mode = resolve_derivatives_margin_mode(
                    payload=payload,
                    strategy_config=cfg,
                    exchange_config=exchange_config,
                )
                phases["account_configuration"] = configure_derivatives_account(
                    client,
                    exchange_id=exchange_id,
                    symbol=str(symbol),
                    leverage=float(leverage or 1.0),
                    margin_mode=margin_mode,
                )
            except Exception as e:
                from app.services.pending_orders.leverage_retry import (
                    handle_derivatives_configuration_error as _hl,
                )
                if _hl(
                    error=e, order_id=order_id, strategy_id=strategy_id, symbol=str(symbol),
                    payload=payload, phases=phases, safe_cfg=safe_cfg, mark_failed=self._mark_failed,
                    append_log=append_strategy_log, console_print=_console_print,
                    notify=lambda **kw: _notify_live_best_effort(amount_hint=amount, price_hint=ref_price, **kw),
                ):
                    return

        fills = FillAccumulator()

        spot_quote_amt = 0.0
        spot_market_buy_uses_quote = False
        if market_type == "spot":
            from app.services.live_trading.spot_sizing import prepare_spot_live_order_sizes_safely

            amount, spot_quote_amt, spot_market_buy_uses_quote, spot_prepare = prepare_spot_live_order_sizes_safely(
                client, symbol=str(symbol), side=side, reduce_only=reduce_only,
                base_qty=float(amount or 0.0), ref_price=ref_price,
            )
            phases["spot_prepare" if "error" not in spot_prepare else "spot_prepare_error"] = spot_prepare
        if market_category == "Crypto":
            amount, phases["exchange_quantity_normalization"] = exchange_quantity_snapshot(
                client, exchange_id=exchange_id, symbol=symbol, market_type=market_type,
                requested=amount, exchange_config=exchange_config)
        # Decide if we should use limit-first flow.
        use_limit_first = order_mode in ("maker", "limit", "limit_first", "maker_then_market")

        remaining = float(amount or 0.0)
        # Close/reduce: retry the strategy-ledger lookup once after a sync.  A
        # missing strategy position still resolves to zero; account inventory
        # is never adopted as strategy-owned quantity.
        if (
            remaining <= 0
            and reduce_only
            and not (spot_market_buy_uses_quote and spot_quote_amt > 0)
        ):
            phases["close_size_retry"] = {"trigger": "zero_after_first_resolve"}
            try:
                logger.info(
                    "[CloseRetry] Close qty is 0 for strategy=%s %s %s; re-syncing positions",
                    strategy_id,
                    symbol,
                    signal_type,
                )
                self._sync_positions_best_effort(target_strategy_id=strategy_id)
                amount, retry_meta = resolve_reduce_only_quantity(
                    strategy_id=int(strategy_id),
                    symbol=str(symbol or ""),
                    pos_side=str(pos_side or ""),
                    requested_amount=float(payload.get("amount") or order_row.get("amount") or 0.0),
                    client=client,
                    market_type=str(market_type or "swap"),
                    exchange_config=exchange_config,
                    allow_exchange_fallback=False,
                    user_id=int(cfg.get("user_id") or order_row.get("user_id") or 1),
                    credential_id=int(credential_id_from_exchange_config(exchange_config) or 0),
                )
                if retry_meta:
                    phases["close_size_retry"].update(retry_meta)
                remaining = float(amount or 0.0)
                if remaining > 0 and market_type == "swap" and exchange_id == "bitget":
                    amount, phases["exchange_quantity_normalization"] = exchange_quantity_snapshot(
                        client, exchange_id=exchange_id, symbol=symbol, market_type=market_type,
                        requested=remaining, exchange_config=exchange_config, source="close_size_retry",
                    )
                    remaining = float(amount or 0.0)
                if remaining > 0:
                    logger.info(
                        "[CloseRetry] Resolved close qty=%s for strategy=%s %s %s",
                        remaining,
                        strategy_id,
                        symbol,
                        signal_type,
                    )
            except Exception as e:
                logger.warning(
                    "[CloseRetry] Re-sync/resolve failed: pending_id=%s strategy=%s err=%s",
                    order_id,
                    strategy_id,
                    e,
                )
                phases["close_size_retry"]["error"] = str(e)

        # Validate sellable inventory after every ledger retry and size conversion.
        if reduce_only and market_type == "spot" and side == "sell" and remaining > 0:
            try:
                from app.services.live_trading.spot_sizing import clamp_spot_close_quantity

                amount, spot_meta = clamp_spot_close_quantity(
                    client, symbol=str(symbol), requested_qty=remaining,
                )
                remaining = amount
                phases["spot_close_adjustment"] = spot_meta
                if remaining <= 0:
                    raise LiveTradingError("strategyRuntime.spotBalanceInsufficient")
            except Exception as exc:
                error = str(exc) if isinstance(exc, LiveTradingError) else "strategyRuntime.spotBalanceUnavailable"
                logger.warning("Spot close rejected: pending_id=%s, err=%s", order_id, exc)
                self._mark_failed(order_id=order_id, error=error)
                _notify_live_best_effort(status="failed", error=error, amount_hint=amount)
                append_strategy_log(strategy_id, "error", error)
                return

        self._log_live_order_sizing(
            strategy_id=strategy_id,
            client=client,
            exchange_id=exchange_id, market_type=market_type,
            symbol=symbol, signal_type=signal_type,
            reduce_only=reduce_only, amount=amount,
            ref_price=ref_price, leverage=leverage,
            payload=payload,
            phases=phases,
        )

        if remaining <= 0 and not (spot_market_buy_uses_quote and spot_quote_amt > 0):
            friendly_error = self._friendly_order_error(
                "invalid amount",
                client=client,
                exchange_id=exchange_id, market_type=market_type,
                symbol=symbol,
                signal_type=signal_type,
                amount=amount,
                price=ref_price,
                payload=payload,
            )
            self._mark_failed(order_id=order_id, error=friendly_error)
            _notify_live_best_effort(status="failed", error=friendly_error, amount_hint=amount)
            if reduce_only:
                append_strategy_log(
                    strategy_id,
                    "warning",
                    f"Close skipped: {friendly_error} for {symbol} {signal_type} "
                    f"(no position after sync; check exchange/DB alignment)",
                )
            else:
                append_strategy_log(
                    strategy_id,
                    "error",
                    f"Order rejected: {friendly_error} for {symbol} {signal_type}",
                )
            return

        limit_order_id = ""
        limit_client_oid = ""
        market_order_id = ""
        market_client_oid = make_client_order_id(
            exchange_id=exchange_id,
            strategy_id=strategy_id,
            order_id=order_id,
            phase="mkt",
        )
        try:
            limit_price = 0.0
            limit_price_was_clamped = False
            if execution_algo == "limit" or use_limit_first:
                explicit_limit_price = float(payload.get("limit_price") or 0.0)
                limit_price = explicit_limit_price or maker_limit_price(
                    ref_price=ref_price,
                    side=side,
                    maker_offset=maker_offset,
                )
                from app.services.live_trading.limit_price_safety import (
                    normalize_marketable_limit_price,
                )

                submitted_limit_price = normalize_marketable_limit_price(
                    side=side,
                    limit_price=limit_price,
                    reference_price=ref_price,
                )
                if submitted_limit_price != limit_price:
                    limit_price_was_clamped = True
                    phases["limit_price_safety"] = {
                        "requested_price": limit_price,
                        "reference_price": ref_price,
                        "submitted_price": submitted_limit_price,
                    }
                    limit_price = submitted_limit_price
                limit_client_oid = make_client_order_id(
                    exchange_id=exchange_id,
                    strategy_id=strategy_id,
                    order_id=order_id,
                    phase="lmt",
                )
            adapter = LiveOrderPhaseAdapter(
                client=client,
                exchange_id=exchange_id,
                payload=payload,
                exchange_config=exchange_config,
                order_mode="marketable_limit" if limit_price_was_clamped else order_mode,
                ref_price=ref_price,
                spot_quote_amt=spot_quote_amt,
                spot_market_buy_uses_quote=spot_market_buy_uses_quote,
                before_submit=self._submission_preparer(order_id=order_id, exchange_id=exchange_id, market_type=market_type),
                account_configured=bool(phases.get("account_configuration")),
            )
            intent = OrderIntent(
                symbol=str(symbol),
                side=side,
                quantity=float(remaining or 0.0),
                quote_amount=float(spot_quote_amt or 0.0),
                market_type=market_type,
                price=float(limit_price or 0.0),
                pos_side=pos_side,
                reduce_only=reduce_only,
                client_order_id=market_client_oid,
                fallback_client_order_id=market_client_oid,
                leverage=leverage,
                margin_mode=str(payload.get("margin_mode") or payload.get("td_mode") or "cross"),
                exchange_config=exchange_config,
            )
            if execution_algo == "limit":
                intent = replace(
                    intent,
                    client_order_id=limit_client_oid,
                )
                execution_result = RestingLimitExecutor(adapter).execute(intent)
                limit_order_id = str(execution_result.exchange_order_id or "")
            elif use_limit_first:
                intent = replace(
                    intent,
                    client_order_id=limit_client_oid,
                )
                execution_result = LimitThenMarketExecutor(
                    adapter,
                    max_wait_sec=maker_wait_sec,
                    fallback_to_market=bool(
                        payload.get(
                            "close_fallback_to_market" if reduce_only else "open_fallback_to_market",
                            True,
                        )
                    ),
                ).execute(intent)
            else:
                execution_result = MarketOrderExecutor(adapter).execute(intent)
            phases["executor"] = execution_result.raw
            if not execution_result.success:
                friendly_error = self._friendly_order_error(
                    execution_result.error,
                    client=client,
                    exchange_id=exchange_id, market_type=market_type,
                    symbol=symbol,
                    signal_type=signal_type,
                    amount=amount,
                    price=ref_price,
                    payload=payload,
                )
                if execution_result.status == "unknown":
                    self._mark_submit_unknown(order_id=order_id, error=friendly_error)
                    _notify_live_best_effort(
                        status="sent",
                        error=friendly_error,
                        amount_hint=amount,
                        price_hint=ref_price,
                    )
                    append_strategy_log(
                        strategy_id,
                        "warning",
                        f"Exchange submission outcome unknown; reconciling by client order id ({exchange_id} {symbol} {signal_type})",
                    )
                    return
                self._mark_failed(order_id=order_id, error=friendly_error)
                _console_print(f"[worker] order failed: strategy_id={strategy_id} pending_id={order_id} err={friendly_error}")
                _notify_live_best_effort(status="failed", error=friendly_error, amount_hint=amount, price_hint=ref_price)
                append_strategy_log(strategy_id, "error", f"Exchange order failed ({exchange_id} {symbol} {signal_type}): {friendly_error}")
                return
            apply_execution_result(fills, execution_result)
            if use_limit_first and not (execution_result.raw.get("market_summary") or {}).get("exchange_order_id"):
                limit_order_id = str(execution_result.exchange_order_id or "")
            elif execution_algo != "limit":
                market_order_id = str(execution_result.exchange_order_id or "")

            from app.services.live_trading.close_reconciliation import maybe_reconcile_strategy_market_close
            close_outcome = maybe_reconcile_strategy_market_close(
                enabled=reduce_only and execution_algo != "limit" and not use_limit_first,
                context=locals(),
                client_order_id=lambda attempt: make_client_order_id(exchange_id=exchange_id,
                    strategy_id=strategy_id, order_id=order_id, phase=f"r{attempt}"),
                apply_result=lambda result: apply_execution_result(fills, result), append_log=append_strategy_log)
            if close_outcome:
                close_reconciliation, retry_order_id, retry_client_id = close_outcome
                phases["close_reconciliation"] = close_reconciliation.metadata()
                market_order_id, market_client_oid = retry_order_id or market_order_id, retry_client_id or market_client_oid
        except LiveTradingError as e:
            logger.warning(f"live executor failed: pending_id={order_id}, strategy_id={strategy_id}, cfg={safe_cfg}, err={e}")
            friendly_error = self._friendly_order_error(
                e,
                client=client,
                exchange_id=exchange_id, market_type=market_type,
                symbol=symbol,
                signal_type=signal_type,
                amount=amount,
                price=ref_price,
                payload=payload,
            )
            if self._is_ambiguous_submit_error(e):
                self._mark_submit_unknown(order_id=order_id, error=friendly_error)
                append_strategy_log(
                    strategy_id,
                    "warning",
                    f"Exchange submission outcome unknown; reconciling by client order id ({exchange_id} {symbol} {signal_type})",
                )
                return
            self._mark_failed(order_id=order_id, error=friendly_error)
            _console_print(f"[worker] order failed: strategy_id={strategy_id} pending_id={order_id} err={friendly_error}")
            _notify_live_best_effort(status="failed", error=friendly_error, amount_hint=amount, price_hint=ref_price)
            append_strategy_log(strategy_id, "error", f"Exchange order failed ({exchange_id} {symbol} {signal_type}): {friendly_error}")
            return
        except Exception as e:
            logger.warning(f"live executor unexpected error: pending_id={order_id}, strategy_id={strategy_id}, cfg={safe_cfg}, err={e}")
            self._mark_failed(order_id=order_id, error=str(e))
            _console_print(f"[worker] order unexpected error: strategy_id={strategy_id} pending_id={order_id} err={e}")
            _notify_live_best_effort(status="failed", error=str(e), amount_hint=amount, price_hint=ref_price)
            append_strategy_log(strategy_id, "error", f"Unexpected order error ({exchange_id} {symbol} {signal_type}): {e}")
            if is_fatal_exchange_error(str(e)):
                auto_stop_live_strategy(
                    int(strategy_id),
                    str(e),
                    source="pending_order_contract",
                )
            return

        # Build final result (best-effort); live path never fabricates fill qty from request amount.
        filled_final = float(fills.total_base or 0.0)
        avg_final = float(fills.avg_price() or 0.0)

        ex_oid_for_recovery = str(market_order_id or limit_order_id or "")
        coid_for_recovery = str(
            market_client_oid if market_order_id else (limit_client_oid if limit_order_id else "")
        )
        if filled_final <= 0 and ex_oid_for_recovery:
            from app.services.live_trading.fill_recovery import try_recover_zero_fill

            rec_filled, rec_avg, rec_src = try_recover_zero_fill(
                client,
                symbol=str(symbol),
                market_type=str(market_type or "swap"),
                exchange_config=exchange_config if isinstance(exchange_config, dict) else {},
                exchange_order_id=ex_oid_for_recovery,
                client_order_id=coid_for_recovery,
                requested_qty=float(amount or 0.0),
                signal_type=str(signal_type or ""),
                pos_side=str(pos_side or ""),
                pre_position_qty=float(pre_position_qty or 0.0),
                ref_price=float(ref_price or 0.0),
            )
            if rec_filled > 0:
                filled_final = rec_filled
                avg_final = rec_avg
                phases["fill_recovery"] = {
                    "source": rec_src,
                    "filled": rec_filled,
                    "avg_price": avg_final,
                    "exchange_order_id": ex_oid_for_recovery,
                }
                append_strategy_log(
                    strategy_id,
                    "info",
                    f"Fill recovered ({rec_src}): {signal_type} {symbol} qty={rec_filled:.6f} @ ~{avg_final:.4f}",
                )

        if filled_final > 0 and avg_final > 0:
            try:
                native_protection = self._attach_native_protection(
                    client=client,
                    payload=payload,
                    symbol=str(symbol),
                    signal_type=str(signal_type),
                    quantity=filled_final,
                    entry_price=avg_final,
                    exchange_config=exchange_config,
                    market_type=str(market_type),
                    client_order_id=self._protection_client_order_id(order_id, filled_final),
                )
                if native_protection:
                    self._register_native_protection_bindings(
                        order_id=order_id,
                        responses=native_protection,
                        exchange_id=str(exchange_config.get("exchange_id") or ""),
                        market_type=str(market_type),
                    )
                    phases["native_protection"] = native_protection
                    append_strategy_log(
                        strategy_id,
                        "info",
                        f"Native protection attached: {symbol} orders={len(native_protection)}",
                    )
            except Exception as e:
                phases["native_protection_error"] = str(e)
                logger.error(
                    "Native protection failed pending_id=%s strategy_id=%s symbol=%s: %s",
                    order_id,
                    strategy_id,
                    symbol,
                    e,
                )
                append_strategy_log(
                    strategy_id,
                    "error",
                    f"Native protection placement failed; runtime protection remains active: {symbol}: {e}",
                )

        res = type("Tmp", (), {"exchange_id": str(exchange_config.get("exchange_id") or ""), "exchange_order_id": str(market_order_id or limit_order_id), "raw": phases, "filled": filled_final, "avg_price": avg_final})()

        executed_at = int(time.time())
        filled = filled_final
        avg_price = avg_final
        post_query: Dict[str, Any] = {**phases, "fee_breakdown": dict(fills.fees_by_ccy)}

        # Persist queue result first (idempotency / observability).
        try:
            final_filled = is_final_reconciled_fill(
                amount, filled, avg_price, execution_result.status, phases,
            )
            self._mark_sent(
                order_id=order_id,
                note="live_order_sent",
                exchange_id=res.exchange_id,
                exchange_order_id=res.exchange_order_id,
                exchange_response_json=json.dumps({"phases": (post_query or {})}, ensure_ascii=False),
                filled=filled,
                avg_price=avg_price,
                executed_at=executed_at if filled > 0 else None,
                final_filled=final_filled,
                client_order_id=coid_for_recovery,
            )
            _console_print(f"[worker] order sent: strategy_id={strategy_id} pending_id={order_id} exchange={res.exchange_id} order_id={res.exchange_order_id} filled={filled} avg={avg_price}")
        except Exception as e:
            logger.warning(f"mark_sent failed: pending_id={order_id}, err={e}")

        # Record trade + update local position snapshot (best-effort).
        try:
            if filled > 0 and avg_price > 0:
                from app.services.live_trading.fee_quote import fee_to_quote

                commission_quote = 0.0
                commission_quote_known = True
                for fee_currency, fee_amount in fills.fees_by_ccy.items():
                    converted = fee_to_quote(
                        client,
                        symbol=str(symbol),
                        fee=float(fee_amount or 0.0),
                        fee_ccy="" if fee_currency == "UNKNOWN" else fee_currency,
                        fill_price=float(avg_price),
                    )
                    if converted is None:
                        commission_quote_known = False
                        break
                    commission_quote += converted
                if not commission_quote_known:
                    commission_quote = None
                logger.info(
                    f"live record begin: pending_id={order_id} strategy_id={strategy_id} symbol={symbol} "
                    f"signal={signal_type} filled={filled} avg_price={avg_price} fee={fills.total_fee} fee_ccy={fills.fee_ccy}"
                )
                _close_reason = trade_close_reason_from_payload(payload, str(signal_type))
                profit, matched_entry = persist_strategy_fill(
                        strategy_id=int(strategy_id),
                        symbol=str(symbol),
                        signal_type=str(signal_type),
                        cumulative_filled=float(filled), filled=float(filled), position_filled=proportional_spot_position_fill_quantity(str(market_type or "swap"), str(symbol), str(signal_type), float(filled), float(filled), dict(fills.fees_by_ccy)),
                        avg_price=float(avg_price),
                        exchange_config=exchange_config,
                        market_type=str(market_type or "swap"),
                        order_id=int(order_id),
                        fill_source="worker",
                        cumulative_fees=dict(fills.fees_by_ccy), commission=float(fills.total_fee or 0.0),
                        commission_ccy=str(fills.fee_ccy or "").strip().upper(),
                        commission_quote=commission_quote,
                        close_reason=_close_reason,
                        strategy_run_id=int(payload.get("strategy_run_id") or order_row.get("strategy_run_id") or 0),
                        order_intent_id=int(payload.get("order_intent_id") or order_row.get("order_intent_id") or 0),
                        exchange_id=str(res.exchange_id or ""),
                        exchange_order_id=str(res.exchange_order_id or ""),
                        fee_status=str(fills.fee_status or "pending"),
                        fee_source=(
                            "rest"
                            if str(fills.fee_status or "pending") in {"actual", "actual_zero"}
                            else ""
                        ),
                        raw_fill=post_query or {},
                    )
                logger.info(f"live record done: pending_id={order_id} strategy_id={strategy_id} symbol={symbol} signal={signal_type}")
                _profit_str = f", profit={profit:.4f}" if profit is not None else ""
                _fee_str = f", fee={fills.total_fee:.6f} {fills.fee_ccy}" if fills.total_fee > 0 else ""
                _reason_parts = []
                _reason = str(payload.get("reason") or "").strip()
                if _reason:
                    _reason_parts.append(f"reason={_reason}")
                for _key, _label in (
                    ("stop_loss_price", "sl"),
                    ("take_profit_price", "tp"),
                    ("trailing_stop_price", "trail"),
                ):
                    try:
                        _v = float(payload.get(_key) or 0.0)
                    except Exception:
                        _v = 0.0
                    if _v > 0:
                        _reason_parts.append(f"{_label}={_v:.6f}")
                _reason_str = f", {', '.join(_reason_parts)}" if _reason_parts else ""
                append_strategy_log(
                    strategy_id, "trade",
                    f"Trade executed: {signal_type} {symbol} filled={filled:.6f} @ {avg_price:.6f}{_fee_str}{_profit_str}{_reason_str} (exchange={res.exchange_id})",
                )
        except Exception as e:
            logger.warning(f"record_trade/update_position failed: pending_id={order_id}, err={e}")

        # Notify live results (best-effort; does not affect execution).
        _notify_live_best_effort(
            status="sent",
            exchange_id=res.exchange_id,
            exchange_order_id=res.exchange_order_id,
            price_hint=avg_price if avg_price > 0 else ref_price,
            amount_hint=filled if filled > 0 else amount,
        )

    def _execute_ibkr_order(
        self,
        *,
        order_id: int,
        order_row: Dict[str, Any],
        payload: Dict[str, Any],
        client,  # IBKRClient instance
        strategy_id: int,
        exchange_config: Dict[str, Any],
        client_order_id: str = "",
        prepare_submission=None,
        market_category: str = "USStock",
        _notify_live_best_effort,
        _console_print,
    ) -> None:
        """
        Execute order via Interactive Brokers for US stocks.

        Supports market/limit entries and native attached protection orders.
        """
        signal_type = payload.get("signal_type") or order_row.get("signal_type")
        symbol = payload.get("symbol") or order_row.get("symbol")
        amount = float(payload.get("amount") or order_row.get("amount") or 0.0)
        ref_price = float(payload.get("ref_price") or payload.get("price") or order_row.get("price") or 0.0)

        sig = str(signal_type or "").strip().lower()

        if sig in ("open_long", "add_long", "close_short", "reduce_short", "close_short_stop", "close_short_profit", "close_short_trailing"):
            action = "buy"
        elif sig in ("close_long", "reduce_long", "close_long_stop", "close_long_profit", "close_long_trailing", "open_short", "add_short"):
            action = "sell"
        else:
            self._mark_failed(order_id=order_id, error=f"ibkr_unsupported_signal:{signal_type}")
            _console_print(f"[worker] IBKR order rejected: strategy_id={strategy_id} pending_id={order_id} unsupported signal {signal_type}")
            _notify_live_best_effort(status="failed", error=f"ibkr_unsupported_signal:{signal_type}")
            return

        # Get market type (USStock)
        market_type = str(
            payload.get("market_type") or
            payload.get("market_category") or
            exchange_config.get("market_type") or
            exchange_config.get("market_category") or
            "USStock"
        ).strip()

        submission_accepted = False
        try:
            order_type, limit_price = _broker_order_type(payload, ref_price)
            protection_ref = limit_price if order_type == "limit" else ref_price
            stop_price, take_price = _broker_protection_prices(
                payload,
                signal_type=str(signal_type or ""),
                entry_price=protection_ref,
            )
            if callable(prepare_submission):
                prepare_submission()

            bracket = _stock_protection(payload, exchange_config, amount, stop_price, take_price)
            result = submit_broker_order(
                client, symbol=symbol, side=action, quantity=amount,
                market_type=market_type, client_order_id=client_order_id,
                order_type=order_type, limit_price=limit_price, bracket=bracket,
                session_market=market_category, queued_at=order_row.get("created_at"),
                protection={"take_profit_price": take_price, "stop_loss_price": stop_price} if bracket else None,
                on_retry=lambda attempt, delay, category: append_strategy_log(
                    strategy_id,
                    "warning",
                    f"IBKR order retry {attempt}: {category}; waiting {delay:.2f}s",
                ),
            )

            if not result.success:
                if self._is_ambiguous_submit_error(result.message):
                    self._mark_submit_unknown(
                        order_id=order_id,
                        error=f"ibkr_submit_unknown:{result.message}",
                    )
                    append_strategy_log(
                        strategy_id,
                        "warning",
                        f"IBKR submission outcome unknown; reconciling by orderRef ({symbol} {signal_type})",
                    )
                    return
                self._mark_failed(order_id=order_id, error=f"ibkr_order_failed:{result.message}")
                _console_print(f"[worker] IBKR order failed: strategy_id={strategy_id} pending_id={order_id} err={result.message}")
                _notify_live_best_effort(status="failed", error=f"ibkr_order_failed:{result.message}")
                append_strategy_log(strategy_id, "error", f"IBKR order failed ({symbol} {signal_type}): {result.message}")
                return
            submission_accepted = True

            filled = float(result.filled or 0.0)
            avg_price = float(result.avg_price or 0.0)
            exchange_order_id = str(result.order_id or "")
            commission, commission_ccy = _commission_snapshot(result.raw)
            from app.services.live_trading.fee_quote import fee_to_quote
            commission_quote = fee_to_quote(
                client,
                symbol=str(symbol),
                fee=commission,
                fee_ccy=commission_ccy,
                fill_price=avg_price,
            )

            executed_at = int(time.time())

            # Mark order as sent
            self._mark_sent(
                order_id=order_id,
                note="ibkr_order_sent",
                exchange_id="ibkr",
                exchange_order_id=exchange_order_id,
                exchange_response_json=json.dumps(result.raw or {}, ensure_ascii=False),
                filled=filled,
                avg_price=avg_price,
                executed_at=executed_at if filled > 0 else None,
                final_filled=is_final_fill(amount, filled, avg_price, result.status),
                client_order_id=client_order_id,
            )
            _console_print(f"[worker] IBKR order sent: strategy_id={strategy_id} pending_id={order_id} order_id={exchange_order_id} filled={filled} avg={avg_price}")

            # Record trade and update position
            try:
                if filled > 0 and avg_price > 0:
                    logger.info(
                        f"IBKR record begin: pending_id={order_id} strategy_id={strategy_id} symbol={symbol} "
                        f"signal={signal_type} filled={filled} avg_price={avg_price}"
                    )
                    profit, matched_entry = persist_strategy_fill(
                        strategy_id=int(strategy_id),
                        symbol=str(symbol),
                        signal_type=str(signal_type),
                        cumulative_filled=float(filled), filled=float(filled),
                        avg_price=float(avg_price),
                        exchange_config=exchange_config,
                        market_type=str(market_type or "USStock"),
                        order_id=int(order_id),
                        fill_source="worker_ibkr",
                        commission=commission,
                        commission_ccy=commission_ccy,
                        commission_quote=commission_quote,
                        close_reason=trade_close_reason_from_payload(payload, str(signal_type)),
                        strategy_run_id=int(payload.get("strategy_run_id") or order_row.get("strategy_run_id") or 0),
                        order_intent_id=int(payload.get("order_intent_id") or order_row.get("order_intent_id") or 0),
                        exchange_id="ibkr",
                        exchange_order_id=str(exchange_order_id or ""),
                        fee_status="actual" if abs(float(commission or 0.0)) > 1e-18 else "pending",
                        fee_source="rest" if abs(float(commission or 0.0)) > 1e-18 else "",
                        raw_fill=result.raw or {},
                    )
                    logger.info(f"IBKR record done: pending_id={order_id} strategy_id={strategy_id} symbol={symbol}")
                    _pstr = f", profit={profit:.4f}" if profit is not None else ""
                    append_strategy_log(
                        strategy_id, "trade",
                        f"Trade executed: {signal_type} {symbol} filled={filled:.6f} @ {avg_price:.6f}{_pstr} (exchange=ibkr)",
                    )
            except Exception as e:
                logger.warning(f"IBKR record_trade/update_position failed: pending_id={order_id}, err={e}")

            # Notify success
            _notify_live_best_effort(
                status="sent",
                exchange_id="ibkr",
                exchange_order_id=exchange_order_id,
                price_hint=avg_price,
                amount_hint=filled,
            )

        except EquityOrderSessionError as e:
            self._reject_equity_session_order(order_id, strategy_id, str(e))
        except Exception as e:
            logger.error(f"IBKR order execution failed: pending_id={order_id}, strategy_id={strategy_id}, err={e}")
            if submission_accepted or self._is_ambiguous_submit_error(e):
                self._mark_submit_unknown(order_id=order_id, error=f"ibkr_submit_unknown:{e}")
            else:
                self._mark_failed(order_id=order_id, error=f"ibkr_exception:{e}")
            _console_print(f"[worker] IBKR order exception: strategy_id={strategy_id} pending_id={order_id} err={e}")
            _notify_live_best_effort(status="failed", error=str(e))
            append_strategy_log(strategy_id, "error", f"IBKR order exception ({symbol} {signal_type}): {e}")
            if is_fatal_exchange_error(str(e)):
                auto_stop_live_strategy(int(strategy_id), str(e), source="ibkr_order")

    def _execute_alpaca_order(self, **kwargs) -> None:
        from app.services.live_trading.alpaca_ownership import execute_guarded_alpaca_order

        row = kwargs.get("order_row") or {}
        if (kwargs.get("exchange_id") == "forthright" and (row.get("priority") or 0) >= 35
                and str(row.get("signal_type") or "").startswith(("close_", "reduce_"))):
            from app.services.openapi_brokers.forthright import protective_dispatch

            with protective_dispatch():
                return execute_guarded_alpaca_order(self, **kwargs)
        execute_guarded_alpaca_order(self, **kwargs)

    def _execute_alpaca_order_locked(
        self,
        *,
        order_id: int,
        order_row: Dict[str, Any],
        payload: Dict[str, Any],
        client,
        strategy_id: int,
        exchange_config: Dict[str, Any],
        market_category: str,
        exchange_id: str = "alpaca",
        client_order_id: str = "",
        _notify_live_best_effort,
        _console_print,
    ) -> None:
        """
        Execute orders through the supplied stock broker client.

        Supports market/limit orders and Alpaca equity bracket protection.
        """
        signal_type = payload.get("signal_type") or order_row.get("signal_type")
        symbol = payload.get("symbol") or order_row.get("symbol")
        amount = float(payload.get("amount") or order_row.get("amount") or 0.0)
        ref_price = float(payload.get("ref_price") or payload.get("price") or order_row.get("price") or 0.0)

        broker_name = str(exchange_id or "alpaca").strip().lower()
        sig = str(signal_type or "").strip().lower()

        if sig in ("open_long", "add_long", "close_short", "reduce_short", "close_short_stop", "close_short_profit", "close_short_trailing"):
            action = "buy"
        elif sig in ("close_long", "reduce_long", "close_long_stop", "close_long_profit", "close_long_trailing", "open_short", "add_short"):
            action = "sell"
        else:
            self._mark_failed(order_id=order_id, error=f"{broker_name}_unsupported_signal:{signal_type}")
            _console_print(f"[worker] {broker_name} order rejected: strategy_id={strategy_id} pending_id={order_id} unsupported signal {signal_type}")
            _notify_live_best_effort(status="failed", error=f"{broker_name}_unsupported_signal:{signal_type}")
            return

        # Preserve the strategy market when calling the broker adapter.
        mc = (market_category or "USStock").strip()
        market_type_for_client = "crypto" if mc.lower() in ("crypto", "cryptocurrency") else mc
        if market_type_for_client == "crypto" and "short" in sig:
            self._mark_failed(order_id=order_id, error="alpaca_crypto_short_not_supported")
            _notify_live_best_effort(status="failed", error="alpaca_crypto_short_not_supported")
            return

        submission_accepted = False
        try:
            order_type, limit_price = _broker_order_type(payload, ref_price)
            protection_ref = limit_price if order_type == "limit" else ref_price
            stop_price, take_price = _broker_protection_prices(
                payload,
                signal_type=str(signal_type or ""),
                entry_price=protection_ref,
            )
            protection_kwargs = {"reference_price": ref_price} if broker_name == "forthright" else {}
            if broker_name == "alpaca" and market_type_for_client == "USStock" and _stock_protection(payload, exchange_config, amount, stop_price, take_price):
                protection_kwargs = {
                    "stop_loss_price": stop_price,
                    "take_profit_price": take_price,
                }
            submit_started = time.monotonic()
            result = submit_broker_order(
                client, symbol=symbol, side=action, quantity=amount,
                market_type=market_type_for_client, client_order_id=client_order_id,
                order_type=order_type, limit_price=limit_price, protection=protection_kwargs,
                session_market=mc, queued_at=order_row.get("created_at"),
                on_retry=lambda attempt, delay, category: append_strategy_log(
                    strategy_id,
                    "warning",
                    f"{broker_name} order retry {attempt}: {category}; waiting {delay:.2f}s",
                ),
            )
            submit_finished = time.monotonic()

            if not result.success:
                if self._is_ambiguous_submit_error(result.message):
                    self._mark_submit_unknown(
                        order_id=order_id,
                        error=f"{broker_name}_submit_unknown:{result.message}",
                    )
                    append_strategy_log(
                        strategy_id,
                        "warning",
                        f"{broker_name} submission outcome unknown; reconciling by client order id ({symbol} {signal_type})",
                    )
                    return
                self._mark_failed(order_id=order_id, error=f"{broker_name}_order_failed:{result.message}")
                _console_print(f"[worker] {broker_name} order failed: strategy_id={strategy_id} pending_id={order_id} err={result.message}")
                _notify_live_best_effort(status="failed", error=f"{broker_name}_order_failed:{result.message}")
                append_strategy_log(strategy_id, "error", f"{broker_name} order failed ({symbol} {signal_type}): {result.message}")
                return
            submission_accepted = True

            filled = float(result.filled or 0.0)
            avg_price = float(result.avg_price or 0.0)
            exchange_order_id = str(result.order_id or "")
            commission, commission_ccy = _commission_snapshot(result.raw)
            from app.services.live_trading.fee_quote import fee_to_quote
            commission_quote = fee_to_quote(
                client,
                symbol=str(symbol),
                fee=commission,
                fee_ccy=commission_ccy,
                fill_price=avg_price,
            )

            executed_at = int(time.time())

            self._mark_sent(
                order_id=order_id,
                note=f"{broker_name}_order_sent",
                exchange_id=broker_name,
                exchange_order_id=exchange_order_id,
                exchange_response_json=json.dumps(result.raw or {}, ensure_ascii=False),
                filled=filled,
                avg_price=avg_price,
                executed_at=executed_at if filled > 0 else None,
                final_filled=is_final_fill(amount, filled, avg_price, result.status),
                client_order_id=str((result.raw or {}).get("client_order_id") or client_order_id),
            )
            if not filled and hasattr(self, "_broker_sync_wake"):
                self._broker_sync_wake.set()
            if broker_name == "forthright":
                logger.info(
                    "Forthright dispatch timing pending_id=%s submit_ms=%.1f post_submit_ms=%.1f",
                    order_id,
                    (submit_finished - submit_started) * 1000,
                    (time.monotonic() - submit_finished) * 1000,
                )
            _console_print(
                f"[worker] {broker_name} order sent: strategy_id={strategy_id} pending_id={order_id} "
                f"order_id={exchange_order_id} filled={filled} avg={avg_price}"
            )

            try:
                if filled > 0 and avg_price > 0:
                    profit, matched_entry = persist_strategy_fill(
                        strategy_id=int(strategy_id),
                        symbol=str(symbol),
                        signal_type=str(signal_type),
                        cumulative_filled=float(filled), filled=float(filled),
                        avg_price=float(avg_price),
                        exchange_config=exchange_config,
                        market_type=str(market_type_for_client or "USStock"),
                        order_id=int(order_id),
                        fill_source=f"worker_{broker_name}",
                        commission=commission,
                        commission_ccy=commission_ccy,
                        commission_quote=commission_quote,
                        close_reason=trade_close_reason_from_payload(payload, str(signal_type)),
                        strategy_run_id=int(payload.get("strategy_run_id") or order_row.get("strategy_run_id") or 0),
                        order_intent_id=int(payload.get("order_intent_id") or order_row.get("order_intent_id") or 0),
                        exchange_id=broker_name,
                        exchange_order_id=str(exchange_order_id or ""),
                        fee_status="actual" if abs(float(commission or 0.0)) > 1e-18 else "pending",
                        fee_source="rest" if abs(float(commission or 0.0)) > 1e-18 else "",
                        raw_fill=result.raw or {},
                    )
                    logger.info(f"{broker_name} record done: pending_id={order_id} strategy_id={strategy_id} symbol={symbol}")
                    _pstr = f", profit={profit:.4f}" if profit is not None else ""
                    append_strategy_log(
                        strategy_id, "trade",
                        f"Trade executed: {signal_type} {symbol} filled={filled:.6f} @ {avg_price:.6f}{_pstr} (exchange={broker_name})",
                    )
                else:
                    append_strategy_log(
                        strategy_id, "info",
                        f"{broker_name} order submitted: {signal_type} {symbol} status={result.status or 'submitted'}, awaiting fill",
                    )
            except Exception as e:
                logger.warning(f"{broker_name} record_trade/update_position failed: pending_id={order_id}, err={e}")

            _notify_live_best_effort(
                status="sent",
                exchange_id=broker_name,
                exchange_order_id=exchange_order_id,
                price_hint=avg_price,
                amount_hint=filled,
            )

        except EquityOrderSessionError as e:
            self._reject_equity_session_order(order_id, strategy_id, str(e))
        except Exception as e:
            logger.error(f"{broker_name} order execution failed: pending_id={order_id}, strategy_id={strategy_id}, err={e}")
            if submission_accepted or self._is_ambiguous_submit_error(e):
                self._mark_submit_unknown(order_id=order_id, error=f"{broker_name}_submit_unknown:{e}")
            else:
                self._mark_failed(order_id=order_id, error=f"{broker_name}_exception:{e}")
            _console_print(f"[worker] {broker_name} order exception: strategy_id={strategy_id} pending_id={order_id} err={e}")
            _notify_live_best_effort(status="failed", error=str(e))
            append_strategy_log(strategy_id, "error", f"{broker_name} order exception ({symbol} {signal_type}): {e}")

    def _mark_sent(
        self,
        order_id: int,
        note: str = "",
        exchange_id: str = "",
        exchange_order_id: str = "",
        exchange_response_json: str = "",
        filled: float = 0.0,
        avg_price: float = 0.0,
        executed_at: Optional[int] = None,
        final_filled: bool = False,
        client_order_id: str = "",
        preserve_intent_terminal: bool = False,
    ) -> None:
        exchange_response_json = _redact_exchange_json(exchange_response_json)
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT * FROM pending_orders WHERE id = %s FOR UPDATE", (int(order_id),))
            previous = cur.fetchone() or {}
            # A stop can cancel a resting signal while its notification is in flight.
            if previous.get("execution_mode") == "signal" and previous.get("status") == "cancelled":
                cur.close()
                return
            cur.execute(
                """
                UPDATE pending_orders
                SET status = CASE WHEN status = 'filled' OR %s THEN 'filled' ELSE 'sent' END,
                    last_error = %s,
                    dispatch_note = %s,
                    sent_at = NOW(),
                    executed_at = CASE WHEN %s THEN COALESCE(executed_at, NOW()) ELSE executed_at END,
                    exchange_id = %s,
                    client_order_id = COALESCE(NULLIF(%s, ''), client_order_id),
                    exchange_order_id = %s,
                    exchange_response_json = %s,
                    filled = GREATEST(COALESCE(filled, 0), %s),
                    avg_price = CASE
                        WHEN COALESCE(filled, 0) > %s AND COALESCE(avg_price, 0) > 0 THEN avg_price
                        ELSE %s
                    END,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    bool(final_filled),
                    "",
                    str(note or ""),
                    executed_at is not None,  # Boolean flag for CASE WHEN
                    str(exchange_id or ""),
                    str(client_order_id or ""),
                    str(exchange_order_id or ""),
                    str(exchange_response_json or ""),
                    float(filled or 0.0),
                    float(filled or 0.0),
                    float(avg_price or 0.0),
                    int(order_id),
                ),
            )
            cur.execute(
                """
                UPDATE strategy_order_intents soi
                SET status = CASE
                        WHEN %s AND soi.status IN ('filled', 'cancelled', 'rejected', 'failed', 'expired') THEN soi.status
                        WHEN %s THEN 'filled'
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
                    bool(preserve_intent_terminal),
                    bool(final_filled),
                    float(filled or 0.0),
                    int(order_id),
                ),
            )
            if (exchange_order_id or filled > 0) and previous.get("status") != "failed":
                record_pending_order_outcome(cur, {**previous, "filled": filled}, accepted=True)
            db.commit()
            cur.close()
        self._register_pending_order_binding(
            order_id=order_id,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            exchange_id=exchange_id,
            observed_filled=filled,
        )

    def _execute_futu_order(
        self,
        *,
        order_id: int,
        order_row: Dict[str, Any],
        payload: Dict[str, Any],
        client,  # FutuClient instance
        strategy_id: int,
        exchange_config: Dict[str, Any],
        market_category: str,
        _notify_live_best_effort,
        _console_print,
    ) -> None:
        """Execute order via FutuOpenD for HKStock / USStock (long-only)."""
        signal_type = payload.get("signal_type") or order_row.get("signal_type")
        symbol = payload.get("symbol") or order_row.get("symbol")
        amount = float(payload.get("amount") or order_row.get("amount") or 0.0)
        ref_price = float(payload.get("ref_price") or payload.get("price") or order_row.get("price") or 0.0)

        sig = str(signal_type or "").strip().lower()
        if "short" in sig:
            self._mark_failed(order_id=order_id, error="futu_short_not_supported")
            _console_print(
                f"[worker] Futu order rejected: strategy_id={strategy_id} pending_id={order_id} short not supported"
            )
            _notify_live_best_effort(status="failed", error="futu_short_not_supported")
            return

        if sig in ("open_long", "add_long"):
            action = "buy"
        elif sig in ("close_long", "reduce_long", "close_long_stop", "close_long_profit", "close_long_trailing"):
            action = "sell"
        else:
            self._mark_failed(order_id=order_id, error=f"futu_unsupported_signal:{signal_type}")
            _console_print(
                f"[worker] Futu order rejected: strategy_id={strategy_id} pending_id={order_id} unsupported signal {signal_type}"
            )
            _notify_live_best_effort(status="failed", error=f"futu_unsupported_signal:{signal_type}")
            return

        mc = (market_category or "").strip()
        if not mc:
            mc = str(
                payload.get("market_category")
                or exchange_config.get("market_category")
                or "HKStock"
            ).strip()
        market_type_for_client = "HKStock" if mc == "HKStock" else "USStock"
        client_remark = make_client_order_id(exchange_id="futu", strategy_id=strategy_id, order_id=order_id)

        try:
            order_type, limit_price = _broker_order_type(payload, ref_price)
            # Idempotency: if a prior attempt already placed this remark, reuse it.
            existing = None
            find_fn = getattr(client, "find_order_by_remark", None)
            if callable(find_fn):
                existing = find_fn(client_remark)
            if existing and existing.success and existing.order_id:
                result = existing
            elif order_type == "limit":
                result = client.place_limit_order(
                    symbol=symbol,
                    side=action,
                    quantity=amount,
                    price=limit_price,
                    market_type=market_type_for_client,
                    remark=client_remark,
                )
            else:
                result = client.place_market_order(
                    symbol=symbol,
                    side=action,
                    quantity=amount,
                    market_type=market_type_for_client,
                    remark=client_remark,
                )

            if not result.success:
                # Timeout / ambiguous failure: query by remark before failing hard.
                if callable(find_fn) and ("timeout" in str(result.message or "").lower() or "connect" in str(result.message or "").lower()):
                    recovered = find_fn(client_remark)
                    if recovered and recovered.success and recovered.order_id:
                        result = recovered
                    else:
                        self._mark_failed(order_id=order_id, error=f"futu_order_failed:{result.message}")
                        _console_print(
                            f"[worker] Futu order failed: strategy_id={strategy_id} pending_id={order_id} err={result.message}"
                        )
                        _notify_live_best_effort(status="failed", error=f"futu_order_failed:{result.message}")
                        append_strategy_log(
                            strategy_id, "error",
                            f"Futu order failed ({symbol} {signal_type}): {result.message}",
                        )
                        return
                else:
                    self._mark_failed(order_id=order_id, error=f"futu_order_failed:{result.message}")
                    _console_print(
                        f"[worker] Futu order failed: strategy_id={strategy_id} pending_id={order_id} err={result.message}"
                    )
                    _notify_live_best_effort(status="failed", error=f"futu_order_failed:{result.message}")
                    append_strategy_log(
                        strategy_id, "error",
                        f"Futu order failed ({symbol} {signal_type}): {result.message}",
                    )
                    return

            filled = float(result.filled or 0.0)
            avg_price = float(result.avg_price or 0.0)
            exchange_order_id = str(result.order_id or "")
            commission, commission_ccy = _commission_snapshot(result.raw)
            from app.services.live_trading.fee_quote import fee_to_quote
            commission_quote = fee_to_quote(
                client,
                symbol=str(symbol),
                fee=commission,
                fee_ccy=commission_ccy,
                fill_price=avg_price,
            )

            if avg_price <= 0 and ref_price > 0 and filled > 0:
                avg_price = ref_price

            executed_at = int(time.time())
            self._mark_sent(
                order_id=order_id,
                note="futu_order_sent",
                exchange_id="futu",
                exchange_order_id=exchange_order_id,
                exchange_response_json=json.dumps(result.raw or {}, ensure_ascii=False),
                filled=filled,
                avg_price=avg_price,
                executed_at=executed_at if filled > 0 else None,
                final_filled=is_final_fill(amount, filled, avg_price, result.status),
                client_order_id=client_remark,
            )
            _console_print(
                f"[worker] Futu order sent: strategy_id={strategy_id} pending_id={order_id} "
                f"order_id={exchange_order_id} filled={filled} avg={avg_price}"
            )

            try:
                recordable_filled = self._unrecorded_pending_fill(
                    order_id,
                    filled,
                    include_stream_events=True,
                )
                if recordable_filled > 0 and avg_price > 0:
                    profit, matched_entry = persist_strategy_fill(
                        strategy_id=int(strategy_id),
                        symbol=str(symbol),
                        signal_type=str(signal_type),
                        filled=float(recordable_filled),
                        avg_price=float(avg_price),
                        exchange_config=exchange_config,
                        market_type=str(market_type_for_client or "HKStock"),
                        order_id=int(order_id),
                        fill_source="worker_futu",
                        commission=commission,
                        commission_ccy=commission_ccy,
                        commission_quote=commission_quote,
                        close_reason=trade_close_reason_from_payload(payload, str(signal_type)),
                        strategy_run_id=int(payload.get("strategy_run_id") or order_row.get("strategy_run_id") or 0),
                        order_intent_id=int(payload.get("order_intent_id") or order_row.get("order_intent_id") or 0),
                        exchange_id="futu",
                        exchange_order_id=str(exchange_order_id or ""),
                        fee_status="actual" if abs(float(commission or 0.0)) > 1e-18 else "pending",
                        fee_source="rest" if abs(float(commission or 0.0)) > 1e-18 else "",
                        raw_fill=result.raw or {},
                    )
                    _pstr = f", profit={profit:.4f}" if profit is not None else ""
                    append_strategy_log(
                        strategy_id, "trade",
                        f"Trade executed: {signal_type} {symbol} filled={filled:.6f} @ {avg_price:.6f}{_pstr} (exchange=futu)",
                    )
                else:
                    append_strategy_log(
                        strategy_id, "info",
                        f"Futu order submitted: {signal_type} {symbol} status={result.status or 'submitted'}, awaiting fill",
                    )
            except Exception as e:
                logger.warning(f"Futu record_trade/update_position failed: pending_id={order_id}, err={e}")

            _notify_live_best_effort(
                status="sent",
                exchange_id="futu",
                exchange_order_id=exchange_order_id,
                price_hint=avg_price,
                amount_hint=filled,
            )

        except Exception as e:
            logger.error(f"Futu order execution failed: pending_id={order_id}, strategy_id={strategy_id}, err={e}")
            self._mark_failed(order_id=order_id, error=f"futu_exception:{e}")
            _console_print(f"[worker] Futu order exception: strategy_id={strategy_id} pending_id={order_id} err={e}")
            _notify_live_best_effort(status="failed", error=str(e))
            append_strategy_log(strategy_id, "error", f"Futu order exception ({symbol} {signal_type}): {e}")
            if is_fatal_exchange_error(str(e)):
                auto_stop_live_strategy(int(strategy_id), str(e), source="futu_order")

    def _mark_sent(
        self,
        order_id: int,
        note: str = "",
        exchange_id: str = "",
        exchange_order_id: str = "",
        exchange_response_json: str = "",
        filled: float = 0.0,
        avg_price: float = 0.0,
        executed_at: Optional[int] = None,
        final_filled: bool = False,
        client_order_id: str = "",
    ) -> None:
        exchange_response_json = _redact_exchange_json(exchange_response_json)
        with get_db_connection() as db:
            cur = db.cursor()
            # Use NOW() for timestamp fields; executed_at is set to NOW() if provided, else NULL
            cur.execute(
                """
                UPDATE pending_orders
                SET status = CASE WHEN status = 'filled' OR %s THEN 'filled' ELSE 'sent' END,
                    last_error = %s,
                    dispatch_note = %s,
                    sent_at = NOW(),
                    executed_at = CASE WHEN %s THEN COALESCE(executed_at, NOW()) ELSE executed_at END,
                    exchange_id = %s,
                    client_order_id = COALESCE(NULLIF(%s, ''), client_order_id),
                    exchange_order_id = %s,
                    exchange_response_json = %s,
                    filled = GREATEST(COALESCE(filled, 0), %s),
                    avg_price = CASE
                        WHEN COALESCE(filled, 0) > %s AND COALESCE(avg_price, 0) > 0 THEN avg_price
                        ELSE %s
                    END,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (
                    bool(final_filled),
                    "",
                    str(note or ""),
                    executed_at is not None,  # Boolean flag for CASE WHEN
                    str(exchange_id or ""),
                    str(client_order_id or ""),
                    str(exchange_order_id or ""),
                    str(exchange_response_json or ""),
                    float(filled or 0.0),
                    float(filled or 0.0),
                    float(avg_price or 0.0),
                    int(order_id),
                ),
            )
            cur.execute(
                """
                UPDATE strategy_order_intents soi
                SET status = CASE
                        WHEN %s THEN 'filled'
                        WHEN %s > 0 THEN 'partially_filled'
                        ELSE 'submitted'
                    END,
                    exchange_order_id = COALESCE(NULLIF(po.exchange_order_id, ''), soi.exchange_order_id),
                    updated_at = NOW()
                FROM pending_orders po
                WHERE po.id = %s
                  AND po.order_intent_id = soi.id
                """,
                (bool(final_filled), float(filled or 0.0), int(order_id)),
            )
            db.commit()
            cur.close()
        self._register_pending_order_binding(
            order_id=order_id,
            client_order_id=client_order_id,
            exchange_order_id=exchange_order_id,
            exchange_id=exchange_id,
            observed_filled=filled,
        )

    @staticmethod
    def _unrecorded_pending_fill(
        order_id: int,
        cumulative_filled: float,
        *,
        fail_closed: bool = False,
        include_stream_events: bool = False,
    ) -> float:
        """Prevent the immediate REST result racing the private stream event."""
        if int(order_id or 0) <= 0:
            return max(0.0, float(cumulative_filled or 0.0))
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    SELECT COALESCE(SUM(amount), 0) AS recorded
                    FROM qd_strategy_trades
                    WHERE pending_order_id = %s
                    """,
                    (int(order_id),),
                )
                row = cur.fetchone() or {}
                stream_observed = 0.0
                if include_stream_events:
                    cur.execute(
                        """
                        SELECT
                            COALESCE(MAX(
                                CASE WHEN event.is_cumulative
                                     THEN event.cumulative_quantity ELSE 0 END
                            ), 0) AS cumulative,
                            COALESCE(SUM(
                                CASE WHEN event.is_cumulative
                                     THEN 0 ELSE event.quantity END
                            ), 0) AS incremental
                        FROM qd_live_order_bindings binding
                        JOIN qd_execution_events event
                          ON event.credential_id = binding.credential_id
                         AND event.exchange_id = binding.exchange_id
                         AND (
                              (binding.exchange_order_id <> ''
                               AND event.exchange_order_id = binding.exchange_order_id)
                           OR (binding.client_order_id <> ''
                               AND event.client_order_id = binding.client_order_id)
                         )
                        WHERE binding.pending_order_id = %s
                          AND binding.exchange_id = 'futu'
                        """,
                        (int(order_id),),
                    )
                    event_row = cur.fetchone() or {}
                    stream_observed = max(
                        float(event_row.get("cumulative") or 0.0),
                        float(event_row.get("incremental") or 0.0),
                    )
                cur.close()
            already_recorded = max(float(row.get("recorded") or 0.0), stream_observed)
            return max(0.0, float(cumulative_filled or 0.0) - already_recorded)
        except Exception:
            if fail_closed:
                raise
            return max(0.0, float(cumulative_filled or 0.0))

    def _register_pending_order_binding(
        self,
        *,
        order_id: int,
        client_order_id: str,
        exchange_order_id: str,
        exchange_id: str = "",
        market_type: str = "",
        observed_filled: float = 0.0,
    ) -> int:
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute("SELECT * FROM pending_orders WHERE id = %s", (int(order_id),))
                row = cur.fetchone()
                cur.close()
            if not row:
                return 0
            row = dict(row)
            payload = json.loads(str(row.get("payload_json") or "{}")) or {}
            from app.services.execution_streams.repository import ExecutionEventRepository

            return ExecutionEventRepository().register_binding(
                credential_id=int(row.get("credential_id") or payload.get("credential_id") or 0),
                exchange_id=str(exchange_id or row.get("exchange_id") or ""),
                market_type=str(market_type or row.get("market_type") or payload.get("market_type") or "swap"),
                owner_type="pending_order",
                owner_id=int(order_id),
                user_id=int(row.get("user_id") or 1),
                strategy_id=int(row.get("strategy_id") or payload.get("strategy_id") or 0),
                pending_order_id=int(order_id),
                strategy_run_id=int(row.get("strategy_run_id") or payload.get("strategy_run_id") or 0),
                order_intent_id=int(row.get("order_intent_id") or payload.get("order_intent_id") or 0),
                symbol=str(row.get("symbol") or payload.get("symbol") or ""),
                signal_type=str(row.get("signal_type") or payload.get("signal_type") or ""),
                client_order_id=str(client_order_id or row.get("client_order_id") or ""),
                exchange_order_id=str(exchange_order_id or row.get("exchange_order_id") or ""),
                observed_filled=float(observed_filled or row.get("filled") or 0.0),
            )
        except Exception:
            logger.debug("pending order binding registration failed id=%s", order_id, exc_info=True)
            return 0

    def _register_native_protection_bindings(
        self,
        *,
        order_id: int,
        responses: List[Dict[str, Any]],
        exchange_id: str = "",
        market_type: str = "swap",
    ) -> None:
        if not responses:
            return
        binding_id = self._register_pending_order_binding(
            order_id=int(order_id),
            client_order_id="",
            exchange_order_id="",
            exchange_id=str(exchange_id or ""),
            market_type=str(market_type or "swap"),
        )
        if binding_id <= 0:
            raise RuntimeError("native_protection_binding_unavailable")
        from app.services.execution_streams.repository import ExecutionEventRepository

        repository = ExecutionEventRepository()
        for response in responses:
            protection = response.get("_qd_protection") if isinstance(response, dict) else None
            if not isinstance(protection, dict):
                continue
            repository.register_identifiers(
                binding_id,
                protection.get("identifiers") or [],
                role=str(protection.get("role") or "protection"),
            )

    def _mark_failed(self, order_id: int, error: str) -> None:
        from app.services.live_trading.partner_attribution import redact_partner_attribution

        error = str(redact_partner_attribution(str(error or "failed")))
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT * FROM pending_orders WHERE id = %s FOR UPDATE", (int(order_id),))
            previous = cur.fetchone() or {}
            if previous.get("status") in {"failed", "filled", "cancelled"}:
                cur.close()
                return
            cur.execute(
                """
                UPDATE pending_orders
                SET status = 'failed',
                    last_error = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (str(error or "failed"), int(order_id)),
            )
            cur.execute(
                """
                UPDATE strategy_order_intents soi
                SET status = 'rejected',
                    updated_at = NOW()
                FROM pending_orders po
                WHERE po.id = %s
                  AND po.order_intent_id = soi.id
                """,
                (int(order_id),),
            )
            record_pending_order_outcome(cur, previous, accepted=False, reason=error)
            db.commit()
            cur.close()

    def _mark_deferred(self, order_id: int, reason: str) -> None:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                UPDATE pending_orders
                SET status = CASE WHEN attempts >= max_attempts THEN 'failed' ELSE 'pending' END,
                    last_error = %s,
                    updated_at = NOW()
                WHERE id = %s
                """,
                (str(reason or "deferred"), int(order_id)),
            )
            cur.execute(
                """
                UPDATE strategy_order_intents soi
                SET status = 'rejected', updated_at = NOW()
                FROM pending_orders po
                WHERE po.id = %s AND po.order_intent_id = soi.id AND po.status = 'failed'
                """,
                (int(order_id),),
            )
            db.commit()
            cur.close()
