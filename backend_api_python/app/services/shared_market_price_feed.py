"""Process-local sharing for public exchange price streams."""

from __future__ import annotations

import contextvars
import os
import threading
import time
import weakref
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

from app.services.market_price_stream import PriceFeedSnapshot, PublicMarketPriceFeed, RestPrices, SignalTickerFeed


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


_FALLBACK_EXECUTOR_LOCK = threading.Lock()
_FALLBACK_EXECUTOR: Optional[ThreadPoolExecutor] = None


def _read_positive_float_env(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = float(raw)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def _read_positive_int_env(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def _get_fallback_executor() -> ThreadPoolExecutor:
    global _FALLBACK_EXECUTOR
    if _FALLBACK_EXECUTOR is None:
        with _FALLBACK_EXECUTOR_LOCK:
            if _FALLBACK_EXECUTOR is None:
                max_workers = _read_positive_int_env("QD_REST_FALLBACK_MAX_WORKERS", 8)
                _FALLBACK_EXECUTOR = ThreadPoolExecutor(
                    max_workers=max_workers,
                    thread_name_prefix="qd-rest-fallback",
                )
    return _FALLBACK_EXECUTOR


@dataclass
class _FallbackState:
    fallback_lock: threading.Lock = field(default_factory=threading.Lock)
    fallback_prices: Dict[str, float] = field(default_factory=dict)
    fallback_at: float = 0.0
    _inflight_future: Optional[Future] = field(default=None, repr=False)
    _cooldown_until: float = 0.0

    def _reap_inflight_locked(self, retry_seconds: float) -> None:
        fut = self._inflight_future
        if fut is None or not fut.done():
            return
        self._inflight_future = None
        try:
            prices = fut.result()
        except Exception:
            self._cooldown_until = time.monotonic() + retry_seconds
            return
        self.fallback_prices = dict(prices or {})
        self.fallback_at = time.monotonic()
        self._cooldown_until = 0.0

    def load_fallback(self, loader: RestFallback, ttl_seconds: float) -> RestPrices:
        timeout_seconds = _read_positive_float_env("QD_REST_FALLBACK_TIMEOUT_SEC", 1.5)
        retry_seconds = _read_positive_float_env("QD_REST_FALLBACK_RETRY_SEC", 3.0)

        fut: Optional[Future] = None
        with self.fallback_lock:
            self._reap_inflight_locked(retry_seconds)
            now = time.monotonic()
            if self.fallback_at > 0 and now - self.fallback_at <= ttl_seconds:
                return RestPrices(dict(self.fallback_prices), self.fallback_at)
            if self._inflight_future is not None or now < self._cooldown_until:
                return RestPrices(dict(self.fallback_prices), self.fallback_at)
            ctx = contextvars.copy_context()
            try:
                fut = _get_fallback_executor().submit(ctx.run, loader)
            except RuntimeError:
                self._cooldown_until = now + retry_seconds
                return RestPrices(dict(self.fallback_prices), self.fallback_at)
            self._inflight_future = fut

        try:
            prices = fut.result(timeout=timeout_seconds)
        except FuturesTimeoutError:
            with self.fallback_lock:
                self._reap_inflight_locked(retry_seconds)
                if self._inflight_future is fut:
                    self._cooldown_until = time.monotonic() + retry_seconds
                return RestPrices(dict(self.fallback_prices), self.fallback_at)
        except Exception:
            with self.fallback_lock:
                if self._inflight_future is fut:
                    self._inflight_future = None
                    self._cooldown_until = time.monotonic() + retry_seconds
                return RestPrices(dict(self.fallback_prices), self.fallback_at)

        with self.fallback_lock:
            if self._inflight_future is fut:
                self._inflight_future = None
                self.fallback_prices = dict(prices or {})
                self.fallback_at = time.monotonic()
                self._cooldown_until = 0.0
            return RestPrices(dict(self.fallback_prices), self.fallback_at)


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
