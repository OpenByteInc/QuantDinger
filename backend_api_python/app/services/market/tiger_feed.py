"""Bound Tiger Brokers historical and current quotes. Order placement stays on TigerClient."""
from __future__ import annotations

import json
import logging
import math
import threading
from collections import OrderedDict
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd

logger = logging.getLogger(__name__)

_NY = ZoneInfo("America/New_York")
_HK = ZoneInfo("Asia/Shanghai")
_PERIOD = {
    "1m": "1min", "3m": "3min", "5m": "5min", "15m": "15min", "30m": "30min",
    "1h": "60min", "2h": "2hour", "3h": "3hour", "4h": "4hour",
    "1d": "day", "1w": "week", "1M": "month",
}
_TIMEFRAME_SECONDS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
    "1h": 3600, "2h": 7200, "3h": 10800, "4h": 14400,
    "1d": 86400, "1w": 604800, "1M": 2592000,
}
_CLIENTS = OrderedDict()
_CLIENTS_LOCK = threading.Lock()


@lru_cache(maxsize=128)
def _account_lock(prefix, operation):
    return threading.Lock()


def _normalize_timeframe(timeframe):
    raw = str(timeframe or "1d").strip()
    if raw in {"1M", "1mo", "1month"}:
        return "1M"
    aliases = {
        "1h": "1h", "1hour": "1h", "60m": "1h", "60min": "1h",
        "4h": "4h", "1d": "1d", "1day": "1d", "d": "1d",
        "1w": "1w", "1wk": "1w", "w": "1w",
    }
    return aliases.get(raw.lower(), raw.lower() if raw.lower() in _PERIOD else raw)


def tiger_symbol(market, symbol):
    from app.services.market.data_scope import canonical_equity_symbol

    text = canonical_equity_symbol(market, symbol)
    if market == "HKStock":
        return str(text).zfill(5) if str(text).isdigit() else str(text)
    return str(text).removesuffix(".US").replace("-", ".")


def _config_from_binding(binding):
    from app.services.openapi_brokers.tiger import TigerConfig
    from app.utils.credential_crypto import decrypt_credential_blob

    cfg = json.loads(decrypt_credential_blob(binding.encrypted))
    return TigerConfig(
        tiger_id=str(cfg.get("tiger_id") or ""),
        account_id=str(cfg.get("account_id") or ""),
        private_key=str(cfg.get("private_key") or ""),
        license=str(cfg.get("license") or ""),
        environment=str(cfg.get("environment") or "live"),
        timeout=15,
    )


def quote_client(binding):
    """Reuse one QuoteClient per credential prefix. Never grab the user's quote seat."""
    with _account_lock(binding.prefix, "connect"):
        with _CLIENTS_LOCK:
            client = _CLIENTS.get(binding.prefix)
            if client is not None:
                _CLIENTS.move_to_end(binding.prefix)
                return client
        from tigeropen.quote.quote_client import QuoteClient
        from app.services.openapi_brokers.tiger import build_tiger_open_config

        client = QuoteClient(build_tiger_open_config(_config_from_binding(binding)), is_grab_permission=False)
        with _CLIENTS_LOCK:
            _CLIENTS[binding.prefix] = client
            if len(_CLIENTS) > 128:
                _CLIENTS.popitem(last=False)
        return client


def _fallback_source(fallback):
    if fallback is None:
        return None
    return fallback() if callable(fallback) else fallback


def _bar_index(market, timeframe, stamp_ms):
    if isinstance(stamp_ms, bool) or int(stamp_ms) <= 0:
        raise ValueError("marketData.invalidCandles")
    stamp = pd.Timestamp(int(stamp_ms), unit="ms", tz="UTC")
    if timeframe == "1d" and market == "USStock":
        return pd.Timestamp(stamp.tz_convert(_NY).date())
    if timeframe == "1d" and market == "HKStock":
        local = stamp.tz_convert(_HK).normalize()
        return local.tz_convert("UTC").tz_localize(None)
    return stamp.tz_localize(None)


def _valid_ohlcv(open_, high, low, close, volume):
    values = (open_, high, low, close, volume)
    if not all(math.isfinite(float(v)) for v in values):
        return False
    return float(low) > 0 and float(high) >= max(float(open_), float(close), float(low)) and float(low) <= min(
        float(open_), float(close), float(high)
    ) and float(volume) >= 0


def _history_window(timeframe, limit, before_time, after_time):
    end = datetime.fromtimestamp(before_time, timezone.utc) if before_time else datetime.now(timezone.utc)
    seconds = _TIMEFRAME_SECONDS.get(timeframe, 86400)
    span = max(int(limit or 1), 1) * seconds * 3
    start = end - timedelta(seconds=max(span, seconds * 5))
    if after_time is not None:
        start = max(start, datetime.fromtimestamp(after_time, timezone.utc))
    return start, end


def _matches_code(record, market, code):
    return "symbol" not in record or tiger_symbol(market, record["symbol"]) == code


def _bars_by_time(frame, market, timeframe, symbol, *, strict=False):
    if frame is None or getattr(frame, "empty", True):
        return {}
    code = tiger_symbol(market, symbol)
    rows = {}
    for record in frame.to_dict("records"):
        try:
            if not _matches_code(record, market, code):
                raise ValueError("marketData.invalidCandles")
            stamp = _bar_index(market, timeframe, record["time"])
            values = (
                float(record["open"]), float(record["high"]), float(record["low"]),
                float(record["close"]), float(record.get("volume") or 0),
            )
            if not _valid_ohlcv(*values):
                raise ValueError("marketData.invalidCandles")
        except (KeyError, TypeError, ValueError, OverflowError):
            if strict:
                raise
            continue
        if stamp in rows and rows[stamp] != values:
            raise ValueError("marketData.invalidCandles")
        rows[stamp] = values
    return rows


def _split_ratio(row):
    try:
        from_factor = float(row.get("from_factor") or 0)
        to_factor = float(row.get("to_factor") or 0)
        if from_factor > 0 and to_factor > 0:
            return to_factor / from_factor
        ratio = float(row.get("ratio") or 0)
        if ratio > 0:
            # Tiger sample UVXY 1-for-5 reverse split reports ratio=5 (from/to).
            return 1.0 / ratio
    except (TypeError, ValueError):
        return None
    return None


def _action_day(market, value):
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError("strategyV2.equityActionsUnavailable")
    if stamp.tzinfo is None:
        zone = _NY if market == "USStock" else _HK
        stamp = stamp.tz_localize(zone)
    else:
        stamp = stamp.tz_convert(_NY if market == "USStock" else _HK)
    return stamp.date()


class TigerFeed:
    def __init__(self, binding, market, fallback):
        self.binding, self.market, self.fallback = binding, market, fallback

    def _client(self):
        return quote_client(self.binding)

    def _fetch_bars(self, symbol, timeframe, start, end, *, right, total):
        period = _PERIOD.get(timeframe)
        if period is None:
            return pd.DataFrame()
        client = self._client()
        with _account_lock(self.binding.prefix, "history"):
            return client.get_bars_by_page(
                tiger_symbol(self.market, symbol),
                period=period,
                begin_time=int(start.timestamp() * 1000),
                end_time=int((end + timedelta(days=1) if timeframe == "1d" else end).timestamp() * 1000),
                total=max(int(total), 1),
                page_size=min(max(int(total), 1), 1000),
                right=right,
                time_interval=1,
            )

    def get_kline(self, symbol, timeframe, limit, before_time=None, after_time=None):
        timeframe = _normalize_timeframe(timeframe)
        try:
            start, end = _history_window(timeframe, limit, before_time, after_time)
            frame = self._fetch_bars(symbol, timeframe, start, end, right="br", total=max(int(limit or 1) * 2, 50))
            bars = _bars_by_time(frame, self.market, timeframe, symbol)
            rows = [
                dict(time=int(stamp.tz_localize("UTC").timestamp()), open=o, high=h, low=l,
                     close=c, volume=v, source="tiger")
                for stamp, (o, h, l, c, v) in sorted(bars.items())
            ]
            if before_time:
                rows = [row for row in rows if row["time"] < int(before_time)]
            if after_time is not None:
                rows = [row for row in rows if row["time"] >= int(after_time)]
            if limit:
                rows = rows[-int(limit):]
            if rows:
                return rows
        except Exception as exc:
            logger.debug("Tiger %s bars unavailable (%s)", self.market, type(exc).__name__)
        source = _fallback_source(self.fallback)
        if source is None:
            return []
        return source.get_kline(symbol, timeframe, limit, before_time, after_time)

    def snapshots(self, symbols):
        """Only broker prints. Execution checks their native times before filling gaps."""
        from app.data_sources.quote_time import quote_timestamp

        by_code = {}
        for symbol in symbols:
            by_code.setdefault(tiger_symbol(self.market, symbol), []).append(symbol)
        result = {}
        codes = list(by_code)
        for offset in range(0, len(codes), 50):
            batch = codes[offset:offset + 50]
            try:
                frame = self._client().get_stock_briefs(symbols=batch)
                records = frame.to_dict("records")
            except Exception as exc:
                logger.debug("Tiger %s snapshots unavailable (%s)", self.market, type(exc).__name__)
                break
            for row in records:
                if not isinstance(row.get("symbol"), str):
                    continue
                code = tiger_symbol(self.market, row["symbol"])
                last = row.get("latest_price")
                stamp = row.get("latest_time")
                if code not in batch or isinstance(last, bool) or isinstance(stamp, bool):
                    continue
                try:
                    price = float(last)
                    observed = quote_timestamp(float(stamp))
                except (ValueError, TypeError, OverflowError):
                    continue
                if not observed or not math.isfinite(price) or price <= 0:
                    continue
                for symbol in by_code[code]:
                    if symbol in result and result[symbol]["quote_time"] >= observed:
                        continue
                    result[symbol] = dict(symbol=symbol, market=self.market, last=price,
                                          quote_source="tiger", quote_time=observed)
        return result

    def get_tickers(self, symbols, *, regular=False):
        symbols = list(symbols)
        result = self.snapshots(symbols)
        missing = [s for s in symbols if s not in result]
        if missing:
            try:
                public = self._public_tickers(missing, regular)
                result.update({s: public[s] for s in missing if s in public})
            except Exception:
                if not result:
                    raise
        return result

    def _public_tickers(self, symbols, regular):
        source = _fallback_source(self.fallback)
        if source is None:
            return {}
        method = getattr(source, "get_regular_tickers", None) if regular else None
        method = method or getattr(source, "get_tickers", None)
        if callable(method):
            return method(symbols) or {}
        result = {}
        getter = getattr(source, "get_ticker", None)
        if callable(getter):
            for symbol in symbols:
                quote = getter(symbol)
                if quote:
                    result[symbol] = quote
        return result

    def get_ticker(self, symbol):
        return self.get_tickers([symbol]).get(symbol) or {}

    def get_regular_tickers(self, symbols):
        return self.get_tickers(symbols, regular=True)

    def _corporate_actions(self, symbol, start, end):
        client = self._client()
        market = "HK" if self.market == "HKStock" else "US"
        code = tiger_symbol(self.market, symbol)
        begin = (pd.Timestamp(start) - pd.Timedelta(days=5)).date().isoformat()
        finish = (pd.Timestamp(end) + pd.Timedelta(days=2)).date().isoformat()
        splits = client.get_corporate_split(code, market, begin, finish)
        dividends = client.get_corporate_dividend(code, market, begin, finish)
        if splits is None or dividends is None:
            raise ValueError("strategyV2.equityActionsUnavailable")
        for actions in (splits, dividends):
            if not isinstance(actions, pd.DataFrame) or any(
                not _matches_code(row, self.market, code) for row in actions.to_dict("records")
            ):
                raise ValueError("strategyV2.equityActionsUnavailable")
        return splits, dividends

    def _raw_frame(self, symbol, timeframe, start, end):
        from app.services.strategy_v2.market_data import _covers_equity_window

        start_ts = pd.Timestamp(start)
        end_ts = pd.Timestamp(end)
        start_dt = start_ts.to_pydatetime() if start_ts.tzinfo else start_ts.tz_localize("UTC").to_pydatetime()
        end_dt = end_ts.to_pydatetime() if end_ts.tzinfo else end_ts.tz_localize("UTC").to_pydatetime()
        # Daily windows are date-based; pad a few sessions so corporate-action days stay aligned.
        fetch_start = start_dt - timedelta(days=5)
        fetch_end = end_dt + timedelta(days=1)
        seconds = _TIMEFRAME_SECONDS.get(timeframe, 86400)
        total = int((fetch_end - fetch_start).total_seconds() / max(seconds, 60)) + 20
        bars = self._fetch_bars(symbol, timeframe, fetch_start, fetch_end, right="nr", total=min(max(total, 50), 10000))
        if bars is None or bars.empty or (len(bars) >= 10000 and total > 10000):
            raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}")
        records = _bars_by_time(bars, self.market, timeframe, symbol, strict=True)
        if not records:
            raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}")
        frame = pd.DataFrame.from_dict(
            records, orient="index", columns=["open", "high", "low", "close", "volume"]
        ).rename_axis("time").sort_index()
        frame["split_ratio"] = 1.0
        frame["cash_dividend"] = 0.0
        splits, dividends = self._corporate_actions(symbol, start_ts, end_ts)
        days = pd.Index([pd.Timestamp(idx).date() if timeframe == "1d" and self.market == "USStock"
                         else pd.Timestamp(idx).tz_localize("UTC").tz_convert(_NY if self.market == "USStock" else _HK).date()
                         for idx in frame.index])
        if not splits.empty:
            for row in splits.to_dict("records"):
                ratio = _split_ratio(row)
                if ratio is None or ratio <= 0 or not math.isfinite(ratio):
                    raise ValueError("strategyV2.equityActionsUnavailable")
                if ratio == 1:
                    continue
                day = _action_day(self.market, row.get("execute_date"))
                matches = [i for i, item in enumerate(days) if item == day]
                if not matches:
                    if days[0] <= day <= days[-1]:
                        raise ValueError("strategyV2.equityActionUnsupported:action_without_price_bar")
                    continue
                frame.iloc[matches[0], frame.columns.get_loc("split_ratio")] = ratio
        if not dividends.empty:
            for row in dividends.to_dict("records"):
                try:
                    amount = float(row.get("amount"))
                except (TypeError, ValueError):
                    raise ValueError("strategyV2.equityActionsUnavailable")
                if amount < 0 or not math.isfinite(amount):
                    raise ValueError("strategyV2.equityActionsUnavailable")
                if amount == 0:
                    continue
                day = _action_day(self.market, row.get("execute_date"))
                matches = [i for i, item in enumerate(days) if item == day]
                if not matches:
                    if days[0] <= day <= days[-1]:
                        raise ValueError("strategyV2.equityActionUnsupported:action_without_price_bar")
                    continue
                loc = frame.columns.get_loc("cash_dividend")
                frame.iloc[matches[0], loc] = float(frame.iloc[matches[0], loc]) + amount
        start_label = start_ts.tz_localize("UTC").tz_localize(None) if start_ts.tzinfo is None else start_ts.tz_convert("UTC").tz_localize(None)
        end_label = end_ts.tz_localize("UTC").tz_localize(None) if end_ts.tzinfo is None else end_ts.tz_convert("UTC").tz_localize(None)
        frame = frame.loc[(frame.index >= start_label) & (frame.index <= end_label)]
        if frame.empty or not _covers_equity_window(frame, frame.index.min(), end_label, seconds):
            raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}")
        frame.attrs["price_source"] = "tiger"
        return frame

    def get_raw_equity_history(self, symbol, timeframe, start, end):
        timeframe = _normalize_timeframe(timeframe)
        try:
            return self._raw_frame(symbol, timeframe, start, end)
        except Exception as exc:
            logger.warning("Tiger %s raw history unavailable for %s (%s)", self.market, symbol, type(exc).__name__)
            loader = getattr(_fallback_source(self.fallback), "get_raw_equity_history", None)
            if callable(loader):
                return loader(symbol, timeframe, start, end)
            from app.services.strategy_v2.equity_data import _fetch_raw_frame
            return _fetch_raw_frame(self.market, symbol, timeframe, start, end)
