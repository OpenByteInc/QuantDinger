"""Bounded dispatch lanes; PostgreSQL claims remain the execution authority."""

from collections import Counter, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
import threading

from app.services.live_trading.records import normalize_strategy_symbol


CRYPTO_VENUES = frozenset({"binance", "okx", "bitget", "bybit", "gate", "htx"})
DEFAULT_ACCOUNT_CONCURRENCY = 24
EXIT_SLOTS = 2


def _is_exit(row):
    return str(row.get("signal_type") or "").lower() in {
        "close_long", "close_short", "reduce_long", "reduce_short",
    }


def _instrument(row):
    symbol = normalize_strategy_symbol(str(row.get("symbol") or "").replace("_", "/"))
    if not symbol:
        return ""
    if str(row.get("market_type") or "").lower() == "spot":
        # BTC/USDT and BTC/USDC both sell from the same BTC wallet.
        return symbol.partition("/")[0] if "/" in symbol else ""
    return symbol


def account_lane(row):
    credential = int(row.get("credential_id") or 0)
    return (int(row.get("user_id") or 0), credential) if credential > 0 else (0, 0)


class AccountDispatchScheduler:
    def __init__(self, dispatch, *, capacity=DEFAULT_ACCOUNT_CONCURRENCY, venue_capacity=8, on_ready=lambda: None):
        self.capacity = max(1, min(80, int(capacity)))
        self.venue_capacity = max(1, min(32, int(venue_capacity)))
        self._dispatch = dispatch
        self._on_ready = on_ready
        self._pool = ThreadPoolExecutor(max_workers=self.capacity, thread_name_prefix="OrderAccount")
        self._exits = ThreadPoolExecutor(max_workers=EXIT_SLOTS, thread_name_prefix="OrderExit")
        self._fills = ThreadPoolExecutor(max_workers=min(4, self.capacity), thread_name_prefix="OrderFill")
        self._deliveries = [
            ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"OrderNotice-{i}") for i in range(4)
        ]
        self._notice_slots = threading.BoundedSemaphore(128)
        self._lock = threading.Lock()
        self._lanes = {}
        self._closed = False
        self._last_turn = {}
        self._turn = 0

    def submit(self, row, *, dispatch=None):
        lane = account_lane(row)
        exit_order = _is_exit(row)
        venue = str(row.get("exchange_id") or "").lower()
        symbol = _instrument(row) if (
            venue in CRYPTO_VENUES and lane[0] > 0 and lane[1] > 0
        ) else ""
        with self._lock:
            if self._closed:
                return False
            if not exit_order and sum(k[1] == venue and not k[3] for k in self._lanes) >= self.venue_capacity:
                return False
            # Only reductions may overlap another symbol on the same credential.
            # New exposure still shares one spending decision across the account.
            active = [key for key in self._lanes if key[0] == lane]
            if active and (not exit_order or not symbol or len(active) >= EXIT_SLOTS + 1
                           or any(not key[2] or key[1] != venue or key[2] == symbol for key in active)):
                return False
            reserved = sum(key[3] for key in self._lanes)
            use_exit = exit_order and reserved < EXIT_SLOTS
            if not use_exit and len(self._lanes) - reserved >= self.capacity:
                return False
            key = (lane, venue, symbol, use_exit)
            pool = self._exits if use_exit else self._pool
            future = pool.submit(dispatch or self._dispatch, row)
            self._lanes[key] = future
            if not exit_order:
                self._turn += 1
                self._last_turn[venue] = self._turn
        # Register outside the lock: completed futures invoke callbacks inline.
        future.add_done_callback(lambda result: self._completed(key, result))
        return True

    def submit_ready(self, rows, *, claim, send, active, release=None):
        """Send exits immediately. Reserve only available entry slots before one DB claim."""
        entries = {}
        for row in rows:
            if _is_exit(row) or not row.get("dispatch_version"):
                if not active():
                    return
                self.submit(row)
            else:
                venue = str(row.get("exchange_id") or "").lower()
                entries.setdefault(venue, deque()).append(row)
        if not entries or not active():
            return

        with self._lock:
            counts = Counter(key[1] for key in self._lanes if not key[3])
            turns = self._last_turn.copy()
        free = self.capacity - sum(counts.values())
        if free <= 0:
            return
        batch = []
        ready = Future()

        def dispatch(row):
            claims = ready.result()
            if row["id"] not in claims:
                return
            if not self._closed and active():
                send(row)
            elif release is not None:
                release(row["id"], claims[row["id"]])

        acquired = {}
        try:
            while entries and len(batch) < free:
                # Give less occupied venues the next turn, lending spare capacity
                # to a single venue when no other work competes for it.
                venue = min(entries, key=lambda v: (counts[v], turns.get(v, 0)))
                row = entries[venue].popleft()
                if not entries[venue]:
                    del entries[venue]
                if self.submit(row, dispatch=dispatch):
                    counts[venue] += 1
                    batch.append(row)
                if counts[venue] >= self.venue_capacity:
                    entries.pop(venue, None)
            if batch and active():
                acquired = claim(batch)
        finally:
            ready.set_result(acquired)

    def _completed(self, lane, future):
        with self._lock:
            if self._lanes.get(lane) is future:
                del self._lanes[lane]
        self._on_ready()

    def reconcile_new_orders(self, rows, reconcile):
        """Process the bounded initial ACK batch in order within each account."""
        lanes = {}
        for row in rows:
            lanes.setdefault(account_lane(row), []).append(row)
        if len(lanes) <= 1:
            reconcile(rows)
            return
        for _ in self._fills.map(reconcile, lanes.values()):
            pass

    def schedule_notice(self, strategy_id, deliver):
        """Keep slow notification transports outside the trade lock; bound the backlog."""
        if not self._notice_slots.acquire(blocking=False):
            return False
        try:
            pool = self._deliveries[int(strategy_id) % len(self._deliveries)]
            future = pool.submit(deliver)
        except RuntimeError:
            self._notice_slots.release()
            return False
        future.add_done_callback(lambda _: self._notice_slots.release())
        return True

    def close(self, timeout=5):
        with self._lock:
            self._closed = True
            pending = tuple(self._lanes.values())
        # Queued reservations need to release any claim committed during shutdown.
        self._pool.shutdown(wait=False)
        self._exits.shutdown(wait=False, cancel_futures=True)
        self._fills.shutdown(wait=False, cancel_futures=True)
        for pool in self._deliveries:
            pool.shutdown(wait=False)
        if pending:
            wait(pending, timeout=max(0, timeout))

    @property
    def full(self):
        with self._lock:
            return self._closed or len(self._lanes) >= self.capacity + EXIT_SLOTS

    @property
    def idle(self):
        with self._lock:
            return not self._lanes
