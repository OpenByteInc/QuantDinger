"""A-share data with provider fallback by interval.

Prefer Twelve Data when configured. Daily and weekly requests can use
Tencent fqkline before falling back to yfinance and AkShare.
"""

from __future__ import annotations

import re
from typing import Dict, List, Any, Optional

from app.data_sources.base import BaseDataSource
from app.data_sources.tencent import (
    QUOTE_BATCH_SIZE, quote_batch_wait_seconds,
    normalize_cn_code, fetch_quote, fetch_quotes, parse_quote_to_ticker, fetch_kline, tencent_kline_rows_to_dicts,
)
from app.data_sources.asia_stock_kline import (
    normalize_chart_timeframe,
    fetch_twelvedata_klines,
    fetch_yfinance_klines,
    fetch_akshare_minute_klines,
    fetch_akshare_weekly_klines,
)
from app.utils.logger import get_logger

logger = get_logger(__name__)


class CNStockDataSource(BaseDataSource):
    """Fetch quotes and bars for mainland Chinese equities."""

    name = "CNStock/multi-source"
    batch_wait_seconds = staticmethod(quote_batch_wait_seconds)

    def get_ticker(self, symbol: str) -> Dict[str, Any]:
        code = normalize_cn_code(symbol)
        return self._quote_from_parts(code, fetch_quote(code))

    def get_tickers(self, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
        codes = {symbol: normalize_cn_code(symbol) for symbol in symbols}
        valid = list(dict.fromkeys(c for c in codes.values() if re.fullmatch(r"(?:SZ|SH)[0-9]{6}", c)))
        raw = {}
        for offset in range(0, len(valid), QUOTE_BATCH_SIZE):
            try:
                raw.update(fetch_quotes(valid[offset:offset + QUOTE_BATCH_SIZE]))
            except Exception as exc:
                logger.warning("CN quote batch failed (%s)", type(exc).__name__)
                break
        return {symbol: self._quote_from_parts(code, raw.get(code)) for symbol, code in codes.items()}

    @staticmethod
    def _quote_from_parts(code: str, parts: Optional[List[str]]) -> Dict[str, Any]:
        if not parts:
            return {"last": 0, "symbol": code}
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
        code = normalize_cn_code(symbol)
        tf = normalize_chart_timeframe(timeframe)
        lim = max(int(limit or 300), 1)

        # Tier 1: Twelve Data (paid, most reliable)
        rows = fetch_twelvedata_klines(
            is_hk=False, tencent_code=code, timeframe=tf, limit=lim, before_time=before_time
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
            raw_rows = fetch_kline(code, period=period, count=lim, adj="qfq")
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
        rows = fetch_yfinance_klines(
            is_hk=False,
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
            rows = fetch_akshare_minute_klines(
                is_hk=False,
                tencent_code=code,
                timeframe=tf,
                limit=lim,
                before_time=before_time,
                after_time=after_time,
            )
        elif tf == "1W":
            rows = fetch_akshare_weekly_klines(
                is_hk=False, tencent_code=code, limit=lim, before_time=before_time
            )
        else:
            rows = []

        return self.filter_and_limit(
            rows,
            limit=lim,
            before_time=before_time,
            after_time=after_time,
            truncate=(after_time is None),
        )
