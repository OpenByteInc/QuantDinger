"""Exercise the allocation hook in the real sandbox with no external connections."""
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import trading_executor as runtime
from app.services.ai_investment import source
from app.services.ai_investment_runtime import InvestmentMailbox
from app.services.strategy_runtime import candle_readiness


@pytest.mark.parametrize("mode,closed,missing", [
    ("signal", False, False), ("signal", True, False), ("signal", False, True),
    ("live", False, False), ("live", True, False), ("live", False, True),
])
@pytest.mark.parametrize("manager", [False, True])
def test_runtime_only_delivers_ready_plans_in_session(monkeypatch, mode, closed, missing, manager):
    _exercise(monkeypatch, mode, closed, missing, manager)


@pytest.mark.parametrize("mode", ["signal", "live"])
@pytest.mark.parametrize("mark", [94., 112.])
def test_recovered_position_protected_before_requesting_ai(monkeypatch, mode, mark):
    _exercise(monkeypatch, mode, False, False, True, mark)


@pytest.mark.parametrize("missing", [False, True])
def test_simulator_fetches_selected_quote_in_large_pool(monkeypatch, missing):
    _exercise(monkeypatch, "signal", False, missing, True, large_pool=True)


@pytest.mark.parametrize("mode", ["signal", "live"])
def test_manager_can_allocate_without_legacy_per_symbol_limits(monkeypatch, mode):
    _exercise(monkeypatch, mode, False, False, True, automatic=True)


def _exercise(monkeypatch, mode, closed, missing, manager, mark=100., large_pool=False, automatic=False):
    a, b = "USStock:AAPL", "USStock:NVDA"
    config = dict(instruments=[a, b], market="USStock", cap=25, drawdown=10, stop=5, take=10)
    if automatic:
        config.update(drawdown=0, manager_drawdown=8, stop=0, take=0, cap=100)
    if large_pool:
        config["instruments"].extend(f"USStock:Q{chr(65 + i // 26)}{chr(65 + i % 26)}" for i in range(98))
    if manager:
        config["frequency"] = "adaptive"
        monkeypatch.setattr(InvestmentMailbox, "_quote_keys", lambda self: {b})
    code = source(config)
    now = pd.Timestamp("2026-11-25 09:00:00Z" if closed else "2026-11-25 15:00:00Z")

    class Timestamp(pd.Timestamp):
        @classmethod
        def now(cls, tz=None):
            return now.tz_convert(tz or "UTC")

    pandas_proxy = Mock(wraps=pd)
    pandas_proxy.Timestamp = Timestamp
    pandas_proxy.DataFrame = pd.DataFrame
    monkeypatch.setattr(runtime, "pd", pandas_proxy)
    monkeypatch.setattr("app.services.ai_investment_runtime.datetime", Timestamp)
    monkeypatch.setenv("BAR_CLOSE_EVENT_SCHEDULER_ENABLED", "0")
    frame = pd.DataFrame(
        dict(open=100., high=101., low=99., close=100., volume=50.),
        index=pd.date_range(end="2026-11-24", periods=120, freq="B", tz="UTC"),
    )
    candidates = [dict(key=k, market="USStock", symbol=k.split(":")[1], market_type="spot")
                  for k in config["instruments"]]
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "resolve_candidates", lambda *args, **kw: (candidates, 0))
    fetch = Mock(return_value=({"1d": dict.fromkeys(config["instruments"], frame)}, []))
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "fetch_frequency_frames", fetch)
    monkeypatch.setattr(candle_readiness, "runtime_frames_ready", lambda *args, **kw: True)
    monkeypatch.setattr(candle_readiness, "candles_settling", lambda *args, **kw: False)
    monkeypatch.setattr(runtime, "build_runtime_event_bus", Mock(return_value=Mock()))
    monkeypatch.setattr(runtime, "ensure_strategy_run", lambda **kw: SimpleNamespace(strategy_run_id=11, runtime_epoch=1))
    monkeypatch.setattr(runtime, "finish_strategy_run", Mock())
    logs = Mock()
    monkeypatch.setattr(runtime, "append_strategy_log", logs)
    store = Mock()
    store.load.return_value = {}
    monkeypatch.setattr(runtime, "RuntimeStateStore", lambda **kw: store)
    intent_service = Mock()
    intent_service.statuses_by_client_order_ids.return_value = {}
    monkeypatch.setattr(runtime, "OrderIntentService", Mock(return_value=intent_service))
    monkeypatch.setattr(runtime, "persist_cancellations", Mock())
    monkeypatch.setattr("app.services.live_trading.records.mark_live_positions", Mock())
    monkeypatch.setattr("app.services.virtual_trading.reconcile_virtual_tick", Mock(return_value=False))

    strategy = dict(id=1, user_id=1, execution_mode=mode, market_category="USStock",
                    initial_capital=1000, trading_config=dict(ai_investment=config))
    executor = runtime.TradingExecutor(external_bar_triggers=False)
    monkeypatch.setattr(executor, "_load_strategy", lambda _: strategy)
    monkeypatch.setattr(executor, "_load_source", lambda _: (1, code))
    monkeypatch.setattr(executor, "_load_schedule_timezone", lambda _: "UTC")
    leg = dict(amount=1, avg_cost=100, last_price=100)
    if mark != 100:
        leg.update(ledger_id=12, side="long")
        monkeypatch.setattr("app.services.strategy_runtime.protection_recovery.previous_protection",
                            lambda *args: {})
    monkeypatch.setattr(executor, "_positions_by_symbol", lambda *args, **kw: {a: leg})
    monkeypatch.setattr(executor, "_calculate_current_equity", lambda *args, **kw: 1000)
    monkeypatch.setattr(runtime.DataSourceFactory, "get_tickers", lambda *args, **kw: {
        key: {"last": mark, "quote_time": now.timestamp()} for key in (["AAPL"] if missing else ["AAPL", "NVDA"])
    })
    quotes = Mock(side_effect=lambda items: {
        item["key"]: mark for item in items if not missing or item["key"] == a
    })
    monkeypatch.setattr(executor, "_live_prices", quotes)
    for name in ("_register_event_subscriptions", "_mark_stopped", "_heartbeat"):
        monkeypatch.setattr(executor, name, Mock())
    cycles = iter([True, False])
    monkeypatch.setattr(executor, "_is_strategy_running", lambda *args: next(cycles))
    deliver = Mock(return_value=[] if missing else [{"symbol": b, "pct": 10, "ref": "ai-cycle-0"}])
    monkeypatch.setattr(InvestmentMailbox, "_exchange", deliver)
    submit = Mock(return_value=True)
    monkeypatch.setattr(executor, "_execute_strategy_v2_intent", submit)
    try:
        list(executor._run_strategy_loop(1))
        assert executor._last_exit_reason == {}, logs.call_args_list
        if large_pool:
            batches = [[m["key"] for m in call.args[0]] for call in quotes.call_args_list]
            assert [b] in batches and all(len(batch) == 1 for batch in batches)
        _, _, starts, end = fetch.call_args.args
        assert (end - starts["1d"]).days == (42 if manager else 10)
        assert any("Strategy runtime ready" in str(call) for call in logs.call_args_list)
        if mark != 100:
            deliver.assert_not_called()
            assert submit.call_count == 1, logs.call_args_list
            intent = submit.call_args.kwargs["intent"]
            assert intent.symbol == a and intent.value == 0
            assert ("stop_loss" if mark < 100 else "take_profit") in intent.reason
        elif closed or (missing and not manager):
            deliver.assert_not_called()
            submit.assert_not_called()
        elif missing:
            assert b in deliver.call_args.args[0]["close_only"]
            submit.assert_not_called()
        else:
            assert deliver.call_count == 1, logs.call_args_list
            assert deliver.call_args.args[0]["weights"] == {a: 10}
            assert submit.call_count == 1, logs.call_args_list
            intent = submit.call_args.kwargs["intent"]
            assert (intent.symbol, intent.value, intent.client_order_id) == (b, 0.1, "ai-cycle-0")
            if automatic:
                assert intent.protection is None or not (
                    intent.protection.stop_loss_pct or intent.protection.take_profit_pct)
            else:
                assert intent.protection.stop_loss_pct == 0.05
                assert intent.protection.take_profit_pct == 0.1
    finally:
        executor.close()
