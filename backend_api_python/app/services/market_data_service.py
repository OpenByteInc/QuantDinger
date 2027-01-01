"""Provider routing and short-lived public market snapshots. No account access."""

import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import entry_points
from threading import Lock
from typing import Callable, Protocol


class MarketProvider(Protocol):
    def get_ticker(self, symbol: str) -> dict: ...

    def get_kline(self, symbol, timeframe, limit, before_time, after_time) -> list: ...


def timestamp_ms(value):
    try:
        stamp = float(value)
        if not math.isfinite(stamp) or stamp <= 0:
            return 0
        return int(stamp * 1000 if stamp < 1e11 else stamp)
    except (ValueError, TypeError, OverflowError):
        return 0


def scope_key(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def is_usdt_pair(symbol):
    base, _, quote = symbol.partition("/")
    return bool(base) and quote == "USDT" and base.isascii() and base.isalnum() and base == base.upper()


@dataclass(frozen=True)
class FeedRoute:
    market: str
    venue: str = ""
    product: str = ""

    @classmethod
    def of(cls, market, venue="", product=""):
        venue = str(venue or "").strip().lower()
        product = str(product or "").strip().lower()
        if market != "Crypto" and not venue and product == "spot":
            product = ""
        if market == "Crypto" and product in {"futures", "future", "perp", "perpetual"}:
            product = "swap"
        if market == "Crypto" and venue and not product:
            product = "swap"
        return cls(market, venue, product)


@dataclass(frozen=True)
class ProviderBinding:
    name: str
    factory: Callable[[], MarketProvider]


class MarketDataService:
    """Register deployment-wide feeds once at startup. Never use request-supplied factories."""

    def __init__(self):
        self._providers = {}
        self.namespace = ""

    def register(self, route: FeedRoute, name: str, factory: Callable[[], MarketProvider]):
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", name) or name == "native":
            raise ValueError("Invalid provider name")
        if not callable(factory) or route != FeedRoute.of(route.market, route.venue, route.product):
            raise ValueError("Invalid market provider binding")
        if route in self._providers:
            raise ValueError("Duplicate market provider binding")
        self._providers[route] = ProviderBinding(name, factory)
        routes = sorted((r.market, r.venue, r.product, b.name) for r, b in self._providers.items())
        self.namespace = scope_key(routes)[:20]

    @classmethod
    def configured(cls, raw):
        """Load only explicitly selected, installed Python entry points. Configuration contains no secrets."""
        service = cls()
        if not raw.strip():
            return service
        from app.data_sources import DataSourceFactory

        routes = json.loads(raw)
        if not isinstance(routes, list):
            raise ValueError("QD_MARKET_DATA_ROUTES must be an array")
        plugins = list(entry_points(group="quantdinger.market_data"))
        for spec in routes:
            if not isinstance(spec, dict) or set(spec) - {"market", "venue", "product", "provider"}:
                raise ValueError("Invalid market data route")
            name = spec.get("provider")
            market = spec.get("market")
            matches = [plugin for plugin in plugins if plugin.name == name]
            if len(matches) != 1 or market not in (*DataSourceFactory.CANONICAL_MARKETS, "Overview"):
                raise ValueError("A route requires a market and exactly one installed provider")
            if any(not isinstance(spec.get(key, ""), str) for key in ("venue", "product")):
                raise ValueError("Market route venue and product must be strings")
            if market == "Overview" and (spec.get("venue") or spec.get("product")):
                raise ValueError("Overview routes have no venue or product")
            route = FeedRoute.of(market, spec.get("venue"), spec.get("product"))
            if market == "Crypto" and (not route.venue or not spec.get("product", "").strip()
                                       or route.product not in {"spot", "swap"}):
                raise ValueError("Crypto routes require a venue and product")
            service.register(route, name, _plugin_factory(matches[0], route))
        return service

    def resolve(self, market, venue, product, native):
        route = FeedRoute.of(market, venue, product)
        from app.services.market.entitlements import binding as entitlement
        linked = entitlement(market)
        if linked:
            fallback = lambda: self.base_source(route, native)
            if getattr(linked, "provider", "forthright") == "tiger":
                from app.services.market.tiger_feed import TigerFeed
                return TigerFeed(linked, market, fallback)
            from app.services.market.forthright_feed import ForthrightFeed
            return ForthrightFeed(linked, market, fallback)
        return self.base_source(route, native)

    def base_source(self, route, native):
        """Resolve a configured or native feed without applying an account overlay."""
        binding = self._providers.get(route)
        return binding.factory() if binding else native(route)

    def prefix(self, market, venue="", product=""):
        from app.data_sources import DataSourceFactory

        if market != "Overview":
            market = DataSourceFactory.normalize_market(market)
        from app.services.market.entitlements import binding as entitlement
        linked = entitlement(market)
        binding = self._providers.get(FeedRoute.of(market, venue, product))
        return (linked.prefix if linked else "") + (f"feed:{binding.name}:" if binding else "")

    @staticmethod
    def _stream_key(market, venue, product, symbol, instrument):
        if not instrument and market == "Crypto" and is_usdt_pair(symbol):
            if venue == "binance":
                instrument = symbol.replace("/", "")
            elif venue == "okx":
                instrument = symbol.replace("/", "-") + ("-SWAP" if product == "swap" else "")
        return "public-tick:v1:" + scope_key(market, venue, product, symbol, instrument or "")

    def publish_stream(self, market, venue, product, symbol, instrument, quote):
        from app.utils.cache import CacheManager

        if self.prefix(market, venue, product) or not self._fresh(quote):
            return
        key = self._stream_key(market, venue, product, symbol, instrument)
        CacheManager().set_newer_tick(key, quote, ttl=15)

    @staticmethod
    def _fresh(quote):
        if not isinstance(quote, dict) or quote.get("stale"):
            return False
        try:
            price = float(quote["price"])
            now = time.time() * 1000
            return math.isfinite(price) and price > 0 and all(
                0 <= now - int(quote[field]) <= 5000 for field in ("received_at_ms", "event_at_ms")
            )
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

    @staticmethod
    def read_quote(key, *, execution=True):
        from app.utils.cache import CacheManager

        cache = CacheManager()
        if execution and cache.is_redis:
            from app.config.redis_urls import cache_key
            try:
                return json.loads(_fast_reader().get(cache_key(key)) or "null")
            except Exception:
                return None
        return cache.get(key)

    def stream_price(self, market, venue, product, symbol, instrument="", *, execution=False):
        if market != "Crypto" or not venue or not product or self.prefix(market, venue, product):
            return None
        key = self._stream_key(market, venue, product, symbol, instrument)
        value = self.read_quote(key, execution=execution)
        if not self._fresh(value):
            return None
        if execution:
            if value.get("source") != "public_websocket":
                return None
            if time.time() * 1000 - min(int(value["event_at_ms"]), int(value["received_at_ms"])) > 1000:
                return None
        return value

    def execution_stream_price(self, client, symbol, product):
        from app.services.live_trading.binance import BinanceFuturesClient
        from app.services.live_trading.binance_spot import BinanceSpotClient
        from app.services.live_trading.okx import OkxClient

        if is_usdt_pair(symbol):
            endpoint = str(getattr(client, "base_url", "")).rstrip("/")
            native_venue = {
                (BinanceFuturesClient, "https://fapi.binance.com", "swap"): "binance",
                (BinanceSpotClient, "https://api.binance.com", "spot"): "binance",
                (OkxClient, "https://www.okx.com", "swap"): "okx",
                (OkxClient, "https://www.okx.com", "spot"): "okx",
                (OkxClient, "https://openapi.okx.com", "swap"): "okx",
                (OkxClient, "https://openapi.okx.com", "spot"): "okx",
            }.get((type(client), endpoint, product))
            if native_venue and not getattr(client, "simulated_trading", False):
                tick = self.stream_price("Crypto", native_venue, product, symbol, execution=True)
                if tick:
                    return float(tick["price"])
        return 0.0

    def execution_price(self, client, symbol, product, *, venue="", prefer_mark=False):
        """Use a verified native tick or the bound client. Never size from a display provider."""
        from app.services.live_trading.binance import BinanceFuturesClient
        from app.services.live_trading.okx import OkxClient
        from app.services.live_trading.symbols import (
            to_binance_futures_symbol, to_okx_spot_inst_id, to_okx_swap_inst_id,
        )

        if not prefer_mark:
            price = self.execution_stream_price(client, symbol, product)
            if price:
                return price
        started = time.monotonic()
        if prefer_mark and hasattr(client, "get_mark_price"):
            ticker = {"markPrice": client.get_mark_price(symbol=symbol)}
        elif venue == "okx" or isinstance(client, OkxClient):
            inst = to_okx_spot_inst_id(symbol) if product == "spot" else to_okx_swap_inst_id(symbol)
            ticker = client.get_ticker(inst_id=inst)
            if ticker and ticker.get("instId") and ticker["instId"] != inst:
                return 0.0
        elif isinstance(client, BinanceFuturesClient):
            native = to_binance_futures_symbol(symbol)
            status, ticker, _ = client._request("GET", "/fapi/v2/ticker/price", params={"symbol": native})
            if status != 200 or not isinstance(ticker, dict) or ticker.get("symbol", native) != native:
                return 0.0
        elif hasattr(client, "get_ticker"):
            ticker = client.get_ticker(symbol=symbol)
        else:
            return 0.0

        if not isinstance(ticker, dict) or ticker.get("stale"):
            return 0.0
        now = int(time.time() * 1000)
        stamps = [ticker[k] for k in ("event_at_ms", "timestamp", "ts", "time") if ticker.get(k) is not None]
        if not stamps and time.monotonic() - started > 5:
            return 0.0
        if ticker.get("received_at_ms") is not None:
            stamps.append(ticker["received_at_ms"])
        if any(not -1000 <= now - timestamp_ms(stamp) <= 5000 for stamp in stamps):
            return 0.0
        for key in ("last", "lastPr", "lastPx", "lastPrice", "close", "price", "markPrice"):
            try:
                price = float(ticker.get(key) or 0)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(price) and price > 0:
                return price
        return 0.0

    @staticmethod
    def order_book(session, *, loader, exchange_id, market_type, symbol, limit):
        from app.utils.request_guard import guarded_cached

        # Execution depth must always come from the selected venue.
        return guarded_cached(
            "public-book:v1:" + scope_key(exchange_id, market_type, symbol, limit),
            lambda: loader(session, exchange_id=exchange_id, market_type=market_type, symbol=symbol, limit=limit),
            namespace="public_order_book", ttl_sec=1, timeout_sec=8, allow_stale=False,
            max_concurrent=8, cache_if=lambda book: bool(book.get("bids") and book.get("asks")),
        )


@lru_cache(maxsize=1)
def _fast_reader():
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry
    from app.config.redis_urls import cache_redis_url

    return redis.Redis.from_url(
        cache_redis_url(), socket_timeout=0.04, socket_connect_timeout=0.04,
        retry=Retry(NoBackoff(), 0),
    )


def _plugin_factory(plugin, route):
    lock = Lock()
    adapter = None

    def build():
        nonlocal adapter
        with lock:
            if adapter is None:
                candidate = plugin.load()(route)
                methods = ("get_market_overview",) if route.market == "Overview" else ("get_kline", "get_ticker")
                if not all(callable(getattr(candidate, method, None)) for method in methods):
                    raise TypeError("Market data provider must implement " + ", ".join(methods))
                adapter = candidate
        return adapter
    return build


market_data = MarketDataService.configured(os.getenv("QD_MARKET_DATA_ROUTES", ""))
