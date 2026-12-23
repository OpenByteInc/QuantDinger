"""Independent order dispatch and exchange reconciliation loops."""
import os
import threading
import time

from app.services.pending_orders.dispatch_scheduler import AccountDispatchScheduler
from app.services.pending_orders.wakeup import consume_order_wakeups
from app.utils.logger import get_logger

logger = get_logger(__name__)


class PendingOrderLoops:
    def _init_dispatch(self):
        self._dispatch_wake = {True: threading.Event(), False: threading.Event()}
        self._sync_wake = threading.Event()
        self._broker_sync_wake = threading.Event()
        self._futu_sync_wake = threading.Event()
        self._dispatch_scheduler = None

    def _start_dispatch(self):
        previous = self._dispatch_scheduler
        if previous is not None and not previous.idle:
            return False
        if previous is not None:
            previous.close(timeout=0)
        self._dispatch_scheduler = AccountDispatchScheduler(
            self._dispatch_claimed,
            capacity=int(os.getenv("PENDING_ORDER_ACCOUNT_CONCURRENCY", "8")),
            on_ready=self._dispatch_wake[True].set,
        )
        return True

    def _wake_dispatch(self):
        for event in self._dispatch_wake.values():
            event.set()

    def _run_wakeup_loop(self):
        consume_order_wakeups(self._stop_event, self._wake_dispatch)

    def _run_loop(self, live: bool) -> None:
        wake = self._dispatch_wake[live]
        while not self._stop_event.is_set():
            wake.clear()
            try:
                self._tick(live=live)
            except Exception as e:
                logger.warning("PendingOrderWorker tick error: live=%s error=%s", live, e)
            wake.wait(self.poll_interval_sec)

    def _run_broker_sync_loop(self) -> None:
        self._run_fill_sync_loop(self._broker_sync_wake, self._sync_alpaca_sent_orders)

    def _run_exchange_sync_loop(self) -> None:
        self._run_fill_sync_loop(self._sync_wake, self._sync_live_sent_orders)

    def _run_futu_sync_loop(self) -> None:
        self._run_fill_sync_loop(self._futu_sync_wake, self._sync_futu_sent_orders)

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
        if self.lease_guard and not self.lease_guard():
            return
        orders = self._fetch_pending_orders(limit=self.batch_size, live=live)
        if not orders:
            return

        for o in orders:
            if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
                break
            if live and self._dispatch_scheduler is not None:
                self._dispatch_scheduler.submit(o)
            else:
                self._dispatch_claimed(o)

    def _dispatch_claimed(self, order):
        if self._stop_event.is_set() or (self.lease_guard and not self.lease_guard()):
            return
        oid = int(order.get("id") or 0)
        if not oid or not self._mark_processing(order_id=oid):
            return
        started = time.monotonic()
        try:
            self._dispatch_one(order)
        except Exception as exc:
            self._mark_failed(order_id=oid, error=str(exc))
        finally:
            logger.info("Order dispatch timing: pending_id=%s elapsed_ms=%.1f", oid,
                        (time.monotonic() - started) * 1000)
            self._sync_wake.set()

