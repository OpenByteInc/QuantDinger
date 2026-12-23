"""Actionable, point-in-time checks before strategy execution."""
from datetime import time

import pandas as pd

from .contract import StrategyV2ContractError

ASIAN_EQUITY_MARKETS = frozenset({"HKStock", "CNStock", "AStock"})


def asian_daily_pool(frequency, members):
    return frequency == "1d" and bool(members) and all(
        item.get("market") in ASIAN_EQUITY_MARKETS for item in members
    )


def calendar_day_range(start, end):
    """Recognize date selections without reinterpreting explicit instants."""
    return (start.tzinfo is None and end.tzinfo is None and start.time() == time.min
            and (end.time() == time.min or end.time() >= time(23, 59, 59)))


def validate_universe_history(universe, start_date):
    metadata = universe.get("metadata") or {}
    earliest = universe.get("history_from") or metadata.get("snapshot_as_of")
    if metadata.get("snapshot_only") and earliest:
        if pd.Timestamp(start_date).date() < pd.Timestamp(earliest).date():
            raise StrategyV2ContractError(
                f"strategyV2.universeHistoryUnavailable:{universe.get('code')}:{earliest}"
            )


def warmup_shortfalls(frequency_frames, warmup_bars, start_date, members=()):
    if warmup_bars <= 0:
        return []
    start = pd.Timestamp(start_date)
    start = start.tz_localize("UTC") if start.tzinfo is None else start.tz_convert("UTC")
    joined = {item.get("key"): item.get("valid_from") for item in members}
    problems = []
    for frequency, frames in frequency_frames.items():
        local_daily = asian_daily_pool(frequency, members)
        for symbol, frame in frames.items():
            first_active = start
            if joined.get(symbol):
                joined_at = pd.Timestamp(joined[symbol])
                if joined_at.tzinfo is None:
                    joined_at = joined_at.tz_localize("Asia/Shanghai" if local_daily else "UTC")
                first_active = max(start, joined_at.tz_convert("UTC"))
            index = pd.to_datetime(frame.index, utc=True)
            usable = frame.reindex(columns=["open", "high", "low", "close"]).apply(pd.to_numeric, errors="coerce")
            count = int(((index < first_active) & usable.notna().all(axis=1) & (usable > 0).all(axis=1)).sum())
            if count < warmup_bars:
                problems.append({
                    "symbol": symbol,
                    "frequency": frequency,
                    "count": count,
                    "required": warmup_bars,
                })
    return problems


def validate_warmup(frequency_frames, warmup_bars, start_date, members=()):
    problems = warmup_shortfalls(frequency_frames, warmup_bars, start_date, members)
    if problems:
        details = ";".join(
            f"{item['symbol']}@{item['frequency']}={item['count']}/{item['required']}"
            for item in problems[:6]
        )
        raise StrategyV2ContractError("strategyV2.insufficientWarmupData:" + details)


def fundamental_shortfalls(frames, required, as_of=None):
    problems = []
    for symbol, frame in frames.items():
        visible = frame
        if as_of is not None:
            visible = frame.loc[pd.to_datetime(frame.index, utc=True) <= pd.to_datetime(as_of, utc=True)]
        for field in sorted(required):
            values = pd.to_numeric(visible[field], errors="coerce") if field in visible else pd.Series(dtype=float)
            if not values.replace([float("inf"), -float("inf")], float("nan")).notna().any():
                problems.append({"symbol": symbol, "field": field})
    return problems


def validate_fundamentals(frames, required, as_of=None):
    problems = fundamental_shortfalls(frames, required, as_of)
    if problems:
        details = ";".join(
            f"{item['symbol']}/{item['field']}"
            for item in problems[:6]
        )
        raise StrategyV2ContractError("strategyV2.fundamentalDataMissing:" + details)
