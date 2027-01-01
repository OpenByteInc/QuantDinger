"""Process-local sharing for public exchange price streams."""

from __future__ import annotations

import math
import os
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Mapping

from app.services.market_price_stream import PriceFeedSnapshot, PublicMarketPriceFeed, RestPrices, SignalTickerFeed
from app.utils.logger import get_logger


logger = get_logger(__name__)
RestFallback = Callable[[], Dict[str, float]]


def _enabled(value: object) -> bool:
    return str(value or "").strip().lower() not in {"0", "false", "no", "off"}


def _normalized_market_type(value: object) -> str:
    market_type = str(value or "spot").strip().lower()
    return "swap" if market_type in {"future", "futures", "perp", "perpetual"} else market_type


def _instrument_identity(instrument: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(instrument.get("api_family") or "").strip().lower(),
        str(instrument.get("instrument_id") or "").strip().upper(),
        str(instrument.get("symbol") or "").strip().upper(),
        str(instrument.get("key") or "").strip(),
    )


def public_feed_key(
    *,
    exchange_id: str,
    market_type: str,
    instruments: Iterable[Mapping[str, Any]],
) -> tuple[str, str, tuple[tuple[str, str, str, str], ...]]:
    """Return an exchange-scoped identity for an exact public subscription set."""
    return (
        str(exchange_id or "").strip().lower(),
        _normalized_market_type(market_type),
        tuple(sorted(_instrument_identity(item) for item in instruments)),
    )


class _RestPool:
    """Bound outstanding REST reads and leave evaluator capacity for unrelated strategies."""

    def __init__(self):
        workers = int(_setting("QD_REST_FALLBACK_WORKERS", 8, 1, 64))
        evaluators = int(_setting("STRATEGY_EVALUATOR_THREADS", 16, 1, 1024))
        self.timeout = _setting("QD_REST_FALLBACK_TIMEOUT_SEC", 1.5, 0, 1.5)
        self.retry = _setting("QD_REST_FALLBACK_RETRY_SEC", 3, 0.1, 60)
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="PriceFallback")
        self._slots = threading.BoundedSemaphore(workers)
        self._waiters = threading.BoundedSemaphore(min(workers, evaluators // 2))

    def submit(self, loader: RestFallback) -> Future | None:
        if not self._slots.acquire(blocking=False):
            return None
        try:
            future = self.executor.submit(copy_context().run, loader)
        except RuntimeError:
            self._slots.release()
            return None
        future.add_done_callback(lambda _: self._slots.release())
        return future

    def wait_timed_out(self, future: Future, deadline: float) -> bool:
        if future.done() or self.timeout == 0 or not self._waiters.acquire(blocking=False):
            return False
        try:
            remaining = max(0.0, deadline - time.monotonic())
            # Leave time for the scheduler to resume the caller on coarse system clocks.
            budget = remaining - min(0.02, remaining * 0.05)
            return bool(wait((future,), timeout=budget).not_done)
        finally:
            self._waiters.release()


def _setting(key: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(key, ""))
    except ValueError:
        return default
    return min(high, max(low, value)) if math.isfinite(value) else default


_rest_pool = _RestPool()


@dataclass
class _FallbackState:
    fallback_lock: threading.Lock = field(default_factory=threading.Lock)
    fallback_prices: Dict[str, float] = field(default_factory=dict)
    fallback_at: float = 0.0
    pending: Future | None = None
    requested_at: float = 0.0
    retry_at: float = 0.0

    def _cached(self) -> RestPrices:
        return RestPrices(dict(self.fallback_prices), self.fallback_at)

    def _collect(self, now: float) -> None:
        # Only called for a completed read, under the per-loader lock.
        future, self.pending = self.pending, None
        try:
            prices = dict(future.result() or {})
        except Exception as exc:
            logger.debug("Market price fallback failed (%s)", type(exc).__name__)
            prices = {}
        if prices:
            self.fallback_prices = prices
            # A slow read must not make an old quote look new at completion.
            self.fallback_at = self.requested_at
        else:
            self.retry_at = now + _rest_pool.retry

    def load_fallback(self, loader: RestFallback, ttl_seconds: float, max_age: float = 10.0) -> RestPrices:
        with self.fallback_lock:
            now = time.monotonic()
            if self.pending is not None:
                if not self.pending.done():
                    return self._cached()
                self._collect(now)
                if now - self.fallback_at <= max_age:
                    return self._cached()
            if now < self.retry_at or (self.fallback_at > 0 and now - self.fallback_at <= ttl_seconds):
                return self._cached()
            future = _rest_pool.submit(loader)
            if future is None:
                return self._cached()
            self.pending = future
            self.requested_at = now

        deadline = now + min(_rest_pool.timeout, max_age)
        timed_out = _rest_pool.wait_timed_out(future, deadline)
        with self.fallback_lock:
            if self.pending is future:
                now = time.monotonic()
                if timed_out:
                    self.retry_at = now + _rest_pool.retry
                if future.done():
                    self._collect(now)
            return self._cached()


@dataclass
class _SharedFeedEntry:
    feed: PublicMarketPriceFeed
    references: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _loaders: weakref.WeakValueDictionary = field(default_factory=weakref.WeakValueDictionary)

    def fallback_for(self, loader):
        # A callback may close over a private client. Only identical callbacks share state.
        with self._lock:
            return self._loaders.setdefault(id(loader), _FallbackState())


class PublicMarketPriceFeedHandle:
    """Reference-counted access to a shared or exclusive public price feed."""

    def __init__(
        self,
        *,
        entry: _SharedFeedEntry,
        rest_fallback: RestFallback,
        release: Callable[[], None],
        fallback_ttl_seconds: float,
        requested_keys: frozenset[str] | None = None,
        extra_streams: tuple[tuple[PublicMarketPriceFeed, frozenset[str]], ...] = (),
    ) -> None:
        self._entry = entry
        self._requested_keys = requested_keys
        self._rest_fallback = rest_fallback
        self._extra_streams = extra_streams
        self._fallback = _FallbackState() if extra_streams else entry.fallback_for(rest_fallback)
        self._release = release
        self._fallback_ttl_seconds = max(0.05, float(fallback_ttl_seconds or 0.0))
        self._released = False
        self._lock = threading.Lock()

    def snapshot(self, *, max_age_seconds: float = 10.0) -> PriceFeedSnapshot:
        return self._entry.feed.snapshot(
            max_age_seconds=max_age_seconds,
            requested_keys=self._requested_keys,
            extra_streams=self._extra_streams,
            rest_fallback=lambda: self._fallback.load_fallback(
                self._rest_fallback,
                min(self._fallback_ttl_seconds, max(0.5, max_age_seconds)),
                max_age=max(0.5, max_age_seconds),
            ),
        )

    def release(self) -> None:
        with self._lock:
            if self._released:
                return
            self._released = True
        self._release()

    def stop(self, timeout: float = 3.0) -> None:
        del timeout
        self.release()


class SharedPublicMarketPriceFeedRegistry:
    """Reuse a matching public feed when it already covers all requested instruments."""

    def __init__(self, feed_class=PublicMarketPriceFeed) -> None:
        self._feed_class = feed_class
        self._entries: dict[
            tuple[str, str, tuple[tuple[str, str, str, str], ...]],
            _SharedFeedEntry,
        ] = {}
        self._lock = threading.Lock()

    def _cover(self, key):
        entry = self._entries.get(key)
        if entry is not None:
            return [(key, entry, None)]
        wanted = set(key[2])
        names = frozenset(item[3] for item in wanted)
        if (not wanted or "" in names or len(names) != len(wanted)
                or key[0] not in PublicMarketPriceFeed.SUPPORTED_EXCHANGES):
            return []
        candidates = []
        for existing, candidate in self._entries.items():
            if existing[:2] != key[:2] or not candidate.feed.supported:
                continue
            overlap = wanted.intersection(existing[2])
            if overlap == wanted:
                return [(existing, candidate, names)]
            if overlap:
                candidates.append((existing, candidate, overlap))

        # Limit the number of locks per snapshot. No partial leases on a miss.
        selected = []
        for existing, candidate, overlap in sorted(candidates, key=lambda row: -len(row[2])):
            take = overlap & wanted
            if take:
                selected.append((existing, candidate, frozenset(item[3] for item in take)))
                wanted -= take
                if not wanted:
                    return selected
                if len(selected) == 4:
                    break
        return []

    def acquire(
        self,
        *,
        exchange_id: str,
        market_type: str,
        instruments: Iterable[Mapping[str, Any]],
        rest_fallback: RestFallback,
        fallback_ttl_seconds: float = 1.0,
    ) -> PublicMarketPriceFeedHandle:
        instrument_list = [dict(item) for item in instruments]
        key = public_feed_key(
            exchange_id=exchange_id,
            market_type=market_type,
            instruments=instrument_list,
        )
        with self._lock:
            leases = self._cover(key)
            if not leases:
                feed = self._feed_class(
                    exchange_id=key[0],
                    market_type=key[1],
                    instruments=instrument_list,
                    rest_fallback=lambda: {},
                )
                entry = _SharedFeedEntry(feed=feed, references=0)
                feed.start()
                self._entries[key] = entry
                leases = [(key, entry, None)]
            for _, entry, _ in leases:
                entry.references += 1

        def release():
            for lease_key, leased, _ in leases:
                self._release(lease_key, leased)

        return PublicMarketPriceFeedHandle(
            entry=leases[0][1],
            rest_fallback=rest_fallback,
            fallback_ttl_seconds=fallback_ttl_seconds,
            release=release,
            requested_keys=leases[0][2],
            extra_streams=tuple((entry.feed, subset) for _, entry, subset in leases[1:]),
        )

    def _release(
        self,
        key: tuple[str, str, tuple[tuple[str, str, str, str], ...]],
        entry: _SharedFeedEntry,
    ) -> None:
        stop_feed = False
        with self._lock:
            current = self._entries.get(key)
            if current is not entry:
                return
            entry.references = max(0, entry.references - 1)
            if entry.references == 0:
                self._entries.pop(key, None)
                stop_feed = True
        if stop_feed:
            entry.feed.stop()

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return {
                "feeds": len(self._entries),
                "references": sum(entry.references for entry in self._entries.values()),
            }

    def reset(self) -> None:
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
        for entry in entries:
            entry.feed.stop()


shared_public_market_price_feed_registry = SharedPublicMarketPriceFeedRegistry()
_signal_feeds = SharedPublicMarketPriceFeedRegistry(SignalTickerFeed)


def acquire_signal_ticker_feed(instruments, rest_fallback):
    """Opt in only homogeneous native pairs with an unambiguous wire symbol."""
    from app.services.market_data_service import is_usdt_pair, market_data
    from app.services.strategy_runtime.live_portfolio import pricing_members

    if (not instruments or len(pricing_members(instruments, {})) != len(instruments)
            or not _enabled(os.getenv("SHARED_PUBLIC_MARKET_FEED_ENABLED", "1"))):
        return None
    venue = instruments[0].get("exchange_id")
    product = instruments[0].get("market_type")
    if venue not in SignalTickerFeed.SUPPORTED_EXCHANGES or product not in {"spot", "swap"}:
        return None
    if market_data.prefix("Crypto", venue, product):
        return None
    normalized = []
    seen = set()
    for item in instruments:
        symbol = str(item.get("symbol") or "")
        if product == "swap":
            symbol = symbol.removesuffix(":USDT")
        if (item.get("market") != "Crypto" or item.get("exchange_id") != venue
                or item.get("market_type") != product or (item.get("api_family") or product) != product
                or not item.get("key") or not is_usdt_pair(symbol) or symbol in seen):
            return None
        native = symbol.replace("/", "") if venue == "binance" else symbol.replace("/", "-")
        if venue == "okx" and product == "swap":
            native += "-SWAP"
        if item.get("instrument_id") and item["instrument_id"] != native:
            return None
        seen.add(symbol)
        normalized.append(dict(item, symbol=symbol, instrument_id=native, api_family=product))
    return _signal_feeds.acquire(
        exchange_id=venue, market_type=product, instruments=normalized,
        rest_fallback=rest_fallback, fallback_ttl_seconds=0.25,
    )


def acquire_public_market_price_feed(
    *,
    exchange_id: str,
    market_type: str,
    instruments: Iterable[Mapping[str, Any]],
    rest_fallback: RestFallback,
) -> PublicMarketPriceFeedHandle:
    instrument_list = [dict(item) for item in instruments]
    fallback_ttl_seconds = max(
        0.05,
        float(os.getenv("SHARED_PUBLIC_MARKET_FALLBACK_TTL_SEC", "1")),
    )
    if _enabled(os.getenv("SHARED_PUBLIC_MARKET_FEED_ENABLED", "1")):
        return shared_public_market_price_feed_registry.acquire(
            exchange_id=exchange_id,
            market_type=market_type,
            instruments=instrument_list,
            rest_fallback=rest_fallback,
            fallback_ttl_seconds=fallback_ttl_seconds,
        )

    feed = PublicMarketPriceFeed(
        exchange_id=exchange_id,
        market_type=market_type,
        instruments=instrument_list,
        rest_fallback=lambda: {},
    )
    entry = _SharedFeedEntry(feed=feed, references=1)
    feed.start()
    return PublicMarketPriceFeedHandle(
        entry=entry,
        rest_fallback=rest_fallback,
        fallback_ttl_seconds=fallback_ttl_seconds,
        release=feed.stop,
    )


__all__ = [
    "PublicMarketPriceFeedHandle",
    "SharedPublicMarketPriceFeedRegistry",
    "acquire_public_market_price_feed",
    "public_feed_key",
    "shared_public_market_price_feed_registry",
]
