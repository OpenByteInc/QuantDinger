"""Closed-bar features. All shifts are counts of observed bars, never calendar days."""
from __future__ import annotations

import math
from statistics import pstdev


def number(value):
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if math.isfinite(n) and not isinstance(value, bool) else None


def _ema(values, period, *, wilder=False):
    if len(values) < period:
        return []
    alpha = 1 / period if wilder else 2 / (period + 1)
    result = [sum(values[:period]) / period]
    for value in values[period:]:
        result.append(result[-1] + alpha * (value - result[-1]))
    return result


def _range_features(rows, closes):
    highs = [number(row.get("high")) for row in rows]
    lows = [number(row.get("low")) for row in rows]
    if any(h is None or l is None or not 0 < l <= c <= h for h, l, c in zip(highs, lows, closes)):
        return {}
    result = {}
    if len(rows) >= 15:
        true_ranges = [max(h, prior) - min(l, prior) for h, l, prior in zip(highs[1:], lows[1:], closes)]
        result["atr14"] = _ema(true_ranges, 14, wilder=True)[-1]
    if len(rows) >= 9:
        k = d = 50.
        for i in range(8, len(rows)):
            bottom, top = min(lows[i-8:i+1]), max(highs[i-8:i+1])
            rsv = 100 * (closes[i] - bottom) / (top - bottom) if top > bottom else 50.
            k = (2 * k + rsv) / 3
            d = (2 * d + k) / 3
        result.update(k9=k, d9=d, j9=3*k-2*d)
    pressure = cmf20(rows)
    if pressure is not None:
        result["cmf20_proxy"] = pressure
    return result


def cmf20(rows):
    if len(rows) < 20:
        return None
    total = pressure = 0.
    for row in rows[-20:]:
        h, l, c, v = (number(row.get(field)) for field in ("high", "low", "close", "volume"))
        if None in (h, l, c, v) or not 0 < l <= c <= h or v < 0:
            return None
        total += v
        if h > l:
            pressure += v * (2*c-h-l) / (h-l)
    return pressure / total if total else None


def normalized_bars(bars):
    # Inputs are already closed by the market reader or the research session calendar.
    keyed = {}
    for row in bars or ():
        if not isinstance(row, dict):
            continue
        stamp = row.get("time") or row.get("session")
        close = number(row.get("close"))
        if not stamp or close is None or close <= 0:
            continue
        keyed[stamp] = row
    return [keyed[k] for k in sorted(keyed)]


def indicators(rows):
    if not rows:
        return {}
    values = [float(r["close"]) for r in rows]
    close = values[-1]
    derived = _range_features(rows, values)
    for n in (1, 5, 20, 60, 120, 250):
        if len(values) > n:
            derived[f"change_{n}_pct"] = 100 * (close / values[-1-n] - 1)
    if len(values) >= 15:
        changes = [y-x for x, y in zip(values, values[1:])]
        up = _ema([max(c, 0) for c in changes], 14, wilder=True)[-1]
        down = _ema([max(-c, 0) for c in changes], 14, wilder=True)[-1]
        if up + down:
            derived["rsi14"] = 100 * up / (up + down)
    if len(values) >= 20:
        avg, dev = sum(values[-20:])/20, pstdev(values[-20:])
        derived.update(boll_upper20=avg+2*dev, boll_mid20=avg, boll_lower20=avg-2*dev,
                       ema20=_ema(values, 20)[-1])
        peak = 0
        trough = 0
        for value in values[-20:]:
            peak = max(peak, value)
            trough = min(trough, value / peak - 1)
        derived.update(max_drawdown_20bars_pct=-100*trough, below_high_20bars_pct=100*(1-close/peak))
    if len(values) >= 34:
        fast, slow = _ema(values, 12), _ema(values, 26)
        line = [x-y for x, y in zip(fast[-len(slow):], slow)]
        signal = _ema(line, 9)[-1]
        derived.update(macd_12_26=line[-1], signal9=signal, histogram=line[-1]-signal)
    if len(values) >= 60:
        derived["ema60"] = _ema(values, 60)[-1]
    bar = rows[-1]
    last = {field: number(bar.get(field)) for field in ("open", "high", "low", "close", "volume")}
    return {"bars": len(rows), "last_bar": bar.get("session") or bar["time"],
            "ohlcv": {k: v for k, v in last.items() if v is not None},
            **{k: float(f"{v:.9g}") for k, v in derived.items() if math.isfinite(v)}}
