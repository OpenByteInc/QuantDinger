"""Exercise the real evaluator and price snapshots without exchange or database access."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Event, get_ident
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import market_price_stream as stream
from app.services import shared_market_price_feed as shared
from app.services.market.entitlements import market_owner, owner_id
from app.services.strategy_runtime.scheduler import CooperativeRuntimeScheduler
from app.utils.request_priority import position_quotes, reading_positions


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setenv("QD_REST_FALLBACK_WORKERS", "2")
    monkeypatch.setenv("QD_REST_FALLBACK_TIMEOUT_SEC", "0.1")
    monkeypatch.setenv("QD_REST_FALLBACK_RETRY_SEC", "3")
    monkeypatch.setenv("STRATEGY_EVALUATOR_THREADS", "4")
    pool = shared._RestPool()
    monkeypatch.setattr(shared, "_rest_pool", pool)
    monkeypatch.setattr(stream.PublicMarketPriceFeed, "start", lambda self: None)
    registry = shared.SharedPublicMarketPriceFeedRegistry()
    handles = []

    def acquire(loader):
        handle = registry.acquire(
            exchange_id="okx", market_type="swap", instruments=[{"key": "btc", "symbol": "BTC/USDT"}],
            rest_fallback=loader, fallback_ttl_seconds=0.25,
        )
        handles.append(handle)
        return handle

    try:
        yield SimpleNamespace(acquire=acquire, pool=pool, registry=registry)
    finally:
        for handle in handles:
            handle.release()
        pool.executor.shutdown(wait=True)
        assert registry.snapshot() == {"feeds": 0, "references": 0}


def test_slow_rest_is_bounded_and_late_result_uses_request_time(isolated):
    unblock, started = Event(), Event()
    calls = []
    marker = ContextVar("fallback_test_owner", default=None)

    def slow():
        calls.append((get_ident(), owner_id(), reading_positions(), marker.get()))
        started.set()
        unblock.wait(4)
        return {"btc": 112.0}

    first, follower = isolated.acquire(slow), isolated.acquire(slow)
    token = marker.set(42)
    try:
        with market_owner(17), position_quotes():
            before = monotonic()
            assert first.snapshot().prices == {}
            after = monotonic()
        assert after - before < 0.8
        assert started.wait(1)
        assert len(calls) == 1
        assert calls[0][1:] == (17, True, 42)
        assert calls[0][0] != get_ident()
        pending = first._fallback.pending
        assert pending is not None and not pending.done()
        assert follower.snapshot().prices == {}
        assert len(calls) == 1
        assert first._fallback.retry_at > after
    finally:
        marker.reset(token)
        unblock.set()
    pending.result(timeout=1)
    result = follower.snapshot()
    assert result.prices == {"btc": 112.0}
    assert before <= result.observed_at["btc"] <= after
    assert len(calls) == 1
    assert isolated.pool.executor.submit(lambda: (owner_id(), reading_positions(), marker.get())).result() == (
        None, False, None,
    )


def test_shared_stream_keeps_private_reads_and_cached_results_separate(isolated):
    release, started = Event(), Event()

    def slow():
        started.set()
        release.wait(4)
        return {"btc": float(owner_id())}

    fast = Mock(side_effect=lambda: {"btc": float(owner_id())})
    first, other = isolated.acquire(slow), isolated.acquire(fast)
    assert first._entry is other._entry
    try:
        with market_owner(17):
            assert not first.snapshot().prices
        assert started.wait(1)
        pending = first._fallback.pending
        with market_owner(29):
            assert other.snapshot().prices == {"btc": 29}
        with market_owner(17):
            assert not first.snapshot().prices
    finally:
        release.set()
    pending.result(timeout=1)
    with market_owner(17):
        assert first.snapshot().prices == {"btc": 17}
    with market_owner(29):
        assert other.snapshot().prices == {"btc": 29}
    fast.assert_called_once_with()


def test_same_loader_does_not_hold_lock_or_block_followers(isolated):
    started, release = Event(), Event()
    isolated.pool.timeout = 1.5

    def slow():
        started.set()
        release.wait(4)
        return {"btc": 105}

    first, follower = isolated.acquire(slow), isolated.acquire(slow)
    with ThreadPoolExecutor(max_workers=2) as readers:
        initial = readers.submit(first.snapshot)
        try:
            assert started.wait(1)
            assert readers.submit(follower.snapshot).result(timeout=0.5).prices == {}
            assert not initial.done()
            first._entry.feed._update("BTC-USDT-SWAP", 109)
        finally:
            release.set()
        result = initial.result(timeout=1)
    assert result.prices == {"btc": 109}
    assert result.source == "public_websocket"


def test_pool_has_no_backlog_and_never_runs_rest_inline(isolated):
    release = Event()
    isolated.pool.timeout = 0
    running = [Event(), Event()]

    def block(event):
        event.set()
        release.wait(4)
        return {"btc": 2}

    first, second = [isolated.acquire(lambda event=e: block(event)) for e in running]
    overflow = Mock(return_value={"btc": 33})
    extra = isolated.acquire(overflow)
    try:
        assert not first.snapshot().prices and not second.snapshot().prices
        assert all(e.wait(1) for e in running)
        for _ in range(100):
            assert not extra.snapshot().prices
        assert extra._fallback.pending is None
        overflow.assert_not_called()
        released = [Event(), Event()]
        for handle, event in zip((first, second), released):
            handle._fallback.pending.add_done_callback(lambda _, done=event: done.set())
        first.release()
        second.release()
    finally:
        release.set()
    assert all(event.wait(1) for event in released)
    isolated.pool.timeout = 1.5
    assert extra.snapshot().prices == {"btc": 33}
    overflow.assert_called_once_with()


@pytest.mark.parametrize("bad_result", [None, {}, ConnectionError("unavailable")])
def test_failure_preserves_cache_age_and_retries_after_cooldown(isolated, monkeypatch, bad_result):
    clock = SimpleNamespace(now=100.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(shared, "time", clock)
    monkeypatch.setattr(stream, "time", clock)
    load = Mock(side_effect=[{"btc": 10}, bad_result, {"btc": 12}])
    handle = isolated.acquire(load)
    assert handle.snapshot(max_age_seconds=1).prices == {"btc": 10}
    clock.now += 0.5
    cached = handle.snapshot(max_age_seconds=1)
    assert cached.prices == {"btc": 10} and cached.observed_at["btc"] == 100
    clock.now += 1
    assert handle.snapshot(max_age_seconds=1).source == "unavailable"
    assert load.call_count == 2
    clock.now += 2
    assert handle.snapshot(max_age_seconds=1).prices == {"btc": 12}
    assert load.call_count == 3


def test_timeout_preserves_cache_until_its_original_age_limit(isolated, monkeypatch):
    clock = SimpleNamespace(now=100.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(shared, "time", clock)
    monkeypatch.setattr(stream, "time", clock)
    release = Event()
    calls = []

    def refresh():
        calls.append(clock.now)
        if len(calls) == 2:
            release.wait(4)
        return {"btc": len(calls)}

    handle = isolated.acquire(refresh)
    assert handle.snapshot(max_age_seconds=1).prices == {"btc": 1}
    try:
        clock.now = 100.5
        cached = handle.snapshot(max_age_seconds=1)
        assert cached.prices == {"btc": 1} and cached.observed_at["btc"] == 100
        pending = handle._fallback.pending
        clock.now = 101.25
        assert handle.snapshot(max_age_seconds=1).source == "unavailable"
    finally:
        release.set()
    pending.result(timeout=1)
    updated = handle.snapshot(max_age_seconds=1)
    assert updated.prices == {"btc": 2} and updated.observed_at["btc"] == 100.5
    clock.now = 102.0
    assert handle.snapshot(max_age_seconds=1).source == "unavailable"
    clock.now = 103.5
    assert handle.snapshot(max_age_seconds=1).prices == {"btc": 3}
    assert calls == [100, 100.5, 103.5]


def test_expired_completion_cannot_relabel_old_data_as_fresh(isolated, monkeypatch):
    release = Event()
    handle = isolated.acquire(lambda: (release.wait(4), {"btc": 100})[1])
    try:
        assert not handle.snapshot(max_age_seconds=0.5).prices
        pending = handle._fallback.pending
    finally:
        release.set()
    pending.result(timeout=1)
    expired_at = handle._fallback.requested_at + 1
    clock = SimpleNamespace(monotonic=lambda: expired_at)
    monkeypatch.setattr(shared, "time", clock)
    monkeypatch.setattr(stream, "time", clock)
    assert handle.snapshot(max_age_seconds=0.5).source == "unavailable"
    assert handle._fallback.pending is None


def test_lone_evaluator_never_waits_for_the_network(isolated, monkeypatch):
    monkeypatch.setenv("STRATEGY_EVALUATOR_THREADS", "1")
    monkeypatch.setenv("QD_REST_FALLBACK_TIMEOUT_SEC", "1.5")
    pool = shared._RestPool()
    monkeypatch.setattr(shared, "_rest_pool", pool)
    release = Event()
    handle = isolated.acquire(lambda: (release.wait(4), {"btc": 100})[1])
    try:
        before = monotonic()
        assert not handle.snapshot().prices
        assert monotonic() - before < 0.5
        pending = handle._fallback.pending
    finally:
        release.set()
        pool.executor.shutdown(wait=True)
    assert pending.done()
    assert handle.snapshot().prices == {"btc": 100}


def test_small_evaluator_pool_keeps_a_worker_for_healthy_strategies(isolated, monkeypatch):
    monkeypatch.setenv("STRATEGY_EVALUATOR_THREADS", "2")
    monkeypatch.setenv("QD_REST_FALLBACK_TIMEOUT_SEC", "1.5")
    pool = shared._RestPool()
    monkeypatch.setattr(shared, "_rest_pool", pool)
    scheduler = CooperativeRuntimeScheduler(worker_count=2)
    scheduler.start()
    release, healthy = Event(), Event()
    started = [Event(), Event()]

    def blocked(event):
        event.set()
        release.wait(4)
        return {"btc": 1}

    def strategy(handle):
        if handle:
            handle.snapshot()
        else:
            healthy.set()
        yield 0.0

    try:
        for index, event in enumerate(started):
            handle = isolated.acquire(lambda e=event: blocked(e))
            scheduler.create(strategy_id=index + 1, runtime=strategy(handle), stop_event=Event()).start()
            assert event.wait(1)
        scheduler.create(strategy_id=3, runtime=strategy(None), stop_event=Event()).start()
        assert healthy.wait(0.6)
    finally:
        release.set()
        scheduler.close(timeout=2)
        pool.executor.shutdown(wait=True)


def test_invalid_settings_and_executor_shutdown_fail_safely(isolated, monkeypatch):
    monkeypatch.setenv("QD_REST_FALLBACK_TIMEOUT_SEC", "nan")
    monkeypatch.setenv("QD_REST_FALLBACK_RETRY_SEC", "invalid")
    monkeypatch.setenv("QD_REST_FALLBACK_WORKERS", "-1")
    pool = shared._RestPool()
    assert pool.timeout == 1.5 and pool.retry == 3
    pool.executor.shutdown()
    monkeypatch.setattr(shared, "_rest_pool", pool)
    loader = Mock()
    assert not isolated.acquire(loader).snapshot().prices
    loader.assert_not_called()
