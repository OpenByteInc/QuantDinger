"""Replay date-selected equity pools through the real strategy sandbox."""
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from app.services.backtest_replay import replay_page
from app.services.strategy_v2 import StrategyV2BacktestRunner, StrategyV2LiveSession
from app.services.strategy_v2.readiness import calendar_day_range, warmup_shortfalls
from app.services.strategy_v2.service import StrategyV2BacktestService
from app.services.strategy_v2.snapshot import MarketDataSnapshotStore


SOURCE = """
def initialize(context):
    context.set_universe(pool="rotating")
    context.subscribe(frequency="1d")
    context.set_warmup(1)

def on_rebalance(context, data):
    for stock in get_universe_stocks():
        order(stock, 100)
"""


@pytest.mark.parametrize("market,zone,symbols", [
    ("HKStock", "Asia/Hong_Kong", ("00700.HK", "02825.HK")),
    ("CNStock", "Asia/Shanghai", ("600498.SH", "600519.SH")),
    ("USStock", "UTC", ("AAPL", "NVDA")),
])
def test_inclusive_session_range_uses_members_and_open_of_each_trading_day(tmp_path, market, zone, symbols):
    members = [{"market": market, "symbol": symbol} for symbol in symbols]
    lookups = []

    def resolve_members(user, pool, *, as_of):
        lookups.append(as_of)
        return [members[0 if as_of == date(2026, 12, 21) else 1]]

    def fetch(_, symbol, frequency, start, end, **kw):
        index = pd.DatetimeIndex(["2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"],
                                 tz=zone).tz_convert("UTC").tz_localize(None)
        frame = pd.DataFrame({"open": [10., 11., 12., 13.], "high": 15., "low": 9.,
                              "close": 10., "volume": 1_000_000.}, index=index)
        return frame.loc[start:end]

    service = StrategyV2BacktestService(
        repository=SimpleNamespace(persist_run=lambda **kwargs: 81),
        universe_service=SimpleNamespace(
            list_universes=lambda user: [{"id": 7, "code": "rotating"}],
            candidate_members=lambda *args, **kwargs: members,
            resolve_members=resolve_members,
        ),
        frame_fetcher=fetch, snapshot_store=MarketDataSnapshotStore(tmp_path),
    )
    _, result = service.run(
        user_id=1, code=SOURCE, start_date=datetime(2026, 12, 21),
        end_date=datetime(2026, 12, 22, 23, 59, 59), initial_capital=100000,
        persist=True, commission=0, slippage=0,
    )
    assert lookups == [date(2026, 12, 21), date(2026, 12, 22)]
    assert [(fill["symbol"], fill["price"]) for fill in result["executions"]] == [
        (f"{market}:{symbols[0]}", 11.), (f"{market}:{symbols[1]}", 12.)]
    page = replay_page({"result": result}, f"{market}:{symbols[0]}", snapshot_store=service.snapshot_store)
    assert page["source"] == "snapshot"
    assert [bar["open"] for bar in page["candles"]] == [11., 12.]


def _frames(key, zone, days):
    index = pd.DatetimeIndex(days, tz=zone).tz_convert("UTC").tz_localize(None)
    prices = list(range(10, 10 + len(index)))
    return {key: pd.DataFrame({"open": prices, "high": 15., "low": 9., "close": prices,
                               "volume": 1_000_000.}, index=index)}


@pytest.mark.parametrize("start,end", [
    ("2026-06-01T00:00:00Z", "2026-06-02T23:59:59Z"),
    ("2026-06-01T00:00:00+08:00", "2026-06-02T23:59:59+08:00"),
    ("2026-06-01T01:30:00", "2026-06-02T08:00:00"),
    ("2026-06-01T00:00:00", "2026-06-02T00:00:01"),
])
def test_explicit_instants_are_not_shifted_again(start, end):
    assert not calendar_day_range(pd.Timestamp(start), pd.Timestamp(end))


def test_first_active_day_cannot_be_its_own_warmup():
    key = "HKStock:00700.HK"
    member = {"market": "HKStock", "key": key, "valid_from": "2026-06-01"}
    frames = _frames(key, "Asia/Hong_Kong", ["2026-05-29", "2026-06-01"])
    missing = warmup_shortfalls({"1d": frames}, 2, "2026-05-01", [member])
    assert missing == [{"symbol": key, "frequency": "1d", "count": 1, "required": 2}]


@pytest.mark.parametrize("schedule", [
    'run_weekly(rebalance, weekday=1, time="09:35")',
    'run_monthly(rebalance, monthday=1, time="09:35")',
])
def test_hk_daily_rebalance_on_local_monday_and_month_boundary(schedule):
    code = f"""
def initialize(context):
    context.set_universe(["HKStock:00700.HK"])
    context.subscribe(frequency="1d")
    {schedule}

def rebalance(context, data):
    order("HKStock:00700.HK", 100)
"""
    frames = _frames("HKStock:00700.HK", "Asia/Hong_Kong", ["2026-05-29", "2026-06-01", "2026-06-02"])
    result = StrategyV2BacktestRunner(code=code, frames=frames, initial_capital=100000, slippage=0).run()
    assert [fill["price"] for fill in result["executions"]] == [10., 11.]


@pytest.mark.parametrize("key,zone", [
    ("HKStock:00700.HK", "Asia/Hong_Kong"),
    ("CNStock:600519.SH", "Asia/Shanghai"),
    ("USStock:NVDA", "UTC"),
])
def test_close_intent_survives_restart_once_and_fills_only_at_next_available_open(key, zone):
    code = f"""
def initialize(context):
    context.set_universe(["{key}"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    order("{key}", 100)
"""
    frames = _frames(key, zone, ["2026-06-05", "2026-06-09"])
    first = {key: frames[key].iloc[:1]}
    live = StrategyV2LiveSession(code=code, frames=first, initial_capital=100000)
    orders = live.process(first)[0]
    assert len(orders) == 1
    assert not live.process(first)[0]
    restarted = StrategyV2LiveSession(code=code, frames=first, initial_capital=100000)
    restarted.restore_session_snapshot(live.session_snapshot())
    assert not restarted.process(first)[0]
    next_orders = restarted.process(frames)[0]
    assert len(next_orders) == 1
    assert next_orders[0].client_order_id != orders[0].client_order_id
    result = StrategyV2BacktestRunner(code=code, frames=frames, initial_capital=100000, slippage=0).run()
    assert [fill["price"] for fill in result["executions"]] == [11.]
