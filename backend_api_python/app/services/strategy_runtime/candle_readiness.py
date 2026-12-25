"""Keep live signal progress behind confirmed, current market data."""

from datetime import datetime, timedelta, timezone

import pandas as pd

from app.data_sources.candle_calendar import completed_candle_open
from app.data_sources.base import timeframe_seconds
from app.services.market_schedule import (
    equity_data_market, equity_bar_session_date, equity_daily_bar_cutoff,
    equity_weekly_bar_cutoff, equity_intraday_bar_open,
)


def expected_bar(member, frequency, now=None, frame=None):
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    market = equity_data_market(str(member.get("market") or "Crypto"), member)
    seconds = timeframe_seconds(frequency)
    if market in {"USStock", "HKStock", "CNStock", "AStock"}:
        if seconds == 86400:
            return equity_daily_bar_cutoff(market, current)
        if seconds == 604800:
            return equity_weekly_bar_cutoff(market, current)
        return equity_intraday_bar_open(market, seconds, current)
    venue = str(member.get("exchange_id") or "")
    if not venue and market.lower() in {"crypto", "cryptocurrency"} and frame is not None and not frame.empty:
        origin = int(pd.Timestamp(frame.index[-1]).timestamp()) % seconds
        stamp = int((current.timestamp() - origin) // seconds) * seconds + origin - seconds
    else:
        stamp = completed_candle_open(current.timestamp(), frequency, venue, str(member.get("market_type") or "spot"))
    return pd.Timestamp(datetime.fromtimestamp(stamp, timezone.utc)).tz_localize(None)


def frame_is_current(frame, member, frequency, now=None):
    if frame is None or frame.empty:
        return False
    expected = expected_bar(member, frequency, now, frame)
    return frame_covers_bar(frame, member, frequency, expected)


def frame_covers_bar(frame, member, frequency, expected):
    if frame is None or frame.empty:
        return False
    latest = pd.Timestamp(frame.index[-1])
    if latest.tzinfo is not None:
        latest = latest.tz_convert("UTC").tz_localize(None)
    market = equity_data_market(str(member.get("market") or "Crypto"), member)
    if market in {"USStock", "HKStock", "CNStock", "AStock"} and timeframe_seconds(frequency) >= 86400:
        actual_day = equity_bar_session_date(latest, market)
        expected_day = equity_bar_session_date(expected, market)
        if timeframe_seconds(frequency) == 604800:
            return actual_day.isocalendar()[:2] == expected_day.isocalendar()[:2]
        return actual_day == expected_day
    return latest == expected


def daily_pool_exclusions(bundles, candidates, ready, active, now):
    """Keep unready candidates out of daily signals without bypassing exposure checks."""
    markets = {item.get("market") for item in candidates}
    if len(markets) != 1 or not markets <= {"HKStock", "USStock"} or "1d" not in bundles:
        return frozenset()
    market = next(iter(markets))
    expected = expected_bar(candidates[0], "1d", now)
    day = equity_bar_session_date(expected, market)
    missing = set()
    warming = set()
    for member in candidates:
        key = member["key"]
        frame = bundles["1d"].get(key)
        if frame is None or frame.empty:
            missing.add(key)
        elif key not in ready:
            warming.add(key)
        elif equity_bar_session_date(frame.index[-1], market) < day:
            missing.add(key)
    # Leave the normal all-symbol check in charge of exposed names and feed outages.
    unavailable = len(warming) + len(missing)
    if active & missing or unavailable > max(1, len(candidates) // 10) or unavailable * 2 >= len(candidates):
        return frozenset(warming - active)
    return frozenset((warming | missing) - active)


def signal_bar_targets(candidates, frequency, frames, now=None):
    current = now or datetime.now(timezone.utc)
    return tuple(
        (str(member["key"]), str(expected_bar(member, frequency, current, frames.get(str(member["key"])))))
        for member in candidates
    )


def runtime_frames_ready(bundles, candidates, now=None):
    if not bundles or not candidates:
        return False
    current = now or datetime.now(timezone.utc)
    # A clock boundary is not a provider finality acknowledgement. Delay
    # evaluation briefly, without advancing the processed-bar watermark.
    eligible = current - timedelta(seconds=2)
    for frequency, frames in bundles.items():
        for member in candidates:
            frame = frames.get(str(member["key"]))
            if not frame_is_current(frame, member, frequency, current):
                return False
            if expected_bar(member, frequency, eligible, frame) != expected_bar(member, frequency, current, frame):
                return False
    return True


def candles_settling(candidates, frequency, frames, now=None):
    current = now or datetime.now(timezone.utc)
    return signal_bar_targets(candidates, frequency, frames, current) != signal_bar_targets(
        candidates, frequency, frames, current - timedelta(seconds=2)
    )


def missing_bar_failure(bundles, candidates, primary, frequency, now=None):
    """Attribute an incomplete bundle to the first missing instrument and interval."""
    from app.data_sources.errors import classify_market_data_failure

    current = now or datetime.now(timezone.utc)
    missing = [
        (member, tf) for tf, batch in bundles.items() for member in candidates
        if not frame_is_current(batch.get(str(member["key"])), member, tf, current)
    ]
    member, interval = missing[0] if missing else (primary, frequency)
    detail = ""
    if missing:
        frame = bundles[interval].get(str(member["key"]))
        actual = str(frame.index[-1]) if frame is not None and not frame.empty else "none"
        expected = expected_bar(member, interval, current, frame)
        detail = f"; expected_open_utc={expected}, last_open={actual}"
    return classify_market_data_failure(
        "Incomplete K-line history: latest closed candle is not ready; "
        + ", ".join(f"{item['key']}@{tf}" for item, tf in missing[:10]) + detail,
        exchange_id=str(member.get("exchange_id") or ""),
        market_type=str(member.get("market_type") or ""),
        symbol=str(member.get("symbol") or ""), timeframe=interval,
    )


class BarRetry:
    """Retry a just-closed bar promptly, then space out reads of the same gap."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.target = None
        self.attempts = 0

    def delay(self, target, poll, market):
        if target != self.target:
            self.reset()
            self.target = target
        self.attempts += 1
        if market in {"Forex", "Futures"}:
            return min(30.0, poll * 2 ** min(5, self.attempts - 1))
        return min(poll, 2 ** min(5, self.attempts - 1))
