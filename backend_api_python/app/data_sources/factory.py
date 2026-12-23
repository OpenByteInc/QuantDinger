"""Select a market data adapter for the requested market."""
import os
import threading
import time
from typing import Dict, List, Any, Optional

from app.data_sources.base import BaseDataSource, filter_closed_klines
from app.observability.market import market_read
from app.services.market_scheduler import market_scheduler
from app.data_sources.errors import (
    MarketDataFailure,
    MarketDataUnavailableError,
    UnsupportedMarketError,
    classify_market_data_failure,
)
from app.utils.logger import get_logger
from app.utils.request_priority import Priority, current_priority
from app.utils.resource_guard import (
    ResourceExhaustedError,
    assert_fd_available,
    is_fd_exhaustion,
    mark_fd_exhausted,
)

logger = get_logger(__name__)


def _env_positive_int(key: str, default: int) -> int:
    try:
        value = int(os.getenv(key, str(default)))
        return value if value > 0 else default
    except Exception:
        return default

_MARKET_ALIASES: Dict[str, str] = {
    "crypto": "Crypto",
    "cryptocurrency": "Crypto",
    "forex": "Forex",
    "fx": "Forex",
    "usstock": "USStock",
    "us_stocks": "USStock",
    "usstocks": "USStock",
    "us_stock": "USStock",
    "stock": "USStock",
    "stocks": "USStock",
    "equity": "USStock",
    "equities": "USStock",
    "alpaca": "USStock",
    "ibkr": "USStock",
    "cnstock": "CNStock",
    "cn_stock": "CNStock",
    "ashare": "CNStock",
    "a_share": "CNStock",
    "astock": "CNStock",
    "a_stock": "CNStock",
    "cn": "CNStock",
    "china": "CNStock",
    "chinastock": "CNStock",
    "hkstock": "HKStock",
    "hk_stock": "HKStock",
    "hshare": "HKStock",
    "h_share": "HKStock",
    "hkshare": "HKStock",
    "hk_share": "HKStock",
    "hk": "HKStock",
    "hongkong": "HKStock",
    "futures": "Futures",
    "moex": "MOEX",
    "rustock": "MOEX",
    "rustocks": "MOEX",
    "russianstock": "MOEX",
    "russia": "MOEX",
}


class DataSourceFactory:
    """Route bar and quote requests by the explicit market supplied by the caller.

    Never infer the market from the symbol. Different markets can share a ticker.
    """
    
    _sources: Dict[str, BaseDataSource] = {}
    _noise_lock = threading.Lock()
    _noise_seen: Dict[str, tuple[float, int]] = {}
    _noise_interval_sec = _env_positive_int("LOG_DEDUPE_INTERVAL_SEC", 60)
    
    # Markets that pass through normalize_market unchanged.
    CANONICAL_MARKETS = ("Crypto", "Forex", "Futures", "USStock", "CNStock", "HKStock", "MOEX")

    @classmethod
    def _log_limited(cls, level: str, key: str, message: str, *args: Any) -> None:
        """Log noisy market-data failures at most once per key per interval."""
        now = time.monotonic()
        with cls._noise_lock:
            last, suppressed = cls._noise_seen.get(key, (0.0, 0))
            if last > 0 and now - last < cls._noise_interval_sec:
                cls._noise_seen[key] = (last, suppressed + 1)
                return
            cls._noise_seen[key] = (now, 0)

        if suppressed:
            message = f"{message} (suppressed {suppressed} duplicate log(s))"
        log_fn = getattr(logger, level, logger.warning)
        log_fn(message, *args)

    @staticmethod
    def _close_request_source(source: Optional[BaseDataSource]) -> None:
        if source is None or not getattr(source, "close_after_request", False):
            return
        try:
            source.close()
        except Exception as exc:
            logger.debug("Request-scoped data source close failed: %s", exc)

    @classmethod
    def normalize_market(cls, market: str) -> str:
        """
        Normalize a market category string.

        IMPORTANT: empty / unknown input used to silently degrade to "Crypto",
        which made stock symbols like TSLA quietly route to a crypto provider. We
        keep that fallback for backward compatibility (some callers still rely
        on it) but emit a loud WARNING so the misroute is no longer invisible.
        Always pass a real market category from the caller.
        """
        if not market:
            logger.warning(
                "DataSourceFactory.normalize_market(): empty market category — "
                "falling back to 'Crypto'. Caller MUST supply an explicit market "
                "(USStock / Forex / Futures / Crypto / CNStock / HKStock / MOEX). "
                "This fallback is deprecated and will become a hard error.",
                stack_info=False,
            )
            return "Crypto"
        raw = str(market).strip()
        if raw in cls.CANONICAL_MARKETS:
            return raw
        key = raw.lower().replace(" ", "").replace("-", "_")
        if key == "futu":
            raise UnsupportedMarketError(
                "futu is a broker, not a market; specify HKStock or USStock"
            )
        if key in _MARKET_ALIASES:
            return _MARKET_ALIASES[key]
        cls._log_limited(
            "warning",
            f"unknown-market:{raw}",
            "DataSourceFactory.normalize_market(): unknown market %r; "
            "passing through as-is; downstream get_source() will likely fail.",
            raw,
        )
        return raw

    @classmethod
    def get_source(cls, market: str) -> BaseDataSource:
        """Return the adapter registered for the requested market."""
        market = cls.normalize_market(market or "")
        if market not in cls._sources:
            cls._sources[market] = cls._create_source(market)
        return cls._sources[market]

    @classmethod
    def get_data_source(cls, name: str) -> BaseDataSource:
        """
        Backward compatible alias used by older code paths.

        Some modules historically called `get_data_source("binance")` to fetch a crypto data source.
        In the localized Python backend we primarily use `get_source("Crypto")`.
        """
        key = (name or "").strip().lower()
        if key in ("crypto", "binance", "okx", "bybit", "bitget", "gate", "htx", "huobi"):
            return cls.get_source("Crypto")
        if key in ("futures",):
            return cls.get_source("Futures")
        if key in ("forex", "fx"):
            return cls.get_source("Forex")
        if key in ("usstock", "us_stocks", "stock", "stocks", "ibkr", "alpaca"):
            return cls.get_source("USStock")
        if key == "futu":
            raise UnsupportedMarketError(
                "futu is a broker, not a market; specify HKStock or USStock"
            )
        if key in ("hkstock", "hk_stock"):
            return cls.get_source("HKStock")
        # Unknown alias — log and default to Crypto (legacy behavior). Callers
        # should migrate to the explicit `get_source(market)` API.
        logger.warning(
            "DataSourceFactory.get_data_source(%r): unknown alias — falling back "
            "to Crypto. Migrate caller to get_source(market) with an explicit "
            "market category.",
            name,
        )
        return cls.get_source("Crypto")
    
    @classmethod
    def _create_source(cls, market: str) -> BaseDataSource:
        """Create an adapter for a supported market."""
        if market == 'Crypto':
            from app.data_sources.crypto import CryptoDataSource
            return CryptoDataSource()
        elif market == 'CNStock':
            from app.data_sources.cn_stock import CNStockDataSource
            return CNStockDataSource()
        elif market == 'HKStock':
            from app.data_sources.hk_stock import HKStockDataSource
            return HKStockDataSource()
        elif market == 'USStock':
            from app.data_sources.us_stock import USStockDataSource
            return USStockDataSource()
        elif market == 'Forex':
            from app.data_sources.forex import ForexDataSource
            return ForexDataSource()
        elif market == 'Futures':
            from app.data_sources.futures import FuturesDataSource
            return FuturesDataSource()
        elif market == 'MOEX':
            from app.data_sources.moex import MOEXDataSource
            return MOEXDataSource()
        else:
            raise UnsupportedMarketError(market)
    
    @classmethod
    def get_kline(
        cls,
        market: str,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        closed_only: bool = False,
        exchange_config: Optional[Dict[str, Any]] = None,
        allow_futu_fallback: bool = True,
        strict_data_source: bool = False,
    ) -> List[Dict[str, Any]]:
        """Return bars for a symbol and timeframe, up to the requested limit.

        The before_time cutoff is exclusive. The optional after_time lower bound
        is inclusive and expressed in Unix seconds. For crypto strategies, pass
        the bound exchange_id and the spot or swap market_type.
        """
        rows, _failure = cls.get_kline_with_diagnostics(
            market=market,
            symbol=symbol,
            timeframe=timeframe,
            limit=limit,
            before_time=before_time,
            after_time=after_time,
            exchange_id=exchange_id,
            market_type=market_type,
            closed_only=closed_only,
            exchange_config=exchange_config,
            allow_futu_fallback=allow_futu_fallback,
            strict_data_source=strict_data_source,
        )
        return rows

    @classmethod
    def get_kline_with_diagnostics(
        cls,
        *,
        market: str,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        closed_only: bool = False,
        exchange_config: Optional[Dict[str, Any]] = None,
        allow_futu_fallback: bool = True,
        strict_data_source: bool = False,
    ) -> tuple[List[Dict[str, Any]], Optional[MarketDataFailure]]:
        """Fetch K-lines and retain a structured provider failure when rows are empty."""
        m = cls.normalize_market(market or "")
        source = None
        try:
            assert_fd_available(f"market-data kline {m}:{symbol}")
            source = cls._resolve_source(
                m,
                exchange_id=exchange_id,
                market_type=market_type,
                exchange_config=exchange_config,
                allow_futu_fallback=allow_futu_fallback,
            )
            from app.data_sources.crypto import CryptoDataSource
            candle_options = {"closed_only": True} if closed_only and isinstance(source, CryptoDataSource) else {}

            def fetch():
                rows = market_read(
                    exchange_id or m, "kline",
                    lambda: source.get_kline(symbol, timeframe, limit, before_time, after_time, **candle_options),
                )
                diagnostic = getattr(source, "get_last_failure", None)
                return rows, diagnostic() if not rows and callable(diagnostic) else None

            klines, failure = market_scheduler.read(
                m, "kline", (symbol, timeframe, limit, before_time, after_time, closed_only), fetch,
                venue=exchange_id, product=market_type,
            )

            if closed_only:
                if m in {"USStock", "HKStock"}:
                    from app.services.market_schedule import filter_closed_equity_klines
                    klines = filter_closed_equity_klines(klines, timeframe, m)
                else:
                    klines = filter_closed_klines(klines, timeframe)

            klines.sort(key=lambda x: x['time'])
            if not klines:
                if failure is None:
                    failure = classify_market_data_failure(
                        "Exchange returned no K-line rows",
                        exchange_id=exchange_id or getattr(getattr(source, "exchange", None), "id", ""),
                        market_type=market_type or "",
                        symbol=symbol,
                        timeframe=timeframe,
                    )
            return klines, failure
        except ResourceExhaustedError as e:
            if strict_data_source:
                raise
            cls._log_limited(
                "error",
                f"fd-cooldown:kline:{m}:{symbol}",
                "Skipped K-lines %s:%s because resource guard is active: %s",
                market,
                symbol,
                str(e),
            )
            return [], classify_market_data_failure(
                e,
                exchange_id=exchange_id or "",
                market_type=market_type or "",
                symbol=symbol,
                timeframe=timeframe,
            )
        except Exception as e:
            if is_fd_exhaustion(e):
                mark_fd_exhausted(e)
            if strict_data_source:
                raise
            cls._log_limited(
                "error",
                f"kline:{m}:{symbol}:{type(e).__name__}:{str(e)[:160]}",
                "Failed to fetch K-lines %s:%s (normalized=%s) - %s",
                market,
                symbol,
                m,
                str(e),
            )
            return [], classify_market_data_failure(
                e,
                exchange_id=exchange_id or "",
                market_type=market_type or "",
                symbol=symbol,
                timeframe=timeframe,
            )
        finally:
            cls._close_request_source(source)
    
    @classmethod
    def _resolve_source(
        cls,
        market: str,
        *,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        exchange_config: Optional[Dict[str, Any]] = None,
        allow_futu_fallback: bool = True,
    ) -> BaseDataSource:
        """Pick data source; crypto/Futu live strategies may scope to execution venue."""
        from app.services.market_data_service import market_data

        ex = (exchange_id or "").strip().lower()
        if ex == "futu" and market in ("HKStock", "USStock"):
            from app.data_sources.futu import FutuDataSource, FutuDataSourceError

            futu_source = FutuDataSource.for_exchange_config(exchange_config or {}, market=market)
            if not allow_futu_fallback:
                return futu_source

            class _FutuWithFallback(BaseDataSource):
                name = f"Futu+fallback/{market}"
                close_after_request = True

                def close(self) -> None:
                    futu_source.close()

                def get_ticker(self, symbol: str) -> Dict[str, Any]:
                    try:
                        return futu_source.get_ticker(symbol)
                    except FutuDataSourceError as exc:
                        logger.warning(
                            "Futu ticker unavailable (%s); falling back to %s public source",
                            exc,
                            market,
                        )
                        ticker = cls.get_source(market).get_ticker(symbol)
                        if isinstance(ticker, dict):
                            ticker = dict(ticker)
                            ticker["source"] = f"fallback:{market}"
                            ticker["futu_error"] = str(exc)
                        return ticker

                def get_kline(
                    self,
                    symbol: str,
                    timeframe: str,
                    limit: int,
                    before_time: Optional[int] = None,
                    after_time: Optional[int] = None,
                ) -> List[Dict[str, Any]]:
                    try:
                        return futu_source.get_kline(symbol, timeframe, limit, before_time, after_time)
                    except FutuDataSourceError as exc:
                        logger.warning(
                            "Futu kline unavailable (%s); falling back to %s public source for %s",
                            exc,
                            market,
                            symbol,
                        )
                        rows = cls.get_source(market).get_kline(
                            symbol, timeframe, limit, before_time, after_time
                        )
                        for row in rows:
                            if isinstance(row, dict):
                                row.setdefault("source", f"fallback:{market}")
                        return rows

            return _FutuWithFallback()

        return market_data.resolve(market, exchange_id, market_type, cls._native_source)

    @classmethod
    def _native_source(cls, route):
        market, ex, mt = route.market, route.venue, route.product
        if market == "Crypto" and ex:
            from app.data_sources.crypto import CryptoDataSource

            return CryptoDataSource.for_exchange(ex, mt or "swap")
        if market == "Crypto" and mt == "swap":
            from app.data_sources.crypto import CryptoDataSource

            return CryptoDataSource.for_public_market("swap")
        return cls.get_source(market)

    @classmethod
    def get_ticker(
        cls,
        market: str,
        symbol: str,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        exchange_config: Optional[Dict[str, Any]] = None,
        allow_futu_fallback: bool = True,
        strict_data_source: bool = False,
    ) -> Dict[str, Any]:
        """Return the latest price, absolute change and percentage change.

        For crypto strategies, pass the bound exchange_id and the spot or swap
        market_type to keep quotes consistent with execution.
        """
        m = cls.normalize_market(market or "")
        try:
            assert_fd_available(f"market-data ticker {m}:{symbol}")
            source = cls._resolve_source(
                m,
                exchange_id=exchange_id,
                market_type=market_type,
                exchange_config=exchange_config,
                allow_futu_fallback=allow_futu_fallback,
            )
            try:
                return cls._scheduled_ticker(m, symbol, source, exchange_id, market_type)
            finally:
                cls._close_request_source(source)
        except ResourceExhaustedError as e:
            if strict_data_source:
                raise
            cls._log_limited(
                "error",
                f"fd-cooldown:ticker:{m}:{symbol}",
                "Skipped ticker %s:%s because resource guard is active: %s",
                market,
                symbol,
                str(e),
            )
            return {'last': 0, 'symbol': symbol}

        except NotImplementedError:
            if strict_data_source:
                raise
            cls._log_limited(
                "warning",
                f"ticker-not-implemented:{m}",
                "get_ticker not implemented for market: %s",
                market,
            )
            return {'last': 0, 'symbol': symbol}
        except Exception as e:
            if is_fd_exhaustion(e):
                mark_fd_exhausted(e)
            if strict_data_source:
                raise
            cls._log_limited(
                "error",
                f"ticker:{m}:{symbol}:{type(e).__name__}:{str(e)[:160]}",
                "Failed to fetch ticker %s:%s - %s",
                market,
                symbol,
                str(e),
            )
            return {'last': 0, 'symbol': symbol}

    @staticmethod
    def _scheduled_ticker(market, symbol, source, venue, product):
        return market_scheduler.read(
            market, "ticker", symbol,
            lambda: market_read(venue or market, "ticker", lambda: source.get_ticker(symbol)),
            venue=venue, product=product,
        )

    @classmethod
    def get_tickers(
        cls,
        market: str,
        symbols: List[str],
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        *,
        prices_only: bool = False,
    ) -> Dict[str, Dict[str, Any]]:
        """Fetch a quote batch through the market's shared coordinator."""
        normalized_symbols = list(dict.fromkeys(
            str(symbol or "").strip()
            for symbol in symbols
            if str(symbol or "").strip()
        ))
        if not normalized_symbols:
            return {}
        m = cls.normalize_market(market or "")
        try:
            assert_fd_available(f"market-data batch {m}")
            source = cls._resolve_source(m, exchange_id=exchange_id, market_type=market_type)
            batch_fetch = getattr(source, "get_tickers", None)
            if callable(batch_fetch):
                try:
                    from app.data_sources.crypto import CryptoDataSource

                    lean = prices_only and isinstance(source, CryptoDataSource)
                    identity = tuple(sorted(normalized_symbols))
                    if lean:
                        identity = ("prices_only", identity)
                    timeout = 15.0
                    budget = getattr(type(source), "batch_wait_seconds", None)
                    if current_priority() == Priority.LIVE_DATA and callable(budget):
                        timeout = min(30.0, max(timeout, budget(len(normalized_symbols))))
                    return market_scheduler.read(
                        m, "batch", identity,
                        lambda: market_read(
                            exchange_id or m, "batch", lambda: dict(batch_fetch(
                                normalized_symbols, **({"prices_only": True} if lean else {})
                            ) or {}),
                            expected=len(normalized_symbols),
                        ),
                        venue=exchange_id, product=market_type, timeout=timeout,
                    )
                except NotImplementedError:
                    pass
        except Exception as exc:
            # A failed batch must not become one retry per symbol.
            cls._report_batch_error(m, exc)
            return {}

        quotes = {}
        for symbol in normalized_symbols:
            try:
                assert_fd_available(f"market-data ticker {m}:{symbol}")
                quotes[symbol] = cls._scheduled_ticker(m, symbol, source, exchange_id, market_type)
            except Exception as exc:
                if cls._report_batch_error(m, exc):
                    break
                quotes[symbol] = {"last": 0, "symbol": symbol}
        return quotes

    @classmethod
    def _report_batch_error(cls, market: str, exc: Exception) -> bool:
        """Return whether the source is unavailable for the remaining symbols."""
        failure = exc.failure if isinstance(exc, MarketDataUnavailableError) else classify_market_data_failure(exc)
        exhausted = is_fd_exhaustion(exc)
        if exhausted:
            mark_fd_exhausted(exc)
        cls._log_limited(
            "warning", f"ticker-batch:{market}:{failure.code}:{type(exc).__name__}",
            "Quote fetch failed for %s: %s (%s)", market, failure.code, type(exc).__name__,
        )
        return (
            exhausted or isinstance(exc, (ResourceExhaustedError, TimeoutError, ConnectionError, NotImplementedError))
            or failure.code in {"exchange_unavailable", "proxy_failure", "rate_limited", "region_restricted"}
        )
