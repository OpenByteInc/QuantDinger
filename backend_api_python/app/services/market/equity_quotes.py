"""Public quote cache and cash-equity policy shared by display consumers."""

import json
import math
import os

from app.data_sources import DataSourceFactory
from app.services.market_data_service import market_data, scope_key
from app.services.market_scheduler import market_scheduler
from app.utils.cache import CacheManager
from app.utils.market_cache import shared_fill

EQUITIES = frozenset({"CNStock", "HKStock", "USStock"})
QUOTE_CACHE_TTL_SEC = int(os.getenv("WATCHLIST_QUOTE_CACHE_TTL_SEC", "5"))
QUOTE_STALE_TTL_SEC = int(os.getenv("WATCHLIST_QUOTE_STALE_TTL_SEC", "600"))
QUOTE_FETCH_TIMEOUT_SEC = float(os.getenv("WATCHLIST_QUOTE_FETCH_TIMEOUT_SEC", "8"))
QUOTE_CACHE_VERSION = os.getenv("WATCHLIST_QUOTE_CACHE_VERSION", "v3").strip() or "v3"


def quote_cache_key(
    market: str,
    symbol: str,
    *,
    exchange_id: str = "",
    market_type: str = "",
    instrument_id: str = "",
    stale: bool = False,
) -> str:
    prefix = "watchlist_quote_stale" if stale else "watchlist_quote"
    provider = market_data.prefix(market, exchange_id, market_type)
    return provider + f"{prefix}:{QUOTE_CACHE_VERSION}:{market}:{exchange_id}:{market_type}:{instrument_id}:{symbol}".upper()


def batch_equity(row):
    return (row.get("market") in EQUITIES and bool(row.get("symbol"))
            and not any(row.get(k) for k in ("exchange_id", "market_type", "instrument_id")))


def _tick_key(market, symbol, purpose):
    return f"tick:{purpose.removesuffix('_refresh')}:" + quote_cache_key(market, symbol)


def _cached(market, symbols, purpose):
    keys = {_tick_key(market, s, purpose): s for s in symbols}
    data = CacheManager().get_many(keys)
    return {keys[k]: v for k, v in data.items()
            if isinstance(v, dict) and v.get("price") and not v.get("stale")}


def cached_display_prices(market, symbols):
    return _cached(market, symbols, "display")


def _fetch(market, provider, symbols, purpose):
    from app.services.kline import KlineService

    if provider != market_data.prefix(market) or market_scheduler.cooling_down(market, provider, shared=True):
        return {}
    cache = CacheManager()
    identity = scope_key("public-equities-v2", provider, market, purpose, symbols)

    # A one-second completion marker also covers partial and empty batches.
    # Peers must not turn a provider outage into retries for every missing row.
    marker = "equity-batch:" + identity
    refresh = purpose.endswith("_refresh")

    def ready():
        complete = cache.get(marker)
        if refresh and complete is None:
            return None
        values = _cached(market, symbols, purpose)
        if complete is not None:
            return {k: v for k, v in values.items() if k in complete}
        return values if len(values) == len(symbols) else None

    with shared_fill(cache.redis_client, identity, ready, timeout=QUOTE_FETCH_TIMEOUT_SEC,
                     path="single_quote_fetch") as shared:
        if shared is not None:
            return shared
        prices = {} if refresh else _cached(market, symbols, purpose)
        missing = [s for s in symbols if s not in prices]
        if not missing:
            return prices
        if purpose.startswith("regular") and provider.startswith(("fd:", "tg:")):
            source = DataSourceFactory._resolve_source(market)
            ticks = market_scheduler.read(
                market, "regular", tuple(missing), lambda: source.get_tickers(missing, regular=True),
            )
        elif purpose.startswith("regular"):
            ticks = market_scheduler.read(
                market, "regular", tuple(missing),
                lambda: DataSourceFactory.get_source(market).get_regular_tickers(missing),
            )
        else:
            ticks = DataSourceFactory.get_tickers(market, missing)
        if provider != market_data.prefix(market):
            return {}
        entries = {}
        for symbol in missing:
            tick = ticks.get(symbol)
            if not isinstance(tick, dict) or tick.get("stale"):
                continue
            last = tick.get("last")
            if isinstance(last, bool) or not isinstance(last, (float, int)) or not 0 < last < math.inf:
                continue
            price = KlineService.price_from_ticker(tick)
            try:
                json.dumps(price, allow_nan=False)
            except (ValueError, TypeError):
                continue
            prices[symbol] = price
            entries[_tick_key(market, symbol, purpose)] = price, QUOTE_CACHE_TTL_SEC
            if purpose.startswith("display"):
                entries[quote_cache_key(market, symbol, stale=True)] = price, QUOTE_STALE_TTL_SEC
        if cache.is_redis:
            entries[marker] = list(prices), 1
        cache.set_many(entries)
        return prices


def display_wait(market, default=2.0):
    if market_data.prefix(market).startswith("fd:"):
        return max(default, 6.0)
    # The shared native CN/HK limiter alone can wait up to 2.5s before dispatch.
    if market in {"CNStock", "HKStock"} and not market_data.prefix(market):
        return 5.0
    return default


def display_equity_prices(market, symbols, *, timeout=None, regular=False, refresh=False):
    """Only ticks can satisfy this request. Stale fallback is a caller decision."""
    if market not in EQUITIES:
        raise ValueError("A cash equity market is required")
    symbols = list(dict.fromkeys(symbols))
    provider = market_data.prefix(market)
    if timeout is None:
        timeout = display_wait(market)
    purpose = "regular" if regular and market == "USStock" and (not provider or provider.startswith(("fd:", "tg:"))) else "display"
    if refresh:
        purpose += "_refresh"
    result = {} if refresh else _cached(market, symbols, purpose)
    missing = [s for s in symbols if s not in result]
    if missing and not market_scheduler.cooling_down(market, provider):
        result.update(market_scheduler.display(
            market, provider, missing, _fetch, timeout=min(timeout, QUOTE_FETCH_TIMEOUT_SEC), purpose=purpose,
        ))
    return result
