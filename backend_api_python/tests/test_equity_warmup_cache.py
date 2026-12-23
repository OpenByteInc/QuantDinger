from datetime import timedelta

import pandas as pd
import pytest

from app.data_sources.errors import MarketDataUnavailableError
from app.services.market_schedule import _calendar, equity_daily_bar_cutoff
from app.services.strategy_v2 import StrategyV2LiveSession, market_data as md
from app.services.strategy_runtime.candle_readiness import frame_covers_bar, runtime_frames_ready
from app.services.strategy_runtime.timeframes import live_history_days, live_ready_universe_symbols


@pytest.fixture(autouse=True)
def cache(monkeypatch):
    md.clear_shared_strategy_frame_cache()
    cached = {}
    monkeypatch.setattr(md._cache, "get", cached.get)
    monkeypatch.setattr(md._cache, "put", lambda key, value, *args: cached.update({key: value}))
    yield cached
    md.clear_shared_strategy_frame_cache()


def prices(end, periods=260):
    return pd.DataFrame(
        {"open": 100., "high": 101., "low": 99., "close": 100., "volume": 10.},
        index=pd.date_range(end=end, periods=periods, freq="B"),
    )


@pytest.mark.parametrize("market", ["HKStock", "USStock"])
def test_live_warmup_reuses_newly_listed_history_across_startup_clocks(monkeypatch, cache, market):
    cutoff = pd.Timestamp("2026-11-25T15:59:59")
    monkeypatch.setattr(md, "_market_bar_cutoff", lambda *a, **kw: cutoff)
    frame = prices("2026-11-25T01:30")
    rows = frame.assign(time=[int(stamp.timestamp()) for stamp in frame.index]).to_dict("records")
    calls = []
    monkeypatch.setattr(md.DataSourceFactory, "get_kline_with_diagnostics",
                        lambda **kw: (calls.append(kw) or rows, None))
    monkeypatch.setattr(md.DataSourceFactory, "get_kline", lambda **kw: calls.append(kw) or rows)
    end = pd.Timestamp("2026-11-27T14:35:00Z").to_pydatetime()
    start = end - timedelta(days=780)
    first = md.load_strategy_frame(market, "TEST", "1d", start, end, required_warmup_bars=260)
    assert len(first) == 260
    # A different worker has only the Redis cache, and a different startup clock.
    md.clear_shared_strategy_frame_cache()
    again = md.load_strategy_frame(market, "TEST", "1d", start + timedelta(minutes=2),
                                   end + timedelta(minutes=2), required_warmup_bars=260)
    pd.testing.assert_frame_equal(first, again)
    assert len(calls) == 1
    # A backtest requesting the full interval must not inherit live warmup coverage.
    with pytest.raises(MarketDataUnavailableError):
        md.load_strategy_frame(market, "TEST", "1d", start, end)
    assert len(calls) == 2


@pytest.mark.parametrize("damage", ["short", "duplicates", "nan", "zero", "infinite", "old"])
def test_warmup_cannot_count_invalid_duplicate_or_stale_history(damage):
    end = pd.Timestamp("2026-11-25")
    frame = prices(end)
    if damage == "short":
        frame = frame.iloc[1:]
    elif damage == "duplicates":
        frame = pd.concat([frame.iloc[1:], frame.iloc[[-1]]])
    elif damage in {"nan", "zero", "infinite"}:
        frame.iloc[0, 0] = {"nan": float("nan"), "zero": 0, "infinite": float("inf")}[damage]
    elif damage == "old":
        frame.index -= pd.Timedelta(days=30)
    assert not md._covers_equity_window(frame, end - pd.Timedelta(days=780), end, 86400,
                                       required_warmup_bars=260)


def test_yesterdays_data_does_not_become_current_with_enough_warmup():
    frame = prices("2026-11-24T14:30")
    assert not frame_covers_bar(frame, {"market": "USStock"}, "1d", pd.Timestamp("2026-11-25T14:30"))


@pytest.mark.parametrize("market,symbols,warmup", [
    ("HKStock", ["09636.HK"], 116),
    ("HKStock", ["09636.HK", "00700.HK"], 120),
    ("USStock", ["AAPL", "MSFT"], 120),
])
def test_live_daily_signal_uses_observed_bars_across_suspensions(monkeypatch, market, symbols, warmup):
    now = pd.Timestamp("2026-12-21T02:00:00Z").to_pydatetime()
    cutoff = equity_daily_bar_cutoff(market, now)
    monkeypatch.setattr(md, "_market_bar_cutoff", lambda *a, **kw: cutoff)
    index = _calendar(market).sessions_in_range("2026-05-01", "2026-12-18")[-warmup - 4:].tz_localize(None)
    rows = prices(index[-1], len(index)).set_axis(index)
    rows.iloc[-26] = 0
    rows.loc[index[-23], ["volume", "suspended"]] = [0, "true"]
    rows.loc[index[-20], ["volume", "is_suspended"]] = [0, 1]
    rows.loc[index[-2], ["volume", "suspended"]] = [0, "false"]
    rows = rows.drop(index[-40])
    feed = rows.assign(time=[int(stamp.timestamp()) for stamp in rows.index]).to_dict("records")
    monkeypatch.setattr(md.DataSourceFactory, "get_kline_with_diagnostics", lambda **kw: (feed, None))
    members = [{"key": f"{market}:{s}", "market": market, "symbol": s} for s in symbols]
    start = now - timedelta(days=live_history_days("1d", warmup, members))
    frames = {
        m["key"]: md.load_strategy_frame(market, m["symbol"], "1d", start, now, required_warmup_bars=warmup)
        for m in members
    }
    for frame in frames.values():
        assert frame.index.equals(index.delete([-40, -26, -23, -20]))
    code = f'''
def initialize(context):
    context.set_universe({list(frames)!r})
    context.subscribe(frequency="1d")
    context.set_warmup({warmup})

def handle_data(context, data):
    for symbol in {list(frames)!r}:
        if len(get_history(120, security_list=symbol)) == {warmup}:
            order_target_percent(symbol, 0.1)
'''
    session = StrategyV2LiveSession(code=code, frames=frames, initial_capital=100000)
    bundle = {"1d": frames}
    assert live_ready_universe_symbols(bundle, session.program.manifest, now, members) == (set(frames), [])
    assert runtime_frames_ready(bundle, members, now)
    orders, _, _ = session.process(frames)
    assert {order.symbol for order in orders} == set(frames)
    assert not session.process(frames)[0]


@pytest.mark.parametrize("volume", [0, 100, None])
def test_latest_suspended_day_cannot_advance_live_signal_until_recovery(monkeypatch, volume):
    cutoff = pd.Timestamp("2026-12-18T15:59:59")
    monkeypatch.setattr(md, "_market_bar_cutoff", lambda *a, **kw: cutoff)
    frame = prices("2026-12-18", 24)
    frame.loc[frame.index[-1], "suspended"] = True
    if volume is None:
        frame = frame.drop(columns="volume")
    else:
        frame.loc[frame.index[-1], "volume"] = volume
    monkeypatch.setattr(md._cache, "get", lambda key: frame)
    rows = frame.assign(time=[int(stamp.timestamp()) for stamp in frame.index]).to_dict("records")
    monkeypatch.setattr(md.DataSourceFactory, "get_kline_with_diagnostics", lambda **kw: (rows, None))
    args = ("HKStock", "09636.HK", "1d", frame.index[0], cutoff)
    actual = md.load_strategy_frame(*args, required_warmup_bars=20)
    assert actual.index.equals(frame.index[:-1])
    assert not frame_covers_bar(actual, {"market": "HKStock"}, "1d", cutoff)
    rows[-1].update(suspended=False, volume=100)
    resumed = md.load_strategy_frame(*args, required_warmup_bars=20)
    assert resumed.index.equals(frame.index)
    assert frame_covers_bar(resumed, {"market": "HKStock"}, "1d", cutoff)


def test_large_stock_pool_fits_count_limit_but_obeys_byte_budget(monkeypatch):
    frame = prices("2026-11-25T14:30")
    cutoff = frame.index[-1]
    monkeypatch.setattr(md, "_market_bar_cutoff", lambda *a, **kw: cutoff)
    calls = []
    monkeypatch.setattr(md, "_load_strategy_frame_uncached", lambda *a, **kw: calls.append(a) or frame)
    for _ in range(2):
        for symbol in range(697):
            md.load_strategy_frame("USStock", str(symbol), "1d", frame.index[0], cutoff)
    assert len(calls) == 697
    monkeypatch.setattr(md, "_SHARED_FRAME_CACHE_MAX_BYTES", md._frame_bytes(frame) * 2)
    md._evict_shared_frame_if_needed()
    assert len(md._shared_frames) == 2
    assert md._shared_frames_bytes <= md._SHARED_FRAME_CACHE_MAX_BYTES


@pytest.mark.parametrize("market,frequency,end", [
    ("Crypto", "1d", "2026-11-27"),
    ("USStock", "1h", "2026-11-27"),
    ("USStock", "1d", "2026-01-01"),
])
def test_warmup_policy_does_not_change_crypto_intraday_or_backtests(monkeypatch, market, frequency, end):
    monkeypatch.setattr(md, "_market_bar_cutoff", lambda *a, **kw: pd.Timestamp("2026-11-27"))
    received = []
    monkeypatch.setattr(md, "_load_strategy_frame_uncached", lambda *a, **kw: received.append(kw) or pd.DataFrame())
    md.load_strategy_frame(market, "TEST", frequency, pd.Timestamp(end) - pd.Timedelta(days=780),
                           pd.Timestamp(end), required_warmup_bars=260)
    assert "required_warmup_bars" not in received[0]
