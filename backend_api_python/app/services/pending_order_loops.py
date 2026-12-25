"""Independent order dispatch and exchange reconciliation loops."""
import os
import threading
import time
from datetime import datetime, timezone

from app.services.pending_orders.claims import claim_pending_batch, release_unsent_claim
from app.services.pending_orders.dispatch_scheduler import DEFAULT_ACCOUNT_CONCURRENCY, EXIT_SLOTS, AccountDispatchScheduler
from app.services.pending_orders.wakeup import consume_order_wakeups
from app.utils.logger import get_logger

logger = get_logger(__name__)


def log_order_ack(order, payload, sent):
    """Measure actual acknowledgement separately from fill/fee polling."""
    try:
        now, wall_ms = time.monotonic(), time.time() * 1000
        started = order.get("_dispatch_started", sent)
        created = order.get("created_at")
        queued_ms = -1
        if isinstance(created, datetime):
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            queued_ms = wall_ms - (now - started) * 1000 - created.timestamp() * 1000
        submit_ms = payload.get("submit_started_ms")
        intent_ms = payload.get("intent_received_ms")
        logger.info(
            "Order acknowledgement pending_id=%s queue_ms=%.1f prepare_ms=%.1f send_to_ack_ms=%.1f "
            "submit_to_ack_ms=%.1f intent_to_ack_ms=%.1f",
            order["id"], queued_ms, (sent - started) * 1000, (now - sent) * 1000,
            wall_ms - float(submit_ms) if submit_ms else -1,
            wall_ms - float(intent_ms) if intent_ms else -1,
        )
    except Exception:
        logger.debug("Order timing unavailable", exc_info=True)


class PendingOrderLoops:
    def _init_dispatch(self):
        self._dispatch_wake = {True: threading.Event(), False: threading.Event()}
        self._sync_wake = threading.Event()
        self._broker_sync_wake = threading.Event()
        self._dispatch_scheduler = None
        self._next_stale_check = {}

    def _start_dispatch(self):
        previous = self._dispatch_scheduler
        if previous is not None and not previous.idle:
            return False
        if previous is not None:
            previous.close(timeout=0)
        capacity = int(os.getenv("PENDING_ORDER_ACCOUNT_CONCURRENCY") or DEFAULT_ACCOUNT_CONCURRENCY)
        if capacity > 8:
            from app.utils.db_postgres import connection_pool_capacity

            # Each live order can hold an advisory-lock connection across venue I/O.
            # Leave room for exits, ledger writes, lease renewal and reconciliation.
            pool_size = connection_pool_capacity()
            capacity = min(capacity, max(1, pool_size - max(8, pool_size // 4)))
        self._dispatch_scheduler = AccountDispatchScheduler(
            self._dispatch_claimed,
            capacity=capacity,
            venue_capacity=int(os.getenv("PENDING_ORDER_VENUE_CONCURRENCY", "8")),
            on_ready=self._dispatch_wake[True].set,
        )
        logger.info(
            "Live order dispatch ready: account_slots=%s per_venue=%s reserved_exits=%s",
            self._dispatch_scheduler.capacity, self._dispatch_scheduler.venue_capacity, EXIT_SLOTS,
        )
        return True

    def _wake_dispatch(self):
        for event in self._dispatch_wake.values():
            event.set()

    def _run_wakeup_loop(self):
        consume_order_wakeups(self._stop_event, self._wake_dispatch)

    def _run_loop(self, live: bool) -> None:
        wake = self._dispatch_wake[live]
        interval = min(0.2, self.poll_interval_sec) if live else self.poll_interval_sec
        while not self._stop_event.is_set():
            wake.clear()
            try:
                self._tick(live=live)
            except Exception as e:
                logger.warning("PendingOrderWorker tick error: live=%s error=%s", live, e)
            wake.wait(interval)

    def _run_broker_sync_loop(self) -> None:
        self._run_fill_sync_loop(self._broker_sync_wake, self._sync_alpaca_sent_orders)

    def _run_exchange_sync_loop(self) -> None:
        self._run_fill_sync_loop(self._sync_wake, self._sync_live_sent_orders)

    def _run_fill_sync_loop(self, wake, sync) -> None:
        """Do not make acknowledgements wait for full account scans."""
        while not self._stop_event.is_set():
            wake.clear()
            try:
                if not self.lease_guard or self.lease_guard():
                    sync()
            except Exception:
                logger.warning("Order reconciliation failed: %s", sync.__name__, exc_info=True)
            if not self._stop_event.is_set():
                wake.wait(self.poll_interval_sec)

    def _run_sync_loop(self) -> None:
        next_preparation = 0.0
        while not self._stop_event.is_set():
            for sync in (self._sync_quick_trade_orders, self._maybe_sync_positions):
                if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
                    break
                try:
                    sync()
                except Exception:
                    logger.warning("Order reconciliation failed: %s", sync.__name__, exc_info=True)
            if (not self._stop_event.is_set() and time.monotonic() >= next_preparation
                    and (not self.lease_guard or self.lease_guard())):
                next_preparation = time.monotonic() + 15.0
                try:
                    from app.services.live_trading.order_warmup import warm_running_strategy_accounts
                    warm_running_strategy_accounts()
                except Exception:
                    logger.debug("Strategy account preparation unavailable", exc_info=True)
            self._stop_event.wait(self.poll_interval_sec)

    def _run_batch_loop(self) -> None:
        from app.services.pending_orders.rebalance_batches import reconcile_order_batches

        while not self._stop_event.is_set():
            try:
                if not self.lease_guard or self.lease_guard():
                    reconcile_order_batches(self._notifier)
            except Exception:
                logger.warning("Order batch reconciliation failed", exc_info=True)
            self._stop_event.wait(self.poll_interval_sec)

    def _tick(self, *, live: bool) -> None:
        scheduler = self._dispatch_scheduler if live else None
        if scheduler is not None and scheduler.full:
            return
        if self.lease_guard and not self.lease_guard():
            return
        limit = self.batch_size if scheduler is None else max(self.batch_size, scheduler.capacity)
        orders = self._fetch_pending_orders(limit=limit, live=live)
        if not orders:
            return

        if scheduler is not None:
            scheduler.submit_ready(
                orders, claim=claim_pending_batch, send=self._send_claimed, release=release_unsent_claim,
                active=lambda: not self._stop_event.is_set() and (not self.lease_guard or self.lease_guard()),
            )
            return
        for o in orders:
            if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
                break
            self._dispatch_claimed(o)

    def _dispatch_claimed(self, order):
        if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
            return
        oid = int(order.get("id") or 0)
        if not oid:
            return
        if order.get("dispatch_version"):
            # Exits claim immediately, but must still match the size and state just read.
            revision = claim_pending_batch([order]).get(oid)
            if revision is None:
                return
            if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
                release_unsent_claim(oid, revision)
                return
        elif not self._mark_processing(order_id=oid):
            return
        PendingOrderLoops._send_claimed(self, order)

    def _send_claimed(self, order):
        oid = int(order["id"])
        started = time.monotonic()
        try:
            self._dispatch_one({**order, "_dispatch_started": started})
        except Exception as exc:
            self._mark_failed(order_id=oid, error=str(exc))
        finally:
            logger.info("Order dispatch timing: pending_id=%s elapsed_ms=%.1f", oid,
                        (time.monotonic() - started) * 1000)
            self._sync_wake.set()

