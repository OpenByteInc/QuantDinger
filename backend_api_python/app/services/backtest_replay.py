"""Read-only, tenant-scoped candle pages for saved backtest replay."""

from __future__ import annotations

from datetime import timezone
import math
from typing import Any

import numpy as np
import pandas as pd

from app.services.strategy_v2.instruments import parse_instrument
from app.services.strategy_v2.snapshot import MarketDataSnapshotStore

_OHLCV_COLUMNS = ("open", "high", "low", "close", "volume")
_UNIT_TO_NS = {"ns": 1, "us": 1_000, "ms": 1_000_000, "s": 1_000_000_000}


def _is_utc_tz(tz: Any) -> bool:
    return tz is timezone.utc or str(tz) == "UTC"


def _extract_candles(frame: pd.DataFrame, positions: np.ndarray | slice, times_sec: list[int]) -> list[dict[str, Any]]:
    cols: list[list[float]] = []
    for column in _OHLCV_COLUMNS:
        series = frame[column]
        if isinstance(series.dtype, np.dtype) and series.dtype == np.float64:
            raw = series.to_numpy(copy=False)
            cols.append((raw[positions] if isinstance(positions, np.ndarray) else raw[positions]).tolist())
        else:
            sliced = series.iloc[positions]
            cols.append([float(v) for v in sliced.tolist()])
    return [
        {
            "time": t,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
        }
        for t, o, h, l, c, v in zip(times_sec, cols[0], cols[1], cols[2], cols[3], cols[4])
    ]


def _snapshot_candles(frame: pd.DataFrame, start: pd.Timestamp, end: pd.Timestamp, before: float, limit: int) -> tuple[list[dict[str, Any]], bool]:
    if frame.empty:
        return [], False
    idx = frame.index
    lo_ns = int(start.value)
    before_ns = int(pd.to_datetime(before, unit="s", utc=True).value)
    hi_ns = min(int(end.value), before_ns - 1)
    if lo_ns > hi_ns:
        return [], False

    if isinstance(idx, pd.DatetimeIndex):
        unit = getattr(idx, "unit", "ns")
        scale = _UNIT_TO_NS.get(unit)
        if idx.is_monotonic_increasing and idx.is_unique and scale is not None:
            if idx.tz is None or _is_utc_tz(idx.tz):
                ts_raw = idx.asi8
            else:
                ts_raw = idx.tz_convert("UTC").asi8
            if scale == 1:
                lo_raw, hi_raw = lo_ns, hi_ns
            else:
                lo_raw = -(-lo_ns // scale)
                hi_raw = hi_ns // scale
            if lo_raw > hi_raw:
                return [], False
            left = int(np.searchsorted(ts_raw, lo_raw, side="left"))
            right = int(np.searchsorted(ts_raw, hi_raw, side="right"))
            count = right - left
            if count <= 0:
                return [], False
            has_more = count > limit
            page_start = right - min(count, limit)
            raw_slice = ts_raw[page_start:right]
            if int(raw_slice[0]) >= 0:
                if scale == 1_000_000_000:
                    times_sec = raw_slice.tolist()
                else:
                    times_sec = (raw_slice // (1_000_000_000 // scale)).tolist()
            else:
                times_sec = [int(t / 1_000_000_000) for t in (raw_slice * scale).tolist()]
            return _extract_candles(frame, slice(page_start, right), times_sec), has_more

    # General fallback: non-monotonic, duplicate, or non-DatetimeIndex snapshots
    # without copying the full OHLCV DataFrame or building a hash table.
    if isinstance(idx, pd.DatetimeIndex):
        utc_idx = idx if (idx.tz is None or _is_utc_tz(idx.tz)) else idx.tz_convert("UTC")
    else:
        utc_idx = pd.to_datetime(idx, utc=True)

    ts_ns = utc_idx.as_unit("ns").asi8
    n = ts_ns.size
    if not utc_idx.is_monotonic_increasing:
        order = np.argsort(ts_ns, kind="mergesort")
        sorted_ts = ts_ns[order]
    else:
        order = None
        sorted_ts = ts_ns

    if not utc_idx.is_unique:
        keep = np.empty(n, dtype=bool)
        if n > 1:
            keep[:-1] = sorted_ts[1:] != sorted_ts[:-1]
        keep[-1] = True
        unique_ts = sorted_ts[keep]
        if order is not None:
            order = order[keep]
        else:
            order = np.flatnonzero(keep)
    else:
        unique_ts = sorted_ts

    left = int(np.searchsorted(unique_ts, lo_ns, side="left"))
    right = int(np.searchsorted(unique_ts, hi_ns, side="right"))
    count = right - left
    if count <= 0:
        return [], False
    has_more = count > limit
    page_start = right - min(count, limit)
    page_slice = slice(page_start, right)
    page_ts = unique_ts[page_slice]
    if int(page_ts[0]) >= 0:
        times_sec = (page_ts // 1_000_000_000).tolist()
    else:
        times_sec = [int(t / 1_000_000_000) for t in page_ts.tolist()]
    positions = order[page_slice] if order is not None else page_slice
    return _extract_candles(frame, positions, times_sec), has_more


def _symbol(value: Any) -> str:
    text = str(value or "").strip()
    base, separator, side = text.rpartition("::")
    return base if separator and side.lower() in {"long", "short"} else text


def replay_page(run: dict, symbol: str, *, before_time=None, limit=1500,
                snapshot_store=None, kline_service=None) -> dict:
    """The caller must resolve the run with the authenticated owner's repository."""
    result = run.get("result") or {}
    provenance = result.get("dataProvenance") or {}
    timeframe = str(run.get("timeframe") or result.get("timeframe") or
                    (result.get("manifest") or {}).get("primaryFrequency") or "1d")
    members = provenance.get("symbols") or []
    member = next((row for row in members if _symbol(row.get("instrument")) == symbol), {})
    snapshots = result.get("reviewCandles") or {}
    known_symbols = {_symbol(key) for key in snapshots}
    known_symbols.update(_symbol(row.get("instrument")) for row in members)
    for field in ("closedTrades", "trades", "executions", "rawTrades"):
        known_symbols.update(_symbol(row.get("symbol")) for row in result.get(field) or [])
    if not symbol or symbol not in known_symbols:
        raise ValueError("strategyV2.instrumentRequired")
    limit = max(1, min(1500, int(limit)))
    start = pd.to_datetime(provenance.get("requestedStart") or run.get("start_date"), utc=True)
    end_value = provenance.get("requestedEnd") or run.get("end_date")
    end = pd.to_datetime(end_value, utc=True)
    if not provenance.get("requestedEnd") and len(str(end_value)) == 10:
        end += pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    if pd.isna(start) or pd.isna(end) or end < start:
        raise ValueError("strategyV2.dateRangeRequired")
    before = float(before_time) if before_time is not None else end.timestamp() + 1
    if not math.isfinite(before) or before <= 0:
        raise ValueError("strategyV2.dateRangeRequired")
    before = min(before, end.timestamp() + 1)
    source = "snapshot"
    frame = None
    if member.get("snapshotId"):
        try:
            frame = (snapshot_store or MarketDataSnapshotStore()).load(member["snapshotId"])
        except FileNotFoundError:
            # Older installations may have retained results but not snapshot files.
            pass
    if frame is not None:
        candles, has_more = _snapshot_candles(frame, start, end, before, limit)
    else:
        source = "historical_market_data"
        if provenance.get("kind") not in (None, "", "market", "unknown"):
            raise ValueError("strategyV2.backtest.tradeReviewSnapshotMissing")
        from app.services.kline import KlineService
        instrument = parse_instrument(symbol)
        service = kline_service or KlineService()
        rows = {}
        cursor = before
        has_more = cursor > start.timestamp()
        # The shared market endpoint/provider caps one request at 1,000 bars.
        for _ in range(3):
            if not has_more or len(rows) >= limit:
                break
            page = service.get_kline(
                market=instrument.market, symbol=instrument.symbol, timeframe=timeframe,
                limit=min(1000, limit - len(rows) + 1), before_time=int(cursor),
                exchange_id=instrument.exchange_id or None,
                market_type=instrument.market_type or None,
                instrument_id=instrument.instrument_id,
            )
            older = [row for row in page or [] if float(row["time"]) < cursor]
            if not older:
                has_more = False
                break
            cursor = min(float(row["time"]) for row in older)
            for row in older:
                timestamp = float(row["time"])
                if start.timestamp() <= timestamp <= end.timestamp() and timestamp < before:
                    rows[timestamp] = row
            has_more = cursor > start.timestamp()
        ordered = sorted(rows.values(), key=lambda row: float(row["time"]))
        has_more = len(ordered) > limit or has_more
        candles = ordered[-limit:]
    return {
        "candles": candles, "timeframe": timeframe, "source": source,
        "has_more": bool(candles and has_more),
        "next_before": candles[0]["time"] if candles else None,
    }
