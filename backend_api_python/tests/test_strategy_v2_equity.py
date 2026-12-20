import sys

import pandas as pd
import pytest
from types import SimpleNamespace

from app.services.strategy_v2.data import MultiAssetDataPortal
from app.services.strategy_v2.equity import prepare_frame, fees
from app.services.strategy_v2.equity_data import restore_raw_history
from app.services.strategy_v2.runtime import MultiAssetSimulationBroker, OrderIntent, StrategyV2BacktestRunner
from app.services.strategy_v2.snapshot import MarketDataSnapshotStore
from app.services.strategy_v2.protection import ProtectionSpec


def frame(symbol, prices, *, index=None, lot=None, **columns):
    raw = pd.DataFrame({"open": prices, "high": prices, "low": prices, "close": prices,
                        "volume": 100000.0, **columns},
                       index=index if index is not None else pd.date_range("2026-01-05", periods=len(prices), freq="D"))
    return prepare_frame(raw, *symbol.split(":", 1), board_lot=lot)


def setup(symbol, data, capital=100000):
    return (MultiAssetSimulationBroker(initial_capital=capital, commission=0, slippage=0),
            MultiAssetDataPortal({symbol: data}))


def submit(broker, portal, symbol, index, quantity, kind="quantity"):
    timestamp = portal.timestamps[index]
    portal.set_clock(timestamp, include_current=False)
    broker.apply_equity_actions(portal, timestamp)
    return broker.execute([OrderIntent(symbol=symbol, kind=kind, value=quantity)], portal, timestamp)


@pytest.mark.parametrize("symbol,lot,requested,expected", [
    ("CNStock:600000.SH", None, 255, 200),
    ("CNStock:688001.SH", None, 255, 255),
    ("CNStock:688001.SH", None, 199, 0),
    ("CNStock:920001.BJ", None, 105, 105),
    ("HKStock:00700.HK", 500, 799, 500),
    ("USStock:AAPL", None, 12.7, 12),
])
def test_market_quantity_rules(symbol, lot, requested, expected):
    data = frame(symbol, [10, 10], lot=lot)
    broker, portal = setup(symbol, data)
    submit(broker, portal, symbol, 0, requested)
    assert sum(e["quantity"] for e in broker.executions) == expected


def test_hk_never_assumes_one_share_when_lot_is_unknown():
    with pytest.raises(ValueError, match="equityBoardLotMissing"):
        frame("HKStock:00700.HK", [10])


@pytest.mark.parametrize('symbol,closed,opened,lot', [
    ('CNStock:600498', '2026-01-05 03:30', '2026-01-05 05:30', None),
    ('HKStock:00700.HK', '2026-01-05 04:30', '2026-01-05 05:30', 100),
    ('USStock:AAPL', '2026-01-05 13:30', '2026-01-05 14:30', None),
    ('USStock:AAPL', '2026-01-05 21:30', '2026-01-06 14:30', None),
    ('USStock:AAPL', '2026-01-10 14:30', '2026-01-12 14:30', None),
])
def test_intraday_equity_waits_for_trading_session(symbol, closed, opened, lot):
    data = frame(symbol, [10, 11], index=pd.to_datetime([closed, opened]), lot=lot)
    portal = MultiAssetDataPortal({symbol: data}, driving_frequency='1h')
    broker = MultiAssetSimulationBroker(initial_capital=100000, commission=0, slippage=0)
    order = OrderIntent(symbol=symbol, kind='quantity', value=100, attempts=4)
    pending = broker.execute([order], portal, portal.timestamps[0])

    assert not broker.executions
    assert pending == [order]
    assert broker.order_ledger[-1]['statusReason'] == 'equity_market_closed'
    assert not broker.execute(pending, portal, portal.timestamps[1])
    assert len(broker.executions) == 1
    assert broker.executions[0]['price'] == 11


def test_t_plus_one_applies_to_sell_and_releases_next_local_day():
    symbol = "CNStock:600000.SH"
    index = pd.to_datetime(["2026-01-05 01:30", "2026-01-05 02:30", "2026-01-06 01:30"])
    broker, portal = setup(symbol, frame(symbol, [10, 10, 10], index=index))
    submit(broker, portal, symbol, 0, 200)
    deferred = submit(broker, portal, symbol, 1, 0, "target_quantity")
    assert len(deferred) == 1
    assert broker.order_ledger[-1]["statusReason"] == "t_plus_one"
    assert broker.portfolio.positions[symbol].amount == 200
    submit(broker, portal, symbol, 2, 0, "target_quantity")
    assert symbol not in broker.portfolio.positions


def test_today_buys_do_not_lock_yesterday_shares():
    symbol = "CNStock:600000.SH"
    data = frame(symbol, [10, 10, 10], index=pd.to_datetime(["2026-01-05 01:30", "2026-01-06 01:30", "2026-01-06 02:30"]))
    broker, portal = setup(symbol, data)
    submit(broker, portal, symbol, 0, 200)
    submit(broker, portal, symbol, 1, 100)
    submit(broker, portal, symbol, 2, 0, "target_quantity")
    assert broker.portfolio.positions[symbol].amount == 100


@pytest.mark.parametrize("symbol,lot", [("HKStock:00700.HK", 100), ("USStock:AAPL", None)])
def test_hk_and_us_allow_same_day_close(symbol, lot):
    broker, portal = setup(symbol, frame(symbol, [10, 10], lot=lot))
    submit(broker, portal, symbol, 0, 100)
    submit(broker, portal, symbol, 0, 0, "target_quantity")
    assert not broker.portfolio.positions


def test_split_is_idempotent_updates_cost_and_closes_odd_remainder():
    symbol = "HKStock:00700.HK"
    data = frame(symbol, [10, 20, 20], lot=100, split_ratio=[1, 0.5, 1])
    broker, portal = setup(symbol, data)
    submit(broker, portal, symbol, 0, 100)
    broker.apply_equity_actions(portal, portal.timestamps[1])
    broker.apply_equity_actions(portal, portal.timestamps[1])
    position = broker.portfolio.positions[symbol]
    assert position.amount == 50 and position.avg_cost == 20
    submit(broker, portal, symbol, 2, 0, "target_quantity")
    assert not broker.portfolio.positions
    assert broker.closed_trades[0]["gross_profit"] == 0
    runner = object.__new__(StrategyV2BacktestRunner)
    runner.broker = broker
    runner.portal = portal
    assert runner._reconcile()["passed"]


def test_dividend_entitlement_not_spendable_until_payment_even_after_sale():
    symbol = "USStock:AAPL"
    dates = pd.date_range("2026-01-05", periods=4, freq="D")
    data = frame(symbol, [10, 9, 9, 9], index=dates, cash_dividend=[0, 1, 0, 0],
                 dividend_pay_time=[0, dates[3].timestamp(), 0, 0])
    broker, portal = setup(symbol, data, capital=1000)
    submit(broker, portal, symbol, 0, 100)
    broker.apply_equity_actions(portal, dates[1])
    assert broker.dividend_receivable == 100
    assert broker.portfolio.available_cash == 0
    assert broker.mark_to_market(portal, dates[1]) == 1000
    submit(broker, portal, symbol, 2, 0, "target_quantity")
    assert broker.portfolio.available_cash == 900
    broker.apply_equity_actions(portal, dates[3])
    broker.mark_to_market(portal, dates[3])
    assert broker.portfolio.available_cash == 1000
    assert broker.dividend_receivable == 0
    runner = object.__new__(StrategyV2BacktestRunner)
    runner.broker = broker
    runner.portal = portal
    assert runner._reconcile()["passed"]


def test_history_adjusts_only_actions_already_effective_and_fills_are_raw():
    symbol = "USStock:AAPL"
    data = frame(symbol, [100, 102, 51, 50], split_ratio=[1, 1, 2, 1], cash_dividend=[0, 0, 0, 1])
    portal = MultiAssetDataPortal({symbol: data})
    portal.set_clock(data.index[1], include_current=True)
    assert portal.history(symbol, count=10, fields=["close"])["close"].tolist() == [100, 102]
    portal.set_clock(data.index[2], include_current=False)
    assert portal.history(symbol, count=10, fields=["close"])["close"].tolist() == [50, 51]
    assert portal.current(symbol) == 51
    assert portal.bar_at(symbol, data.index[0])["close"] == 100
    portal.set_clock(data.index[3], include_current=True)
    assert portal.history(symbol, count=10)["close"].iloc[-2] == pytest.approx(50)


def test_raw_restore_includes_future_splits_and_preserves_dividend():
    dates = pd.date_range("2026-01-05", periods=3, tz="America/New_York")
    daily = pd.DataFrame({"Open": [25, 24, 24], "High": [25, 24, 24], "Low": [25, 24, 24],
                          "Close": [25, 24, 24], "Volume": [400, 400, 400],
                          "Dividends": [0, 1, 0], "Stock Splits": [0, 0, 4]}, index=dates)
    raw = restore_raw_history(daily.iloc[:2], daily, "USStock")
    assert raw.close.tolist() == [100, 96]
    assert raw.volume.tolist() == [100, 100]
    assert raw.cash_dividend.tolist() == [0, 4]


def test_zero_volume_and_short_sale_are_not_filled():
    symbol = "USStock:AAPL"
    broker, portal = setup(symbol, frame(symbol, [10, 10], volume=[0, 100000]))
    submit(broker, portal, symbol, 0, 10)
    assert not broker.executions
    submit(broker, portal, symbol, 1, -10)
    assert not broker.executions
    assert broker.order_ledger[-1]["statusReason"] == "equity_short_borrow_unavailable"


def test_hk_full_budget_reserves_taxes_and_preserves_whole_lots():
    symbol = "HKStock:00700.HK"
    broker, portal = setup(symbol, frame(symbol, [10], lot=100), capital=10000)
    submit(broker, portal, symbol, 0, 1, "target_percent")
    assert broker.portfolio.positions[symbol].amount == 900
    assert broker.portfolio.available_cash >= 0
    assert broker.executions[0]["fee_components"]["stamp"] == 9


def test_fee_effective_dates_and_stamp_side():
    assert fees("CNStock:600000.SH", 100, 10, "2026-01-05", 0)["stamp"] == 0
    assert fees("CNStock:600000.SH", -100, 10, "2026-01-05", 0)["stamp"] == 0.5
    assert fees("HKStock:00700.HK", 100, 10, "2023-11-16", 0)["stamp"] == 2
    assert fees("HKStock:00700.HK", 100, 10, "2023-11-17", 0)["stamp"] == 1
    assert fees("HKStock:00700.HK", 100, 10, "2025-06-27", 0)["settlement"] == 2
    assert fees("HKStock:00700.HK", 100, 10, "2025-06-30", 0)["settlement"] == 0.04


def test_snapshots_preserve_actions_and_trading_rules(tmp_path):
    data = frame("HKStock:00700.HK", [10, 5], lot=500, split_ratio=[1, 2])
    store = MarketDataSnapshotStore(tmp_path)
    restored = store.load(store.save(data)["snapshotId"])
    expected = data.astype(float).reindex(columns=restored.columns)
    expected.index = expected.index.as_unit("ns")
    pd.testing.assert_frame_equal(restored, expected, check_freq=False)


@pytest.mark.skipif(sys.platform != "linux", reason="Strategy execution requires Linux network isolation")
def test_end_to_end_split_dividend_trade_and_audit():
    symbol = "USStock:AAPL"
    data = frame(symbol, [10, 5, 4.5], split_ratio=[1, 2, 1], cash_dividend=[0, 0, 0.5])
    code = '''
def initialize(context):
    g.step = 0
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1d")

def before_trading_start(context, data):
    if g.step == 0:
        order_target("USStock:AAPL", 100)
    elif g.step == 2:
        order_target("USStock:AAPL", 0)
    g.step += 1

def handle_data(context, data):
    pass
'''
    from app.services.strategy_v2.sandbox import run_strategy_backtest_isolated

    result = run_strategy_backtest_isolated(
        code=code, frames={symbol: data}, frequency_frames=None, initial_capital=1000,
        params=None, leverage_enabled=False, leverage=1, commission=0, slippage=0,
    )
    assert result["finalEquity"] == 1000
    assert result["dividendReceivable"] == 100
    assert [e["quantity"] for e in result["executions"]] == [100, 200]
    assert result["maxDrawdown"] == 0
    assert result["audit"]["passed"]
    assert result["attribution"]["symbols"][0]["dividendIncome"] == 100


def test_dividend_does_not_trigger_mechanical_stop_loss():
    symbol = "USStock:AAPL"
    data = frame(symbol, [10, 9], cash_dividend=[0, 1])
    broker, portal = setup(symbol, data)
    order = OrderIntent(symbol, "quantity", 100, protection=ProtectionSpec(stop_loss_pct=0.05))
    broker.execute([order], portal, data.index[0])
    broker.apply_equity_actions(portal, data.index[1])
    assert broker.process_protections(portal, data.index[1]) == []
    assert broker.portfolio.positions[symbol].amount == 100


def test_t_plus_one_protection_is_deferred_until_available():
    symbol = "CNStock:600000.SH"
    data = frame(symbol, [10, 8], low=[8, 8])
    broker, portal = setup(symbol, data)
    order = OrderIntent(symbol, "quantity", 100, protection=ProtectionSpec(stop_loss_pct=0.05))
    broker.execute([order], portal, data.index[0])
    broker.process_protections(portal, data.index[0])
    assert broker.portfolio.positions[symbol].amount == 100
    broker.apply_equity_actions(portal, data.index[1])
    broker.process_protections(portal, data.index[1])
    assert not broker.portfolio.positions


def test_explicit_fractional_us_rule_and_reverse_split_residual():
    symbol = "USStock:AAPL"
    data = frame(symbol, [10, 100], board_lot=[0.001, 0.001], minimum_buy=[0.001, 0.001], split_ratio=[1, 0.1])
    broker, portal = setup(symbol, data)
    submit(broker, portal, symbol, 0, 1.123)
    submit(broker, portal, symbol, 1, 0, "target_quantity")
    assert not broker.portfolio.positions
    assert broker.closed_trades[0]["gross_profit"] == pytest.approx(0)


def test_default_backtest_loader_preserves_raw_basis_and_daily_labels(monkeypatch):
    from app.services.strategy_v2 import equity_data
    import yfinance
    dates = pd.date_range("2026-01-05", periods=5, tz="America/New_York")
    daily = pd.DataFrame({"Open": 10.0, "High": 10.0, "Low": 10.0, "Close": 10.0,
                          "Volume": 10000.0, "Dividends": 0.0, "Stock Splits": 0.0}, index=dates)
    requests = []
    def history(**kwargs):
        requests.append(kwargs)
        return daily.copy()
    monkeypatch.setattr(yfinance, "Ticker", lambda symbol: SimpleNamespace(history=history))
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_args: pd.Timestamp("2026-01-10"))
    monkeypatch.setattr(equity_data, "_equity_cache", SimpleNamespace(get=lambda key: None, put=lambda *args: None))
    result = equity_data.load_backtest_frame("USStock", "AAPL", "1d", pd.Timestamp("2026-01-05"), pd.Timestamp("2026-01-09"))
    assert len(result) == 5
    assert (result.index.hour == 0).all()
    assert result.equity_model.eq(1).all()
    assert requests[0]["auto_adjust"] is False
    assert requests[0]["actions"] is True


def test_missing_actions_never_fall_back_to_adjusted_execution():
    daily = pd.DataFrame({"Open": [10], "High": [10], "Low": [10], "Close": [10], "Volume": [1000]},
                         index=pd.date_range("2026-01-05", periods=1))
    with pytest.raises(ValueError, match="equityActionsUnavailable"):
        restore_raw_history(daily, daily, "USStock")


@pytest.mark.parametrize("market,symbol", [("USStock", "IPO"), ("CNStock", "600000.SH")])
def test_short_raw_history_is_validated_by_actual_pre_start_warmup(monkeypatch, market, symbol):
    from app.services.strategy_v2 import equity_data
    from app.services.strategy_v2.readiness import warmup_shortfalls, validate_warmup
    import yfinance
    dates = pd.bdate_range("2026-01-09", "2026-10-15", tz="America/New_York" if market == "USStock" else "Asia/Shanghai")
    daily = pd.DataFrame({"Open": 10.0, "High": 10.0, "Low": 10.0, "Close": 10.0,
                          "Volume": 10000.0, "Dividends": 0.0, "Stock Splits": 0.0}, index=dates)
    monkeypatch.setattr(yfinance, "Ticker", lambda _: SimpleNamespace(history=lambda **kw: daily.copy()))
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_: pd.Timestamp("2026-12-05"))
    monkeypatch.setattr(equity_data, "_equity_cache", SimpleNamespace(get=lambda _: None, put=lambda *args: None))
    result = equity_data.load_backtest_frame(market, symbol, "1d", "2025-11-01", "2026-10-15")
    frames = {"1d": {f"{market}:{symbol}": result}}
    validate_warmup(frames, 60, "2026-04-15")
    shortfalls = warmup_shortfalls(frames, 100, "2026-04-15")
    assert len(shortfalls) == 1
    assert 60 <= shortfalls[0]["count"] < 100
    assert len(result) > 100  # Replay bars must not make up missing warmup bars.
    with pytest.raises(ValueError, match="insufficientWarmupData"):
        validate_warmup(frames, 100, "2026-04-15")


def test_raw_history_with_missing_end_still_blocks_backtest(monkeypatch):
    from app.services.strategy_v2 import equity_data
    import yfinance
    daily = pd.DataFrame({"Open": 10.0, "High": 10.0, "Low": 10.0, "Close": 10.0,
                          "Volume": 10000.0, "Dividends": 0.0, "Stock Splits": 0.0},
                         index=pd.bdate_range("2026-01-09", "2026-02-01", tz="America/New_York"))
    monkeypatch.setattr(yfinance, "Ticker", lambda _: SimpleNamespace(history=lambda **kw: daily.copy()))
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_: pd.Timestamp("2026-12-05"))
    monkeypatch.setattr(equity_data, "_equity_cache", SimpleNamespace(get=lambda _: None, put=lambda *args: None))
    with pytest.raises(ValueError, match="equityRawDataUnavailable:IPO"):
        equity_data.load_backtest_frame("USStock", "IPO", "1d", "2025-11-01", "2026-10-15")


@pytest.mark.parametrize("market,zone", [("USStock", "America/New_York"), ("HKStock", "Asia/Hong_Kong")])
def test_daily_backtest_skips_empty_sessions_without_resetting_warmup(monkeypatch, market, zone):
    from app.services.strategy_v2 import equity_data
    from app.services.strategy_v2.readiness import validate_warmup
    import yfinance

    dates = pd.bdate_range("2026-01-05", periods=7, tz=zone)
    daily = pd.DataFrame({"Open": 10., "High": 10., "Low": 10., "Close": 10., "Volume": 100.,
                          "Dividends": 0., "Stock Splits": 0.}, index=dates)
    daily.loc[dates[1], ["Open", "High", "Low", "Close", "Volume"]] = float("nan")
    daily.loc[dates[3], ["Open", "High", "Low", "Close", "Volume"]] = 0.
    daily = daily.drop(dates[4])
    monkeypatch.setattr(yfinance, "Ticker", lambda _: SimpleNamespace(history=lambda **kw: daily.copy()))
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_: pd.Timestamp("2026-01-15"))
    symbol = "TEST" if market == "USStock" else "09636.HK"
    result = equity_data._fetch_raw_frame(market, symbol, "1d", "2026-01-04", "2026-01-14")
    expected = dates.tz_localize(None) if market == "USStock" else dates.tz_convert(None)
    assert result.index.equals(expected[[0, 2, 5, 6]])
    frames = {"1d": {f"{market}:{symbol}": result}}
    validate_warmup(frames, 3, expected[6])
    with pytest.raises(ValueError, match="insufficientWarmupData"):
        validate_warmup(frames, 4, expected[6])


def test_daily_portfolio_defers_missing_and_suspended_sessions(monkeypatch):
    from app.services.strategy_v2 import equity_data

    dates = pd.bdate_range("2026-01-05", periods=4)
    symbol, other = "USStock:AAPL", "USStock:MSFT"
    raw = pd.DataFrame({name: [10., 0., 11., 12.] for name in ("open", "high", "low", "close")}, index=dates)
    raw["volume"] = [100., 0., 100., 100.]
    raw["split_ratio"], raw["cash_dividend"] = 1., 0.
    raw["is_suspended"] = [False, False, True, False]
    adapter = SimpleNamespace(get_raw_equity_history=lambda *_: raw.copy())
    monkeypatch.setattr(equity_data.market_data, "resolve", lambda *_: adapter)
    monkeypatch.setattr(equity_data.market_data, "prefix", lambda *_: "test")
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_: dates[-1])
    monkeypatch.setattr(equity_data, "_equity_cache", SimpleNamespace(put=lambda *args: None))
    data = equity_data.load_backtest_frame("USStock", "AAPL", "1d", dates[0], dates[-1], refresh=True)
    portal = MultiAssetDataPortal({symbol: data, other: frame(other, [20.] * 4, index=dates)})
    broker = MultiAssetSimulationBroker(initial_capital=100000, commission=0, slippage=0)
    pending = submit(broker, portal, symbol, 1, 10)
    assert broker.order_ledger[-1]["statusReason"] == "no_price"
    assert portal.bar_at(other, dates[1])["open"] == 20
    portal.set_clock(dates[2], include_current=False)
    pending = broker.execute(pending, portal, dates[2])
    assert broker.order_ledger[-1]["statusReason"] == "suspended"
    assert not broker.executions
    portal.set_clock(dates[3], include_current=False)
    assert not broker.execute(pending, portal, dates[3])
    assert [fill["price"] for fill in broker.executions] == [12.]


@pytest.mark.parametrize("column,value", [("split_ratio", 2.), ("cash_dividend", 1.), ("volume", 12.), ("close", 10.)])
def test_daily_placeholders_cannot_hide_actions_volume_or_partial_prices(column, value):
    from app.services.strategy_v2.equity_data import validate_frame

    raw = pd.DataFrame({name: [10., 0., 10.] for name in ("open", "high", "low", "close", "volume")},
                       index=pd.bdate_range("2026-01-05", periods=3))
    raw["split_ratio"], raw["cash_dividend"] = 1., 0.
    raw.loc[raw.index[1], column] = value
    with pytest.raises(ValueError, match="invalidCandles"):
        validate_frame(raw, daily=True)


def test_daily_placeholder_filter_preserves_action_dates_and_rejects_empty_history():
    from app.services.strategy_v2.equity_data import validate_frame

    raw = pd.DataFrame(10., index=pd.bdate_range("2026-01-05", periods=3),
                       columns=["open", "high", "low", "close", "volume"])
    raw["suspended"] = [True, True, False]
    raw["volume"] = [0., 0., 10.]
    raw["cash_dividend"] = [0., 1., 0.]
    result = validate_frame(raw, daily=True)
    assert result.index.equals(raw.index[1:])
    assert result.cash_dividend.tolist() == [1., 0.]
    assert result.suspended.tolist() == [1., 0.]
    with pytest.raises(ValueError, match="invalidCandles"):
        validate_frame(raw.iloc[:1], daily=True)
    raw.loc[raw.index[0], ["open", "high", "low", "close"]] = 0.
    with pytest.raises(ValueError, match="invalidCandles"):
        validate_frame(raw)


@pytest.mark.parametrize("bad_price_in_replay", [False, True])
def test_later_missing_price_does_not_discard_later_split(monkeypatch, bad_price_in_replay):
    from app.services.strategy_v2 import equity_data
    import yfinance
    daily = pd.DataFrame({"Open": [5.0, 5.0], "High": [5.0, 5.0], "Low": [5.0, 5.0],
                          "Close": [float("nan") if bad_price_in_replay else 5.0, float("nan")],
                          "Volume": [2000.0, 2000.0], "Dividends": [0.0, 0.0], "Stock Splits": [0.0, 2.0]},
                         index=pd.DatetimeIndex(["2026-01-05", "2026-12-04"], tz="America/New_York"))
    monkeypatch.setattr(yfinance, "Ticker", lambda _: SimpleNamespace(history=lambda **kw: daily.copy()))
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_: pd.Timestamp("2026-12-05"))
    monkeypatch.setattr(equity_data, "_equity_cache", SimpleNamespace(get=lambda _: None, put=lambda *args: None))
    if bad_price_in_replay:
        with pytest.raises(ValueError, match="equityInputInvalid:nonfinite_prices"):
            equity_data.load_backtest_frame("USStock", "ETF", "1d", "2026-01-05", "2026-01-05")
    else:
        result = equity_data.load_backtest_frame("USStock", "ETF", "1d", "2026-01-05", "2026-01-05")
        assert len(result) == 1
        assert result.iloc[0]["close"] == 10.0
        assert result.iloc[0]["volume"] == 1000.0


def test_history_starting_after_replay_has_distinct_diagnostic(monkeypatch):
    from app.services.strategy_v2 import equity_data
    import yfinance
    daily = pd.DataFrame({"Open": 10.0, "High": 10.0, "Low": 10.0, "Close": 10.0,
                          "Volume": 10000.0, "Dividends": 0.0, "Stock Splits": 0.0},
                         index=pd.DatetimeIndex(["2026-12-04"], tz="Asia/Hong_Kong"))
    monkeypatch.setattr(yfinance, "Ticker", lambda _: SimpleNamespace(history=lambda **kw: daily.copy()))
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_: pd.Timestamp("2026-12-05"))
    monkeypatch.setattr(equity_data, "_equity_cache", SimpleNamespace(get=lambda _: None, put=lambda *args: None))
    with pytest.raises(equity_data.EquityHistoryNotStartedError) as exc:
        equity_data.load_backtest_frame("HKStock", "00501.HK", "1d", "2025-11-01", "2026-10-15")
    assert exc.value.first_available == "2026-12-03T16:00:00"


def test_open_position_fee_drag_reconciles_attribution():
    symbol = "HKStock:00700.HK"
    data = frame(symbol, [10, 10], lot=100)
    broker, portal = setup(symbol, data)
    submit(broker, portal, symbol, 0, 100)
    runner = object.__new__(StrategyV2BacktestRunner)
    runner.broker = broker
    contribution = runner._attribution(100000)["symbols"][0]
    assert contribution["netContribution"] * 100000 == pytest.approx(broker.portfolio.total_value - 100000)
