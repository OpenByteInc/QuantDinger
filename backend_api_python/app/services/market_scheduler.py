"""Admission and coalescing for outbound public market reads. No account or order data."""

import time
from app.services.market.entitlements import submit_market
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextvars import ContextVar
from copy import deepcopy
from threading import Condition

from prometheus_client import Counter

from app.observability.market import failure_reason
from app.utils.logger import get_logger
from app.utils.request_priority import Priority, current_priority, reading_positions, request_priority

logger = get_logger(__name__)
_display_lane = ContextVar('public_display_lane', default=None)
SCHEDULED = Counter(
    "quantdinger_market_dispatch_total", "Public market scheduler decisions.",
    ("operation", "decision"),
)


class MarketScheduler:
    """Share identical reads without passing request-local state between callers.

    Synchronous leaders retain the calling thread, including provider diagnostics.
    Only public display data enters the short, asynchronous aggregation window.
    """

    def __init__(self, *, concurrency=8, window=0.015, capacity=2000):
        self._condition = Condition()
        self._reads = {}
        self._active = {}
        self._limit = concurrency
        self._window = window
        self._capacity = capacity
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="market_batch")
        self._queued = {}
        self._symbols = {}
        self._cooldown = {}

    def read(self, market, operation, identity, load, *, venue="", product="", timeout=15, provider_scope=None):
        from app.services.market_data_service import FeedRoute, market_data, scope_key

        route = FeedRoute.of(market, venue, product)
        priority = current_priority()
        family = "quotes" if operation in {"ticker", "batch", "regular"} else operation
        scope = provider_scope if provider_scope is not None else market_data.prefix(market, venue, product)
        lane = (route, scope, family, priority, reading_positions())
        key = (lane, operation, identity)
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                job = self._reads.get(key)
                if job is not None:
                    SCHEDULED.labels(operation, "joined").inc()
                    leader = False
                    break
                active = self._active.get(lane, 0)
                if active < self._limit:
                    self._active[lane] = active + 1
                    self._reads[key] = job = Future()
                    leader = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    SCHEDULED.labels(operation, "busy").inc()
                    raise TimeoutError("Public market read admission timeout")
                self._condition.wait(remaining)
        if not leader:
            # A consumer may sort or enrich the returned bars in place.
            return deepcopy(job.result(timeout=max(0, deadline - time.monotonic())))
        try:
            def dispatch():
                SCHEDULED.labels(operation, "dispatched").inc()
                return load()

            if operation == "batch" and priority == Priority.LIVE_DATA and market in {"CNStock", "HKStock", "USStock"}:
                from app.utils.cache import CacheManager
                from app.utils.market_cache import concurrent_equity_batch

                batch = scope_key(market_data.namespace, lane[1], market, route.venue, route.product,
                                  ("positions", identity) if reading_positions() else identity)
                value = concurrent_equity_batch(CacheManager().redis_client, batch, dispatch, deadline)
            else:
                value = dispatch()
            job.set_result(value)
            return value
        except BaseException as exc:
            job.set_exception(exc)
            display_lane = _display_lane.get()
            if display_lane and isinstance(exc, Exception):
                self.display_failure(*display_lane, exc)
            raise
        finally:
            with self._condition:
                del self._reads[key]
                self._active[lane] -= 1
                if not self._active[lane]:
                    del self._active[lane]
                self._condition.notify_all()

    def display(self, market, provider, symbols, load, *, timeout, purpose="display"):
        """Join overlapping sets per symbol, including a batch already at the provider."""
        if not symbols:
            return {}
        priority = current_priority()
        lane = market, provider, priority, purpose
        jobs = {}
        with self._condition:
            pending = self._queued.setdefault(lane, {})
            inflight = self._symbols.setdefault(lane, {})
            start = not inflight
            for symbol in symbols:
                if symbol in inflight:
                    SCHEDULED.labels("display", "joined").inc()
                elif len(inflight) >= self._capacity:
                    SCHEDULED.labels("display", "busy").inc()
                    continue
                else:
                    pending[symbol] = inflight[symbol] = Future()
                jobs[symbol] = inflight[symbol]
            if start and jobs:
                submit_market(self._pool, self._drain, lane, load)
        done, late = wait(jobs.values(), timeout=timeout)
        if late:
            SCHEDULED.labels("display", "late").inc(len(late))
        return {s: dict(f.result()) for s, f in jobs.items() if f in done and f.result()}

    def _drain(self, lane, load):
        market, provider, priority, purpose = lane
        time.sleep(self._window)
        more = True
        while more:
            with self._condition:
                pending = self._queued[lane]
                batch = {s: pending.pop(s) for s in list(pending)[:100]}
            values = None
            token = _display_lane.set((market, provider))
            try:
                with request_priority(priority):
                    values = load(market, provider, sorted(batch), purpose) or {}
            except Exception as exc:
                self.display_failure(market, provider, exc)
                logger.warning("Display batch failed for %s (%s)", market, type(exc).__name__)
                values = {}
            finally:
                _display_lane.reset(token)
                with self._condition:
                    if values is None:
                        # An unexpected exit leaves no worker to serve the rest of this lane.
                        batch.update(pending)
                        pending.clear()
                        values = {}
                    for symbol, future in batch.items():
                        future.set_result(values.get(symbol))
                        del self._symbols[lane][symbol]
                    more = bool(pending)
                    if not more:
                        del self._queued[lane], self._symbols[lane]

    def cooling_down(self, market, provider, *, shared=False):
        from app.utils.cache import CacheManager

        with self._condition:
            if self._cooldown.get((market, provider), 0) > time.monotonic():
                return True
        if shared:
            cache = CacheManager()
            return cache.is_redis and bool(cache.get(f"market-cooldown:{market}:{provider}"))
        return False

    def display_failure(self, market, provider, exc):
        reason = failure_reason(exc)
        if reason in {"rate_limited", "timeout", "access_denied"}:
            from app.utils.cache import CacheManager

            seconds = 5 if reason == "timeout" else 30
            with self._condition:
                self._cooldown[market, provider] = time.monotonic() + seconds
            cache = CacheManager()
            if cache.is_redis:
                cache.set(f"market-cooldown:{market}:{provider}", reason, seconds)
            SCHEDULED.labels("display", "cooldown").inc()


market_scheduler = MarketScheduler()
