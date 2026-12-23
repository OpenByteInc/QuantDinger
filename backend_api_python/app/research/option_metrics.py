"""Read-only, single-expiry option risk estimates. No forecasts or trade signals."""

import math
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

_SESSIONS = {"USStock": ("America/New_York", 16), "HKStock": ("Asia/Hong_Kong", 16), "Crypto": ("UTC", 8)}


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and 0 <= value <= 1e18 else None


def _iv(row):
    if not row:
        return None
    value = _number(row.get("iv_pct"))
    if not value or not 0.1 <= value <= 600:
        return None
    bid, ask = (_number(row.get(k)) for k in ("bid", "ask"))
    if ask is not None and bid is not None and (ask < bid or ask == 0 or bid < ask * 0.25):
        return None
    return value


def _pair(rows, spot):
    # Only average calls and puts at the same strike. Avoid a wildly inconsistent pair.
    for strike in sorted(rows, key=lambda x: (abs(x - spot), x)):
        if abs(strike / spot - 1) > 0.06:
            break
        call, put = (_iv(rows[strike].get(side)) for side in ("call", "put"))
        if call and put and max(call, put) <= min(call, put) * 1.5:
            return strike, (call + put) / 2
    return None


def _skew(rows, spot):
    wings = []
    for side, target in (("put", 0.90), ("call", 1.10)):
        candidates = [(abs(strike / spot - target), strike, iv) for strike, contracts in rows.items()
                      if (iv := _iv(contracts.get(side))) and abs(strike / spot - target) <= 0.02501]
        if not candidates:
            return {}
        wings.append(min(candidates))
    (_, low, put), (_, high, call) = wings
    if abs((low + high) / spot - 2) > 0.02501:
        return {}
    return {"downside_skew_pct_points": round(put - call, 3),
            "skew_put_strike": low, "skew_call_strike": high}


def _positioning(rows):
    result = {}
    for metric in ("volume", "open_interest"):
        totals = {}
        for side in ("call", "put"):
            points = [(value, strike) for strike, contracts in rows.items()
                      if (value := _number(contracts.get(side, {}).get(metric))) is not None]
            if not points:
                continue
            totals[side] = sum(value for value, _ in points)
            result[f"{side}_{metric}"] = round(totals[side], 6)
            if metric == "open_interest" and max(points)[0] > 0:
                result[f"{side}_oi_peak_strike"] = max(points)[1]
        if totals.get("call") and "put" in totals:
            result[f"put_call_{metric}_ratio"] = round(totals["put"] / totals["call"], 4)
    return result


def _constant_maturity(terms):
    # Interpolate in total variance, never extrapolate a nearest-expiry IV.
    for days, _, _, iv in terms:
        if days == 30:
            return iv
    for (left, _, _, iv1), (right, _, _, iv2) in zip(terms, terms[1:]):
        if 7 <= left < 30 < right <= 62:
            weight = (30 - left) / (right - left)
            return math.sqrt(((1 - weight) * left * iv1 ** 2 + weight * right * iv2 ** 2) / 30)
    return None


def observation_time(value, market, now):
    if market not in _SESSIONS or not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if at.tzinfo is None:
            return None
        at = at.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    max_age = timedelta(minutes=45) if market == "Crypto" else timedelta(days=5)
    if not now - max_age <= at <= now + timedelta(minutes=2):
        return None
    return at


def usable(summary, market, now):
    if not isinstance(summary, dict) or not observation_time(summary.get("as_of"), market, now):
        return False
    try:
        zone, hour = _SESSIONS[market]
        return datetime.combine(date.fromisoformat(summary["expiry"]), time(hour), ZoneInfo(zone)) > now
    except (KeyError, TypeError, ValueError):
        return False


def option_summary(market, chain, now):
    if not isinstance(chain, dict):
        return {}
    at = observation_time(chain.get("as_of"), market, now)
    spot = _number(chain.get("spot"))
    if not at or not spot or not chain.get("source"):
        return {}
    zone, hour = _SESSIONS[market]
    groups = defaultdict(lambda: defaultdict(dict))
    for row in chain.get("rows") or []:
        if not isinstance(row, dict) or row.get("side") not in ("put", "call"):
            continue
        strike = _number(row.get("strike"))
        if not strike or not isinstance(row.get("expiry"), str):
            continue
        contracts = groups[row["expiry"]][strike]
        key = row["side"]
        if key in contracts and contracts[key] != row:
            contracts[key] = {}
        else:
            contracts[key] = row
    terms, positioning = [], []
    for expiry, rows in groups.items():
        try:
            end = datetime.combine(date.fromisoformat(expiry), time(hour), ZoneInfo(zone))
        except ValueError:
            continue
        days = (end - at).total_seconds() / 86400
        if end <= now or not 3 <= days <= 93:
            continue
        if pair := _pair(rows, spot):
            terms.append((days, expiry, *pair))
        elif market == "USStock" and chain["source"] == "yahoo":
            # Contract counts can still be reported when the two-sided IV quotes are unusable.
            counts = _positioning(rows)
            if "put_call_open_interest_ratio" in counts or "put_call_volume_ratio" in counts:
                positioning.append((days, expiry, counts))
    if terms:
        terms.sort()
        days, expiry, strike, iv = min(terms, key=lambda term: abs(term[0] - 30))
        move = iv * math.sqrt(days / 365)
        rows = groups[expiry]
        metrics = {"atm_strike": strike, "nearest_atm_implied_volatility_pct": round(iv, 4),
                   "implied_move_pct": round(move, 3), "implied_low": round(max(0, spot * (1 - move / 100)), 6),
                   "implied_high": round(spot * (1 + move / 100), 6),
                   "scope": "one_sigma_from_option_spot_at_selected_expiry",
                   **_skew(rows, spot), **_positioning(rows)}
        if "price_basis" in chain:
            metrics["price_basis"] = chain["price_basis"]
        if iv30 := _constant_maturity(terms):
            metrics["iv_30d_pct"] = round(iv30, 4)
    elif positioning:
        days, expiry, counts = min(positioning, key=lambda term: (abs(term[0] - 30), term[0]))
        metrics = {"scope": "positioning_only", **counts}
    else:
        return {}
    return {"source": chain["source"], "source_url": chain.get("source_url"), "as_of": at.isoformat(),
            "as_of_basis": chain.get("as_of_basis", "provider"),
            "spot": spot, "spot_currency": "HKD" if market == "HKStock" else "USD",
            "expiry": expiry, "days_to_expiry": round(days, 2),
            **{key: chain[key] for key in ("spot_basis", "open_interest_unit",
                                           "open_interest_delay_hours", "volume_window_hours") if key in chain},
            **metrics}


def session_day(market, summary):
    return datetime.fromisoformat(summary["as_of"]).astimezone(ZoneInfo(_SESSIONS[market][0])).date()


def with_iv_history(summary, daily_ivs):
    """Input has one prior observation per day from the same symbol, source and method."""
    if not (iv := summary.get("iv_30d_pct")):
        return summary
    values = [value for raw in daily_ivs if (value := _number(raw)) and value <= 600]
    result = {**summary, "iv_history_days": len(values)}
    if len(values) >= 60:
        result["iv_percentile_1y"] = round(100 * sum(v < iv for v in values) / len(values), 2)
    return result
