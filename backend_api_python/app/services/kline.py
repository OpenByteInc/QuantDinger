"""Market price and candlestick services."""
import time
from typing import Dict, List, Any, Optional

from app.data_sources import DataSourceFactory
from app.utils.cache import CacheManager
from app.utils.logger import get_logger
from app.config import CacheConfig
from app.config.data_sources import CryptoPublicConfig
from app.data_providers.gate_public_market import get_gate_spot_klines
from app.data_providers.bitget_reality_market import get_bitget_reality_klines
from app.services.market.product_catalog import get_catalog_product
from app.services.market_data_service import market_data
from app.services.market_scheduler import market_scheduler
from app.services.market.equity_quotes import EQUITIES, display_equity_prices

logger = get_logger(__name__)


class KlineService:
    """Provide bars and real-time quotes across markets."""
    
    def __init__(self):
        self.cache = CacheManager()
        self.cache_ttl = CacheConfig.KLINE_CACHE_TTL
    
    def get_kline(
        self,
        market: str,
        symbol: str,
        timeframe: str,
        limit: int = 300,
        before_time: Optional[int] = None,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        instrument_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch bars for a symbol and timeframe up to the optional before_time cutoff.

        For a running crypto strategy, pass its exchange_id and its market_type
        (spot or swap) so the bars match the execution venue.
        """
        normalized_market = DataSourceFactory.normalize_market(market or "")
        if normalized_market == "Futures":
            from app.services.market.dated_futures import dated_future_feed, is_dated_future
            if is_dated_future(symbol) and not market_data.prefix(normalized_market).startswith("fd:"):
                try:
                    dated_future_feed(symbol, required=True, allow_default=True)
                except ValueError as exc:
                    raise ValueError('brokerAccounts.forthright.feedMissing') from exc
        ex_key = (exchange_id or "").strip().lower()
        effective_ex_key = ex_key or str(CryptoPublicConfig.DEFAULT_EXCHANGE or "").strip().lower()
        mt_key = (market_type or "").strip().lower()
        prefix = market_data.prefix(normalized_market, ex_key, mt_key)
        if not before_time:
            native_key = (instrument_id or "").strip()
            cache_key = f"kline:{normalized_market}:{ex_key}:{mt_key}:{native_key}:{symbol}:{timeframe}:{limit}"
            latest_key = (
                f"kline:latest:{normalized_market}:{ex_key}:{mt_key}:{native_key}:"
                f"{symbol}:{timeframe}"
            )
            cache_key = prefix + cache_key
            latest_key = prefix + latest_key
            ttl = self.cache_ttl.get(timeframe, 10)
            cached = self.cache.get(cache_key)
            if cached:
                self.cache.set(latest_key, cached[-120:], ttl)
                return cached
        
        klines = None
        catalog_product = None
        if not prefix and normalized_market == "Crypto" and ex_key and mt_key:
            try:
                catalog_product = get_catalog_product(
                    market="Crypto",
                    symbol=symbol,
                    exchange_id=ex_key,
                    market_type=mt_key,
                    instrument_id=str(instrument_id or ""),
                )
            except Exception:
                catalog_product = None
        if catalog_product and str(catalog_product.get("product_type") or "").strip().lower() == "direct_equity":
            underlying = str(catalog_product.get("underlying_symbol") or "").strip().upper()
            underlying_market = str(catalog_product.get("underlying_market") or "").strip()
            if underlying and underlying_market in {"USStock", "HKStock"}:
                klines = DataSourceFactory.get_kline(
                    market=underlying_market,
                    symbol=underlying,
                    timeframe=timeframe,
                    limit=limit,
                    before_time=before_time,
                )
        if not prefix and normalized_market == "Crypto" and effective_ex_key == "bitget" and mt_key in {"", "spot"}:
            try:
                product = catalog_product or get_catalog_product(
                    market="Crypto",
                    symbol=symbol,
                    exchange_id="bitget",
                    market_type="spot",
                    instrument_id=str(instrument_id or ""),
                )
            except Exception:
                product = None
            if product and str(product.get("api_family") or "").strip().lower() == "reality":
                native = str(product.get("instrument_id") or instrument_id or symbol)
                klines = market_scheduler.read(
                    "Crypto", "kline", ("reality", native, timeframe, limit, before_time),
                    lambda: get_bitget_reality_klines(native, timeframe, limit, before_time=before_time),
                    venue="bitget", product="spot",
                )
        if (
            not klines
            and not prefix and normalized_market == "Crypto"
            and effective_ex_key == "gate"
            and mt_key in {"", "spot"}
            and not before_time
        ):
            try:
                klines = market_scheduler.read(
                    "Crypto", "kline", ("gate_spot", symbol, timeframe, limit),
                    lambda: get_gate_spot_klines(symbol, timeframe, limit), venue="gate", product="spot",
                )
            except Exception as exc:
                logger.warning(
                    "Native Gate spot candles unavailable for %s %s; falling back to standard provider: %s",
                    symbol,
                    timeframe,
                    exc,
                )

        if not klines:
            klines = DataSourceFactory.get_kline(
                market=normalized_market,
                symbol=symbol,
                timeframe=timeframe,
                limit=limit,
                before_time=before_time,
                exchange_id=exchange_id,
                market_type=market_type,
            )
        
        if klines and not before_time:
            self.cache.set(cache_key, klines, ttl)
            self.cache.set(latest_key, klines[-120:], ttl)
        
        return klines
    
    def get_latest_price(self, market: str, symbol: str) -> Optional[Dict[str, Any]]:
        """Return the latest one-minute bar or None. Prefer get_realtime_price for quotes."""
        klines = self.get_kline(market, symbol, '1m', 1)
        if klines:
            return klines[-1]
        return None
    
    @staticmethod
    def price_from_ticker(ticker):
        return {
            'price': ticker.get('last', 0),
            'change': ticker.get('change', 0),
            'changePercent': (ticker.get('changePercent') if ticker.get('changePercent') is not None
                              else ticker.get('percentage')),
            'high': ticker.get('high', 0),
            'low': ticker.get('low', 0),
            'open': ticker.get('open', 0),
            'previousClose': ticker.get('previousClose', 0),
            'source': ticker.get('quote_source') or ticker.get('source') or 'ticker',
            'timestamp': ticker.get('quote_time') if ticker.get('quote_time') is not None else ticker.get('timestamp'),
            'received_at_ms': ticker.get('received_at_ms') or int(time.time() * 1000),
            'stale': bool(ticker.get('stale')),
        }

    def get_realtime_price(
        self,
        market: str,
        symbol: str,
        force_refresh: bool = False,
        exchange_id: Optional[str] = None,
        market_type: Optional[str] = None,
        instrument_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Fetch a ticker quote with one-minute and daily bar fallbacks.

        Set force_refresh to bypass the quote cache. The source field identifies
        the provider or fallback interval. An unavailable quote has source 'unknown'.
        """
        ex_key = (exchange_id or "").strip().lower()
        mt_key = (market_type or "").strip().lower()
        native_key = (instrument_id or "").strip()
        normalized_market = DataSourceFactory.normalize_market(market)
        prefix = market_data.prefix(normalized_market, ex_key, mt_key)
        if normalized_market == "Futures" and prefix.startswith("fd:"):
            from app.services.market.dated_futures import expired_contract
            if expired_contract(symbol):
                return {"price": 0, "stale": True, "source": "expired"}
        shared_equity = normalized_market in EQUITIES and not (ex_key or mt_key or native_key or force_refresh)
        cache_key = prefix + f"realtime_price:{market}:{ex_key}:{mt_key}:{native_key}:{symbol}"
        
        if not force_refresh:
            cached = self.cache.get(cache_key)
            if cached and not shared_equity:
                return cached
            if shared_equity:
                tick = display_equity_prices(normalized_market, [symbol]).get(symbol)
                if tick:
                    return tick
                if cached:
                    return cached
        
        result = {
            'price': 0,
            'change': 0,
            'changePercent': 0,
            'high': 0,
            'low': 0,
            'open': 0,
            'previousClose': 0,
            'source': 'unknown'
        }
        
        catalog_product = None
        if not prefix and DataSourceFactory.normalize_market(market or "") == "Crypto" and ex_key and mt_key:
            try:
                catalog_product = get_catalog_product(
                    market="Crypto",
                    symbol=symbol,
                    exchange_id=ex_key,
                    market_type=mt_key,
                    instrument_id=native_key,
                )
            except Exception:
                catalog_product = None
        api_family = str((catalog_product or {}).get("api_family") or "").strip().lower()

        try:
            ticker = None
            if not shared_equity and api_family not in {"reality", "stock"}:
                ticker = DataSourceFactory.get_ticker(
                    market, symbol, exchange_id=exchange_id, market_type=market_type
                )
            if ticker and ticker.get('last', 0) > 0:
                result = self.price_from_ticker(ticker)
                if not result['stale']:
                    self.cache.set(cache_key, result, 5)
                return result
        except Exception as e:
            logger.debug(f"Ticker API failed for {market}:{symbol}, falling back to kline: {e}")
        
        try:
            klines = self.get_kline(
                market,
                symbol,
                '1m',
                2,
                exchange_id=exchange_id,
                market_type=market_type,
                instrument_id=instrument_id,
            )
            if klines and len(klines) > 0:
                latest = klines[-1]
                prev_close = klines[-2]['close'] if len(klines) > 1 else latest.get('open', 0)
                current_price = latest.get('close', 0)
                
                change = round(current_price - prev_close, 4) if prev_close else 0
                change_pct = round(change / prev_close * 100, 2) if prev_close and prev_close > 0 else 0
                
                result = {
                    'price': current_price,
                    'change': change,
                    'changePercent': change_pct,
                    'high': latest.get('high', 0),
                    'low': latest.get('low', 0),
                    'open': latest.get('open', 0),
                    'previousClose': prev_close,
                    'source': 'kline_1m',
                    'timestamp': latest.get('time'),
                    'received_at_ms': int(time.time() * 1000),
                }
                self.cache.set(cache_key, result, 30)
                return result
        except Exception as e:
            logger.debug(f"1m kline failed for {market}:{symbol}, trying daily: {e}")
        
        try:
            klines = self.get_kline(
                market,
                symbol,
                '1D',
                2,
                exchange_id=exchange_id,
                market_type=market_type,
                instrument_id=instrument_id,
            )
            if klines and len(klines) > 0:
                latest = klines[-1]
                prev_close = klines[-2]['close'] if len(klines) > 1 else latest.get('open', 0)
                current_price = latest.get('close', 0)
                
                change = round(current_price - prev_close, 4) if prev_close else 0
                change_pct = round(change / prev_close * 100, 2) if prev_close and prev_close > 0 else 0
                
                result = {
                    'price': current_price,
                    'change': change,
                    'changePercent': change_pct,
                    'high': latest.get('high', 0),
                    'low': latest.get('low', 0),
                    'open': latest.get('open', 0),
                    'previousClose': prev_close,
                    'source': 'kline_1d',
                    'timestamp': latest.get('time'),
                    'received_at_ms': int(time.time() * 1000),
                }
                self.cache.set(cache_key, result, 300)
                return result
        except Exception as e:
            logger.error(f"All price sources failed for {market}:{symbol}: {e}")
        
        return result
