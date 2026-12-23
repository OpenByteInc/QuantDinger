"""Choose a price source and keep per-instrument observation times for one run."""

from __future__ import annotations

import math
from typing import Callable

from app.services.shared_market_price_feed import (
    PublicMarketPriceFeedHandle,
    acquire_public_market_price_feed,
    acquire_signal_ticker_feed,
)
from app.services.strategy_runtime.price_freshness import execution_price_age_limit
from app.utils.logger import get_logger

logger = get_logger(__name__)


def acquire_runtime_feed(
    *,
    mode: str,
    venue: str,
    static: bool,
    instruments: list[dict],
    rest_fallback: Callable[[], dict[str, float]],
) -> PublicMarketPriceFeedHandle | None:
    # A subscription captures immutable keys. A changing pool must read its current members.
    if not static or not instruments:
        return None
    if mode == "signal":
        try:
            return acquire_signal_ticker_feed(instruments, rest_fallback)
        except Exception as exc:
            logger.warning("Signal ticker startup failed, using REST (%s)", type(exc).__name__)
            return None
    if mode != "live" or not venue:
        return None
    product = instruments[0].get("market_type") or "spot"
    if any(
        item.get("market") != "Crypto"
        or (item.get("market_type") or "spot") != product
        or (item.get("api_family") or product) != product
        or (item.get("exchange_id") or venue) != venue
        for item in instruments
    ):
        return None
    return acquire_public_market_price_feed(
        exchange_id=venue, market_type=product, instruments=instruments, rest_fallback=rest_fallback,
    )


class RuntimePrices:
    """Retain the latest mark for display and expose only fresh prices to execution."""

    def __init__(self, mode: str):
        self.mode = mode
        self.last: dict[str, float] = {}
        self.seen: dict[str, float] = {}

    def update(self, prices, *, now, max_age, observed_at=None, members=None) -> dict[str, float]:
        if members is not None:
            for key in self.last.keys() - members:
                self.last.pop(key)
                self.seen.pop(key, None)
        for key, value in prices.items():
            if members is not None and key not in members:
                continue
            try:
                price = float(value)
                timestamp = float((observed_at or {}).get(key, now))
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(price) or price <= 0 or not math.isfinite(timestamp):
                continue
            if timestamp > now or timestamp < self.seen.get(key, -math.inf):
                continue
            self.last[key] = price
            self.seen[key] = timestamp
        return {
            key: price for key, price in self.last.items()
            if now - self.seen[key] <= execution_price_age_limit(key, max_age, self.mode)
        }
