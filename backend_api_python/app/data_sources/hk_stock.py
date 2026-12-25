"""Hong Kong equities with provider fallback by interval.

Prefer Twelve Data when configured. Daily and weekly requests can use
Tencent fqkline before falling back to yfinance and AkShare.
"""

from __future__ import annotations

from typing import Dict, List, Any, Optional
import threading
import time

from app.data_sources.base import BaseDataSource
from app.data_sources.tencent import (
    HK_KLINE_COOLDOWN_STATUSES, QUOTE_BATCH_SIZE, quote_batch_wait_seconds, normalize_hk_code, fetch_quote, fetch_quotes,
    parse_quote_to_ticker, fetch_kline, tencent_kline_rows_to_dicts,
)
from app.data_sources.asia_stock_kline import (
    normalize_chart_timeframe,
    fetch_twelvedata_klines,
    fetch_yfinance_klines,
    fetch_akshare_minute_klines,
    fetch_akshare_weekly_klines,
)
from app.utils.logger import get_logger
from app.utils.request_priority import reading_positions

logger = get_logger(__name__)


class HKStockDataSource(BaseDataSource):
    """Fetch quotes and bars for Hong Kong equities."""

    name = "HKStock/multi-source"
    batch_wait_seconds = staticmethod(quote_batch_wait_seconds)
    _tencent_backoff_lock = threading.Lock()
    _tencent_blocked_until = 0.0
    _quote_lock = threading.Lock()
    _held_lock = threading.Lock()
    _held_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}
    _cache_lock = threading.Lock()
    _quote_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

    @classmethod
    def _cached_quotes(cls, codes, cache):
        with cls._cache_lock:
            now = time.monotonic()
            return {
                code: cached[1] for code in codes
                if (cached := cache.get(code)) and cached[0] > now
            }

    def get_tickers(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Reuse short-lived batches without changing provider observation times."""
        codes = {symbol: normalize_hk_code(symbol) for symbol in symbols if symbol}
        requested = dict.fromkeys(codes.values())
        cache = self._held_cache if reading_positions() else self._quote_cache
        quotes = self._cached_quotes(requested, cache)
        if len(quotes) < len(requested):
            quotes = self._fill_quotes(requested, cache)
        return {
            symbol: dict(quotes.get(code) or {"last": 0, "symbol": code})
            for symbol, code in codes.items()
        }

    def _fill_quotes(self, requested, cache):
        # Serialize misses only. A long universe scan must not block already priced symbols.
        with (self._held_lock if reading_positions() else self._quote_lock):
            quotes = self._cached_quotes(requested, cache)
            missing = [code for code in requested if code not in quotes]
            absent = []
            for offset in range(0, len(missing), QUOTE_BATCH_SIZE):
                batch = missing[offset:offset + QUOTE_BATCH_SIZE]
                try:
                    raw = fetch_quotes(batch)
                except Exception as exc:
                    logger.warning("HK quote batch failed (%s); retrying on next cycle", type(exc).__name__)
                    break
                fresh = {}
                for code in batch:
                    if not raw.get(code):
                        if raw:
                            absent.append(code)
                        continue
                    ticker = self._quote_from_parts(code, raw[code])
                    quotes[code] = ticker
                    if ticker.get("last", 0) > 0 and ticker.get("quote_time", 0) > 0:
                        fresh[code] = (time.monotonic() + 15.0, ticker)
                with self._cache_lock:
                    cache.update(fresh)
            with self._cache_lock:
                now = time.monotonic()
                for code, (expires, _) in list(cache.items()):
                    if expires <= now:
                        del cache[code]
                # Debounce missing rows only after a partial success, never an exception or unknown timestamp.
                for code in absent:
                    cache[code] = (now + 2.0, {})
            return quotes

    def get_ticker(self, symbol: str) -> Dict[str, Any]:
        code = normalize_hk_code(symbol)
        parts = fetch_quote(code)
        if not parts:
            return {"last": 0, "symbol": code}
        return self._quote_from_parts(code, parts)

    @staticmethod
    def _quote_from_parts(code: str, parts: List[str]) -> Dict[str, Any]:
        t = parse_quote_to_ticker(parts)
        return {
            "last": t.get("last", 0),
            "quote_time": t.get("quote_time", 0),
            "quote_source": "tencent:quote",
            "change": t.get("change", 0),
            "changePercent": t.get("changePercent", 0),
            "high": t.get("high", 0),
            "low": t.get("low", 0),
            "open": t.get("open", 0),
            "previousClose": t.get("previousClose", 0),
            "name": t.get("name", ""),
            "symbol": code,
        }

    def get_kline(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        before_time: Optional[int] = None,
        after_time: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        code = normalize_hk_code(symbol)
        tf = normalize_chart_timeframe(timeframe)
        lim = max(int(limit or 300), 1)
        failures = []

        def attempt(provider, fetch, **kwargs):
            if provider == "tencent":
                with self._tencent_backoff_lock:
                    if time.monotonic() < self._tencent_blocked_until:
                        return []
            try:
                return fetch(**kwargs)
            except Exception as exc:
                failures.append(exc)
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if provider == "tencent" and status in HK_KLINE_COOLDOWN_STATUSES:
                    with self._tencent_backoff_lock:
                        type(self)._tencent_blocked_until = time.monotonic() + 60.0
                detail = type(exc).__name__
                if provider == "tencent" and isinstance(status, int):
                    detail += f" HTTP {status}"
                logger.warning("HK candle provider %s failed for %s (%s); trying fallback", provider, code, detail)
                return []

        # Tier 1: Twelve Data (paid, most reliable)
        rows = attempt("twelvedata", fetch_twelvedata_klines,
            is_hk=True, tencent_code=code, timeframe=tf, limit=lim, before_time=before_time
        )
        if rows:
            return self.filter_and_limit(
                rows,
                limit=lim,
                before_time=before_time,
                after_time=after_time,
                truncate=(after_time is None),
            )

        # Tier 2: Tencent for daily/weekly (fast, free)
        if tf in ("1D", "1W"):
            tf_map = {"1D": "day", "1W": "week"}
            period = tf_map.get(tf, "day")
            raw_rows = attempt("tencent", fetch_kline, code=code, period=period, count=lim, adj="qfq")
            out = tencent_kline_rows_to_dicts(raw_rows)
            if out:
                return self.filter_and_limit(
                    out,
                    limit=lim,
                    before_time=before_time,
                    after_time=after_time,
                    truncate=(after_time is None),
                )

        # Tier 3: yfinance (works when Yahoo not rate-limited)
        rows = attempt("yahoo", fetch_yfinance_klines,
            is_hk=True,
            tencent_code=code,
            timeframe=tf,
            limit=lim,
            before_time=before_time,
            after_time=after_time,
        )
        if rows:
            return self.filter_and_limit(
                rows,
                limit=lim,
                before_time=before_time,
                after_time=after_time,
                truncate=(after_time is None),
            )

        # Tier 4: AkShare (fragile overseas, last resort)
        if tf in ("1m", "5m", "15m", "30m", "1H", "4H"):
            rows = attempt("akshare", fetch_akshare_minute_klines,
                is_hk=True,
                tencent_code=code,
                timeframe=tf,
                limit=lim,
                before_time=before_time,
                after_time=after_time,
            )
        elif tf == "1W":
            rows = attempt("akshare", fetch_akshare_weekly_klines,
                is_hk=True, tencent_code=code, limit=lim, before_time=before_time
            )
        else:
            rows = []

        if not rows and failures:
            raise failures[-1]

        return self.filter_and_limit(
            rows,
            limit=lim,
            before_time=before_time,
            after_time=after_time,
            truncate=(after_time is None),
        )
