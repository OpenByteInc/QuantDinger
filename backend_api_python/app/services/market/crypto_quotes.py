"""Public, venue-specific display quotes. Account values never enter this cache."""

import json

from app.data_sources import DataSourceFactory
from app.services.kline import KlineService
from app.services.market.equity_quotes import (
    QUOTE_CACHE_TTL_SEC, QUOTE_FETCH_TIMEOUT_SEC, QUOTE_STALE_TTL_SEC, quote_cache_key,
)
from app.services.market_context import default_crypto_exchange_id, normalize_exchange_id
from app.services.market_data_service import market_data, scope_key
from app.services.market_scheduler import market_scheduler
from app.utils.cache import CacheManager
from app.utils.market_cache import shared_fill


def display_crypto_prices(symbols, venue="", product="spot", *, timeout=3):
    """Join overlapping batches without crossing spot, swap or exchange boundaries."""
    venue = normalize_exchange_id(venue) or default_crypto_exchange_id()
    symbols = list(dict.fromkeys(symbols))
    if not symbols or product not in ("spot", "swap"):
        return {}
    route = dict(exchange_id=venue, market_type=product)
    provider = market_data.prefix("Crypto", venue, product)
    lane = scope_key("crypto-display", provider, venue, product)
    cache = CacheManager()

    def read(batch):
        keys = {quote_cache_key("Crypto", s, **route): s for s in batch}
        return {keys[k]: v for k, v in cache.get_many(keys).items()
                if isinstance(v, dict) and v.get("price") and not v.get("stale")}

    def load(market, provider_key, batch, purpose):
        if market_scheduler.cooling_down(market, provider_key, shared=True):
            return {}
        identity = scope_key("public-crypto-v1", provider_key, batch)
        marker = "crypto-batch:" + identity

        def ready():
            values = read(batch)
            return values if len(values) == len(batch) or cache.get(marker) else None

        with shared_fill(cache.redis_client, identity, ready, timeout=QUOTE_FETCH_TIMEOUT_SEC,
                         path="single_quote_fetch") as shared:
            if shared is not None:
                return shared
            values = read(batch)
            missing = [s for s in batch if s not in values]
            if not missing or provider != market_data.prefix(market, venue, product):
                return values
            ticks = DataSourceFactory.get_tickers(market, missing, **route)
            if provider != market_data.prefix(market, venue, product):
                return {}
            entries = {}
            for symbol in missing:
                tick = ticks.get(symbol)
                if not isinstance(tick, dict) or tick.get("stale"):
                    continue
                last = tick.get("last")
                if type(last) not in (float, int) or not 0 < last < float("inf"):
                    continue
                price = KlineService.price_from_ticker(tick)
                try:
                    json.dumps(price, allow_nan=False)
                except (ValueError, TypeError):
                    continue
                values[symbol] = price
                entries[quote_cache_key(market, symbol, **route)] = price, QUOTE_CACHE_TTL_SEC
                entries[quote_cache_key(market, symbol, stale=True, **route)] = price, QUOTE_STALE_TTL_SEC
            entries[marker] = True, 1
            cache.set_many(entries)
            return values

    result = read(symbols)
    missing = [s for s in symbols if s not in result]
    if missing and not market_scheduler.cooling_down("Crypto", lane):
        result.update(market_scheduler.display("Crypto", lane, missing, load, timeout=timeout))
    return result
