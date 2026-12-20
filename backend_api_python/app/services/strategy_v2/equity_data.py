"""Backtest-only raw equity history; never reuse the live adjusted-price cache."""

from __future__ import annotations

from contextlib import nullcontext
import math
import pandas as pd
from app.services.market_scheduler import market_scheduler
from app.services.market_data_service import market_data
from app.utils.market_cache import CACHE_READS, FETCH_SECONDS, shared_fill
from app.services.backtest_cache import KlineCache

from .equity import EQUITY_MARKETS, prepare_frame
from .market_data import (
    load_strategy_frame, _market_bar_cutoff, _covers_equity_window, _lock_for_shared_frame, TIMEFRAME_SECONDS,
    daily_placeholders, suspension_flags,
)

_equity_cache = KlineCache(max_size=256)



class EquityHistoryNotStartedError(ValueError):
    """Valid provider history exists, but starts after the entire replay window."""

    def __init__(self, symbol, first_available):
        super().__init__(f"strategyV2.equityRawDataUnavailable:{symbol}")
        self.first_available = pd.Timestamp(first_available).isoformat()


def yahoo_symbol(market, symbol):
    from app.services.market.data_scope import canonical_equity_symbol
    text = canonical_equity_symbol(market, symbol)
    if market == "HKStock":
        return str(int(text.split(".")[0])).zfill(4) + ".HK"
    if market in {"CNStock", "AStock"}:
        code = text.split(".")[0]
        suffix = text.split(".")[-1] if "." in text else ("SH" if code.startswith("6") else "SZ")
        suffix = {"SH": "SS", "XSHG": "SS", "XSHE": "SZ", "XBJS": "BJ"}.get(suffix, suffix)
        return code + "." + suffix
    return text.replace(".", "-")


def _daily_observations(frame, suspended=None):
    # A split or dividend without a usable price must still fail validation.
    no_action = frame.split_ratio.eq(1) & frame.cash_dividend.eq(0)
    return frame.loc[~(daily_placeholders(frame, suspended) & no_action)]


def restore_raw_history(prices, actions, market, *, daily=False):
    """Undo Yahoo's split normalization, including splits after the test end.

    actions must extend through the provider's current adjustment date. An
    empty action column is distinct from an unavailable action feed.
    """
    required = {"Open", "High", "Low", "Close", "Volume"}
    if prices.empty or not required.issubset(prices) or not {"Stock Splits", "Dividends"}.issubset(actions):
        raise ValueError("strategyV2.equityActionsUnavailable")
    zone = "America/New_York" if market == "USStock" else "Asia/Shanghai"
    local = prices.index.tz_convert(zone) if prices.index.tz is not None else prices.index.tz_localize(zone)
    action_index = actions.index.tz_convert(zone) if actions.index.tz is not None else actions.index.tz_localize(zone)
    result = prices[["Open", "High", "Low", "Close", "Volume"]].astype(float).copy()
    result.columns = [name.lower() for name in result]
    result["split_ratio"] = 1.0
    result["cash_dividend"] = 0.0
    dates = pd.Index(local.date)
    if not prices.index.is_monotonic_increasing or not actions.index.is_monotonic_increasing:
        raise ValueError("strategyV2.equityInputInvalid:chronology")
    for day, (_, event) in zip(action_index.date, actions.iterrows()):
        ratio, dividend = float(event["Stock Splits"] or 0), float(event["Dividends"] or 0)
        if ratio < 0 or dividend < 0 or not math.isfinite(ratio) or not math.isfinite(dividend):
            raise ValueError("strategyV2.equityActionsUnavailable")
        if ratio in {0, 1} and not dividend:
            continue
        if ratio > 0 and ratio != 1:
            mask = dates < day
            result.loc[mask, ["open", "high", "low", "close"]] *= ratio
            result.loc[mask, "volume"] /= ratio
            # Previously assigned dividends are also normalized by later splits.
            result.loc[mask, "cash_dividend"] *= ratio
        i = int(dates.searchsorted(day))
        if i < len(dates) and dates[i] == day:
            result.iloc[i, result.columns.get_loc("split_ratio")] = ratio or 1.0
            result.iloc[i, result.columns.get_loc("cash_dividend")] = dividend * (ratio or 1.0)
        elif len(dates) and dates[0] <= day <= dates[-1]:
            raise ValueError("strategyV2.equityActionUnsupported:action_without_price_bar")
    result.index = local.tz_convert("UTC").tz_localize(None)
    if daily:
        if not result.index.is_unique:
            raise ValueError("marketData.invalidCandles")
        result = _daily_observations(result)
    if not result[["open", "high", "low", "close", "volume"]].map(math.isfinite).all().all():
        raise ValueError("strategyV2.equityInputInvalid:nonfinite_prices")
    if (result[["open", "high", "low", "close"]] <= 0).any().any() or (result.volume < 0).any():
        raise ValueError("strategyV2.equityInputInvalid:invalid_prices")
    return result


def _raw_interval(market, symbol, timeframe):
    # Weekly/monthly bars can contain an action mid-bar, which cannot be safely
    # applied at their opening price. Refuse rather than invent a fill sequence.
    intervals = {"1m": "1m", "5m": "5m", "15m": "15m", "30m": "30m", "1h": "60m", "1d": "1d"}
    if timeframe not in intervals:
        raise ValueError(f"strategyV2.equityFrequencyUnsupported:{timeframe}")
    if market in {"CNStock", "AStock"} and str(symbol).startswith(("1", "5")):
        raise ValueError(f"strategyV2.equityInstrumentUnsupported:{symbol}")
    return intervals[timeframe]


def _fetch_raw_frame(market, symbol, timeframe, start_date, end_date, **kwargs):
    if market not in EQUITY_MARKETS:
        return load_strategy_frame(market, symbol, timeframe, start_date, end_date, **kwargs)
    interval = _raw_interval(market, symbol, timeframe)
    import yfinance as yf

    start = pd.Timestamp(start_date)
    end = pd.Timestamp(end_date)
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    end = end.tz_localize("UTC") if end.tzinfo is None else end.tz_convert("UTC")
    ticker = yf.Ticker(yahoo_symbol(market, symbol))
    now = pd.Timestamp.now(tz="UTC")
    through = now.normalize() + pd.Timedelta(days=1)
    cutoff = _market_bar_cutoff(market, timeframe)
    # Fetch daily actions through today, including splits outside the replay.
    try:
        daily = ticker.history(start=(start - pd.Timedelta(days=5)).date().isoformat(),
                               end=through.date().isoformat(), interval="1d",
                               auto_adjust=False, back_adjust=False, actions=True, raise_errors=True, timeout=15)
        prices = daily if timeframe == "1d" else ticker.history(
            start=start.to_pydatetime(), end=min(end + pd.Timedelta(days=1), through).to_pydatetime(),
            interval=interval, auto_adjust=False, back_adjust=False,
            actions=True, prepost=False, raise_errors=True, timeout=15,
        )
    except Exception as exc:
        if type(exc).__name__ == "YFRateLimitError":
            raise ValueError(f"strategyV2.equityDataRateLimited:{symbol}") from exc
        raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}") from exc
    # Later actions still undo split normalization, but later OHLC is not part
    # of this replay and may contain an incomplete latest provider bar.
    price_times = pd.to_datetime(prices.index, utc=True).tz_localize(None)
    if timeframe == "1d" and market == "USStock" and prices.index.tz is not None:
        price_times = pd.DatetimeIndex(prices.index.tz_convert("America/New_York").date)
    if len(price_times) and price_times.min() > end.tz_localize(None):
        raise EquityHistoryNotStartedError(symbol, price_times.min())
    prices = prices.loc[(price_times >= start.tz_localize(None)) &
                        (price_times <= min(end.tz_localize(None), cutoff))]
    if prices.empty:
        raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}")
    result = restore_raw_history(prices, daily, market, daily=timeframe == "1d")
    if timeframe == "1d" and market == "USStock":
        # Daily US series use a UTC session-date label, independent of DST.
        result.index = pd.DatetimeIndex(result.index.tz_localize("UTC").tz_convert("America/New_York").date)
    result = result.loc[(result.index >= start.tz_localize(None)) & (result.index <= end.tz_localize(None))]
    result = result.loc[result.index <= cutoff]
    if result.empty:
        raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}")
    # A calendar warmup allowance can precede a listing or the provider's
    # available history. The service validates actual bars before first active
    # membership, excluding shortfalls for dynamic universes. Do not reject
    # those frames here, or count later replay bars toward their warmup.
    if not _covers_equity_window(result, result.index.min(), min(end.tz_localize(None), cutoff), TIMEFRAME_SECONDS[timeframe]):
        raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}")
    return result


def prepare_equity_frame(result, market, symbol):
    from app.services.market.data_scope import canonical_equity_symbol
    symbol = canonical_equity_symbol(market, symbol)
    lot = None
    exempt = False
    if market == "HKStock":
        from app.services.market.hk_board_lots import board_lot_rule
        try:
            lot = board_lot_rule(symbol)["lot_size"]
        except ValueError as exc:
            raise ValueError(f"strategyV2.equityBoardLotMissing:{symbol}") from exc
        from app.utils.db import get_db_connection
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT asset_class FROM qd_market_symbols WHERE market = 'HKStock' AND exchange = 'HKEX' AND symbol = ? AND currency = 'HKD' AND is_active = 1", (str(int(str(symbol).split('.')[0])).zfill(5),))
            row = cur.fetchone()
            cur.close()
        exempt = str((row or {}).get("asset_class") or "").lower() == "etf"
    result["stamp_exempt"] = float(exempt)
    result = prepare_frame(result, market, symbol, board_lot=lot, rules_approximate=market == "HKStock")
    return result


def utc_label(value):
    ts = pd.Timestamp(value)
    if pd.isna(ts):
        raise ValueError('marketData.timestampMissing')
    return ts.tz_convert('UTC').tz_localize(None) if ts.tzinfo else ts


def validate_frame(frame, *, daily=False):
    if frame.empty or not frame.index.is_unique or not frame.index.is_monotonic_increasing:
        raise ValueError('marketData.invalidCandles')
    result = frame.copy()
    result.index = pd.DatetimeIndex([utc_label(t) for t in result.index])
    if (not result.index.is_unique or not result.index.is_monotonic_increasing
            or not {'open','high','low','close','volume'}.issubset(result.columns)):
        raise ValueError('marketData.invalidCandles')
    for name, default in [('split_ratio', 1.0), ('cash_dividend', 0.0)]:
        if name not in result:
            result[name] = default
    suspended = suspension_flags(result) if daily else None
    result = result[['open', 'high', 'low', 'close', 'volume', 'split_ratio', 'cash_dividend']].astype(float)
    if suspended is not None:
        if suspended.any():
            result["suspended"] = suspended.astype(float)
        result = _daily_observations(result, suspended)
    if result.empty or not result.map(math.isfinite).all().all():
        raise ValueError('marketData.invalidCandles')
    if ((result[['open', 'high', 'low', 'close']] <= 0).any().any()
            or (result.high < result[['open', 'close', 'low']].max(axis=1)).any()
            or (result.low > result[['open', 'close', 'high']].min(axis=1)).any()
            or (result.volume < 0).any() or (result.split_ratio <= 0).any() or (result.cash_dividend < 0).any()):
        raise ValueError('marketData.invalidCandles')
    return result


def load_raw_frame(market, symbol, timeframe, start_date, end_date, *, refresh=False, **kwargs):
    if market not in EQUITY_MARKETS:
        return load_strategy_frame(market, symbol, timeframe, start_date, end_date, **kwargs)
    _raw_interval(market, symbol, timeframe)
    start = utc_label(start_date)
    end = min(utc_label(end_date), _market_bar_cutoff(market, timeframe))
    adapter = market_data.resolve(market, "", "", lambda route: None)
    raw_loader = getattr(adapter, "get_raw_equity_history", None)
    source = market_data.prefix(market) if callable(raw_loader) else "yfinance"
    today = pd.Timestamp.now(tz="UTC").date()
    version = "v3" if timeframe == "1d" else "v2"
    cache_key = f"raw-equity-{version}:{source}:{market}:{symbol}:{timeframe}:{start}:{end}:{today}"
    with _lock_for_shared_frame(cache_key):
        if not refresh:
            memory = _equity_cache.get(cache_key)
            if memory is not None:
                CACHE_READS.labels("raw_equity", "hit").inc()
                return memory
        fill = nullcontext() if refresh else shared_fill(
            getattr(_equity_cache, "redis_client", None), cache_key,
            lambda: _equity_cache.get(cache_key), timeout=15, path="raw_equity",
        )
        with fill as ready:
            if ready is not None:
                return ready
            CACHE_READS.labels("raw_equity", "miss").inc()
            with FETCH_SECONDS.labels("raw_equity").time():
                if callable(raw_loader):
                    raw = market_scheduler.read(
                        market, "raw_equity", cache_key, lambda: raw_loader(symbol, timeframe, start, end),
                    )
                    if not isinstance(raw, pd.DataFrame) or not {"split_ratio", "cash_dividend"}.issubset(raw):
                        raise ValueError("strategyV2.equityActionsUnavailable")
                    result = validate_frame(raw, daily=timeframe == "1d")
                    if (result.index.min() < start or result.index.max() > end
                            or not _covers_equity_window(result, result.index.min(), end, TIMEFRAME_SECONDS[timeframe])):
                        raise ValueError(f"strategyV2.equityRawDataUnavailable:{symbol}")
                else:
                    result = validate_frame(market_scheduler.read(
                        market, "raw_equity", cache_key,
                        lambda: _fetch_raw_frame(market, symbol, timeframe, start_date, end_date, **kwargs),
                    ))
            _equity_cache.put(cache_key, result, timeframe)
            return result


def load_backtest_frame(market, symbol, timeframe, start_date, end_date, **kwargs):
    if market not in EQUITY_MARKETS:
        return load_strategy_frame(market, symbol, timeframe, start_date, end_date, **kwargs)
    result = load_raw_frame(market, symbol, timeframe, start_date, end_date, **kwargs)
    return prepare_equity_frame(result, market, symbol)
