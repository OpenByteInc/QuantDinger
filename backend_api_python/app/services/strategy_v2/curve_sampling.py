"""Bound historical chart payloads without discarding key risk observations."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

CURVE_LIMIT = 512


def _utc_hour(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo:
        stamp = stamp.astimezone(timezone.utc)
    return stamp.replace(minute=0, second=0, microsecond=0, tzinfo=None)


def sample_backtest_curves(equity: list, benchmark: list, initial: float) -> tuple[list, list]:
    """Use identical observations for a time-aligned benchmark."""
    indices = _sample_indices(equity, CURVE_LIMIT, initial)
    if len(equity) == len(benchmark) and all(
        equity[i].get("time") == benchmark[i].get("time") for i in indices
    ):
        sampled_benchmark = [benchmark[i] for i in indices]
    else:
        sampled_benchmark = sample_equity_curve(benchmark, CURVE_LIMIT, initial)
    return [equity[i] for i in indices], sampled_benchmark


def sample_equity_curve(items: list[dict[str, Any]], limit: int, initial: float) -> list[dict[str, Any]]:
    return [items[i] for i in _sample_indices(items, limit, initial)]


def _sample_indices(items: list[dict[str, Any]], limit: int, initial: float) -> list[int]:
    """Preserve endpoints, extrema, maximum drawdown and the insolvency boundary."""
    if not items:
        return []
    if limit < 10:
        if len(items) <= limit:
            return list(range(len(items)))
        raise ValueError("Equity curve sampling requires at least ten points")

    required = {0, len(items) - 1}
    peak, peak_index = initial, 0
    worst, worst_pair = 0.0, (0, 0)
    low, high = math.inf, -math.inf
    low_index = high_index = 0
    saved_worst, saved_index = 0.0, 0
    first_insolvent = None
    negative_peaks = {}
    hourly = []
    previous_hour = None
    for index, item in enumerate(items):
        hour = _utc_hour(item.get("time"))
        if hour is None or hour != previous_hour:
            hourly.append(index)
        previous_hour = hour
        value = float(item["value"])
        if not math.isfinite(value):
            continue
        if value < low:
            low, low_index = value, index
        if value > high:
            high, high_index = value, index
        if peak <= 0 or value > peak:
            peak, peak_index = value, index
        drawdown = (value / peak - 1.0) * 100.0 if peak > 0 else 0.0
        if drawdown < worst:
            worst, worst_pair = drawdown, (peak_index, index)
        saved = item.get("drawdown")
        if saved is not None and float(saved) < saved_worst:
            saved_worst, saved_index = float(saved), index
        if value <= 0 and first_insolvent is None:
            first_insolvent = index
        if value < 0:
            negative_peaks[index] = peak_index

    required.update((*worst_pair, low_index, high_index, saved_index))
    if first_insolvent is not None:
        required.update((max(0, first_insolvent - 1), first_insolvent))
    # With negative equity a missing peak can exaggerate percentage drawdown.
    # Keep each negative observation together with its actual running peak.
    for index in tuple(required):
        if index in negative_peaks and len(required) < limit:
            required.add(negative_peaks[index])
    candidates = [index for index in hourly if index not in required]
    slots = limit - len(required)
    if len(candidates) > slots:
        step = (len(candidates) - 1) / max(1, slots - 1)
        candidates = [candidates[round(index * step)] for index in range(slots)]
    for index in candidates:
        peak_index = negative_peaks.get(index, index)
        cost = 1 + int(peak_index != index and peak_index not in required)
        if len(required) + cost <= limit:
            required.update((index, peak_index))
    return sorted(required)
