"""
港股/H股数据源 — 多层 fallback

有 TWELVE_DATA_API_KEY:
  所有周期 → Twelve Data（主） → 腾讯日/周线 → yfinance → AkShare

无 API Key:
  分钟/小时 → yfinance → AkShare
  日/周线 → 腾讯 fqkline → yfinance → AkShare
"""

from __future__ import annotations

from typing import Dict, List, Any, Optional
import threading
import time

from app.data_sources.base import BaseDataSource
from app.data_sources.tencent import normalize_hk_code, fetch_quote, fetch_quotes, parse_quote_to_ticker, fetch_kline, tencent_kline_rows_to_dicts
from app.data_sources.asia_stock_kline import (
    normalize_chart_timeframe,
    fetch_twelvedata_klines,
    fetch_yfinance_klines,
    fetch_akshare_minute_klines,
    fetch_akshare_weekly_klines,
)
from app.utils.logger import get_logger

logger = get_logger(__name__)


class HKStockDataSource(BaseDataSource):
    """港股/H股数据源（TwelveData + Tencent + yfinance + AkShare）"""

    name = "HKStock/multi-source"
    _tencent_backoff_lock = threading.Lock()
    _tencent_blocked_until = 0.0
    _quote_lock = threading.Lock()
    _quote_cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

    def get_tickers(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        """Reuse short-lived batches without changing provider observation times."""
        codes = {symbol: normalize_hk_code(symbol) for symbol in symbols if symbol}
        with self._quote_lock:
            now = time.monotonic()
            for code, (expires, _) in list(self._quote_cache.items()):
                if expires <= now:
                    del self._quote_cache[code]
            quotes = {code: dict(value[1]) for code, value in self._quote_cache.items()}
            missing = list(dict.fromkeys(code for code in codes.values() if code not in quotes))
            for offset in range(0, len(missing), 100):
                batch = missing[offset:offset + 100]
                try:
                    raw = fetch_quotes(batch)
                except Exception as exc:
                    logger.warning("HK quote batch failed (%s); retrying on next cycle", type(exc).__name__)
                    break
                for code in batch:
                    if not raw.get(code):
                        continue
                    ticker = self._quote_from_parts(code, raw[code])
                    quotes[code] = ticker
                    if ticker.get("last", 0) > 0 and ticker.get("quote_time", 0) > 0:
                        self._quote_cache[code] = (time.monotonic() + 15.0, dict(ticker))
            return {
                symbol: dict(quotes.get(code) or {"last": 0, "symbol": code})
                for symbol, code in codes.items()
            }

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
                if provider == "tencent" and status in {403, 429, 501}:
                    with self._tencent_backoff_lock:
                        type(self)._tencent_blocked_until = time.monotonic() + 60.0
                logger.warning("HK candle provider %s failed for %s (%s); trying fallback",
                               provider, code, type(exc).__name__)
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
