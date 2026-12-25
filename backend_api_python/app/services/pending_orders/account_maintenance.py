"""Background account maintenance owned by the trading worker."""

import os
import threading
import time

from app.utils.logger import get_logger

logger = get_logger(__name__)


def maybe_sync_positions(self) -> None:
    schedule_virtual_account_sync(self)
    if not self._position_sync_enabled:
        return
    now = time.time()
    if self._position_sync_interval_sec <= 0:
        return
    if now - float(self._last_position_sync_ts or 0.0) < float(self._position_sync_interval_sec):
        return
    logger.debug(f"[PendingOrderWorker] Triggering sync... (now={now}, last={self._last_position_sync_ts})")
    self._last_position_sync_ts = now
    schedule_stopped_account_sync(self)
    try:
        self._sync_positions_best_effort()
        from app.services.live_trading.funding_reconciliation import sync_running_strategy_funding
        sync_running_strategy_funding()
        from app.services.live_trading.alpaca_activity_reconciliation import sync_running_alpaca_activities
        sync_running_alpaca_activities()
    except Exception as e:
        logger.debug(f"position sync skipped/failed: {e}")


def schedule_stopped_account_sync(self) -> None:
    """Refresh retained inventory off the order loop. Never restart or submit for stopped strategies."""
    if os.getenv("QD_PROCESS_ROLE", "").strip().lower() != "trading":
        return
    now = time.monotonic()
    last = getattr(self, "_last_stopped_sync_ts", None)
    thread = getattr(self, "_stopped_sync_thread", None)
    if (last is not None and now - last < 300) or (thread is not None and thread.is_alive()):
        return

    def _refresh():
        try:
            from app.services.live_trading.stopped_account_sync import refresh_retained_accounts

            refresh_retained_accounts()
        except Exception:
            logger.warning("Stopped account sweep failed", exc_info=True)

    self._last_stopped_sync_ts = now
    self._stopped_sync_thread = threading.Thread(target=_refresh, name="StoppedAccountSweep", daemon=True)
    self._stopped_sync_thread.start()


def schedule_virtual_account_sync(self) -> None:
    """Run virtual-ledger maintenance off the shared reconciliation thread.

    `sync_virtual_accounts` performs public HTTP calls (funding history and
    hourly marks) for virtual strategies. It must never block live order
    reconciliation, so it runs on its own daemon thread and only in the
    trading worker process, never in the HTTP backend.
    """
    if str(os.getenv("QD_PROCESS_ROLE", "")).strip().lower() != "trading":
        return
    now = time.monotonic()
    last_sync = getattr(self, "_last_virtual_sync_ts", None)
    if last_sync is not None and now - float(last_sync) < 30.0:
        return
    thread = getattr(self, "_virtual_sync_thread", None)
    if thread is not None and thread.is_alive():
        return
    self._last_virtual_sync_ts = now

    def _refresh() -> None:
        try:
            from app.services.virtual_trading import sync_virtual_accounts

            sync_virtual_accounts()
        except Exception:
            logger.debug("Virtual account sweep failed", exc_info=True)

    self._virtual_sync_thread = threading.Thread(
        target=_refresh,
        name="VirtualAccountSweep",
        daemon=True,
    )
    self._virtual_sync_thread.start()
