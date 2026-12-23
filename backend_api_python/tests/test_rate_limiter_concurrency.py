"""Concurrent callers reserve separate provider request slots."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock

import pytest

from app.data_sources import rate_limiter


def test_concurrent_waits_reserve_distinct_slots_without_holding_lock_during_sleep(monkeypatch):
    barrier = Barrier(4)
    recorded = []
    recorded_lock = Lock()
    monkeypatch.setattr(rate_limiter.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(rate_limiter.random, "uniform", lambda *_: 0.5)

    def sleep(seconds):
        with recorded_lock:
            recorded.append(seconds)
        barrier.wait(timeout=5)

    monkeypatch.setattr(rate_limiter.time, "sleep", sleep)
    limiter = rate_limiter.RateLimiter(min_interval=1.0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        waits = list(pool.map(lambda _: limiter.wait(), range(4)))
    assert sorted(waits) == pytest.approx([0.5, 2.0, 3.5, 5.0])
    assert sorted(recorded) == sorted(waits)


def test_limiter_reset_and_idle_time_do_not_keep_stale_reservations(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(rate_limiter.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(rate_limiter.time, "sleep", lambda _: None)
    monkeypatch.setattr(rate_limiter.random, "uniform", lambda *_: 0.5)
    limiter = rate_limiter.RateLimiter()
    assert limiter.wait() == 0.5
    assert limiter.wait() == 2.0
    limiter.reset()
    assert limiter.wait() == 0.5
    now[0] = 200.0
    assert limiter.wait() == 0.5
