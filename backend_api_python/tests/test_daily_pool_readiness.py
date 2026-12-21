"""Replay closed-session checks without calling a feed or broker."""
from datetime import datetime
from itertools import product

import pandas as pd
import pytest

from app.services.strategy_runtime.candle_readiness import daily_pool_exclusions, runtime_frames_ready


NOW = datetime.fromisoformat("2026-12-21T15:13:13+08:00")


def pool(market, symbols):
    return [dict(key=f"{market}:{symbol}", market=market, symbol=symbol, market_type="spot")
            for symbol in symbols]


def bar(day, market="HKStock"):
    zone = "Asia/Hong_Kong" if market == "HKStock" else "UTC"
    idx = pd.DatetimeIndex([f"2026-12-{day}"], tz=zone).tz_convert("UTC").tz_localize(None)
    return pd.DataFrame({"close": [10.]}, index=idx)


def test_sparse_hk_pool_keeps_tradable_members_and_recovers():
    symbols = ["02825.HK", "03167.HK", "03477.HK"] + [f"{n:05}.HK" for n in range(7, 701)]
    members = pool("HKStock", symbols)
    latest = bar(18)
    daily = {m["key"]: latest for m in members}
    for member, day in zip(members[:3], (15, 11, 17)):
        daily[member["key"]] = bar(day)
    bundles = {"1d": daily}
    assert not runtime_frames_ready(bundles, members, NOW)
    excluded = daily_pool_exclusions(bundles, members, set(daily), {"HKStock:00700.HK"}, NOW)
    assert excluded == {m["key"] for m in members[:3]}
    assert runtime_frames_ready(bundles, [m for m in members if m["key"] not in excluded], NOW)
    assert len(daily) == 697
    assert not daily_pool_exclusions(bundles, members, set(daily), {"HKStock:03167.HK"}, NOW)
    daily.update(dict.fromkeys(excluded, latest))
    assert not daily_pool_exclusions(bundles, members, set(daily), set(), NOW)
    assert runtime_frames_ready(bundles, members, NOW)


@pytest.mark.parametrize("market,frequency,stale_count,exposed,skipped", [
    ("USStock", "1d", 1, False, 1),
    ("USStock", "1d", 1, True, 0),
    ("HKStock", "1d", 3, False, 0),
    ("HKStock", "1d", 10, False, 0),
    ("HKStock", "1h", 1, False, 0),
    ("Crypto", "1d", 1, False, 0),
    ("CNStock", "1d", 1, False, 0),
])
def test_unrelated_or_unsafe_data_is_not_bypassed(market, frequency, stale_count, exposed, skipped):
    members = pool(market, [f"S{i}" for i in range(10)])
    frames = {m["key"]: bar(17 if i < stale_count else 18, market) for i, m in enumerate(members)}
    active = {members[0]["key"]} if exposed else set()
    assert len(daily_pool_exclusions({frequency: frames}, members, set(frames), active, NOW)) == skipped


def test_future_bar_stays_blocked():
    members = pool("HKStock", ["00700.HK", "03167.HK", "02825.HK"])
    frames = {m["key"]: bar(18 if i else 21) for i, m in enumerate(members)}
    assert not daily_pool_exclusions({"1d": frames}, members, set(frames), set(), NOW)
    assert not runtime_frames_ready({"1d": frames}, members, NOW)


@pytest.mark.parametrize("market", ["HKStock", "USStock"])
def test_three_member_pool_checks_every_gap_and_exposure_combination(market):
    members = pool(market, ["A", "B", "C"])
    keys = [member["key"] for member in members]
    bars = {"current": bar(18, market), "stale": bar(17, market), "future": bar(21, market)}
    for states in product([*bars, "absent"], repeat=3):
        frames = {key: bars[state] for key, state in zip(keys, states) if state in bars}
        bundles = {"1d": frames}
        gaps = {key for key, state in zip(keys, states) if state in {"stale", "absent"}}
        for held in product([False, True], repeat=3):
            active = {key for key, exposed in zip(keys, held) if exposed}
            excluded = daily_pool_exclusions(bundles, members, set(frames), active, NOW)
            assert not excluded & active, (states, held)
            remaining = [m for m in members if m["key"] not in excluded]
            safe = "future" not in states and len(gaps) <= 1 and not gaps & active
            assert runtime_frames_ready(bundles, remaining, NOW) == safe, (states, held)
            if safe:
                assert excluded == gaps, (states, held)
