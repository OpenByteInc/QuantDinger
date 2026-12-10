"""Read-only, tenant-scoped candle pages for saved backtest replay."""

from __future__ import annotations

import math
from typing import Any

import pandas as pd

from app.services.strategy_v2.instruments import parse_instrument
from app.services.strategy_v2.snapshot import MarketDataSnapshotStore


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
        frame = frame.copy()
        frame.index = pd.to_datetime(frame.index, utc=True)
        frame = frame.sort_index()
        frame = frame[~frame.index.duplicated(keep="last")]
        frame = frame.loc[(frame.index >= start) & (frame.index <= end) &
                          (frame.index < pd.to_datetime(before, unit="s", utc=True))]
        has_more = len(frame) > limit
        candles = [dict(time=int(timestamp.timestamp()), **{
            column: float(row[column]) for column in ("open", "high", "low", "close", "volume")
        }) for timestamp, row in frame.tail(limit).iterrows()]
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
