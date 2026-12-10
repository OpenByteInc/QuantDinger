"""Bounded dispatch lanes; PostgreSQL claims remain the execution authority."""

from concurrent.futures import ThreadPoolExecutor, wait
import threading


def account_lane(row):
    credential = int(row.get("credential_id") or 0)
    return (int(row.get("user_id") or 0), credential) if credential > 0 else (0, 0)


class AccountDispatchScheduler:
    def __init__(self, dispatch, *, capacity=8, on_ready=lambda: None):
        self.capacity = max(1, min(32, int(capacity)))
        self._dispatch = dispatch
        self._on_ready = on_ready
        self._pool = ThreadPoolExecutor(max_workers=self.capacity, thread_name_prefix="OrderAccount")
        self._lock = threading.Lock()
        self._lanes = {}
        self._closed = False

    def submit(self, row):
        lane = account_lane(row)
        with self._lock:
            if self._closed or lane in self._lanes or len(self._lanes) >= self.capacity:
                return False
            future = self._pool.submit(self._dispatch, row)
            self._lanes[lane] = future
        # Register outside the lock: completed futures invoke callbacks inline.
        future.add_done_callback(lambda result: self._completed(lane, result))
        return True

    def _completed(self, lane, future):
        with self._lock:
            if self._lanes.get(lane) is future:
                del self._lanes[lane]
        self._on_ready()

    def close(self, timeout=5):
        with self._lock:
            self._closed = True
            pending = tuple(self._lanes.values())
        self._pool.shutdown(wait=False, cancel_futures=True)
        if pending:
            wait(pending, timeout=max(0, timeout))

    @property
    def idle(self):
        with self._lock:
            return not self._lanes
