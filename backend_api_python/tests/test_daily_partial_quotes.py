"""Exercise the real executor loop with a stubbed isolated strategy process."""

from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import market_schedule, trading_executor as runtime
from app.services.strategy_runtime import candle_readiness
from app.services.strategy_v2.models import InstrumentSpec, StrategyManifest, SubscriptionSpec, UniverseSpec


@pytest.mark.parametrize("market,symbols,hour", [
    ("HKStock", ["00700.HK", "00005.HK"], 2),
    ("USStock", ["AAPL", "MSFT"], 15),
])
@pytest.mark.parametrize("unavailable", ["stale", "missing", "unknown", "all", "recovered"])
@pytest.mark.parametrize("has_position", [False, True])
def test_daily_partial_quotes_skip_orders_without_blocking_other_members(monkeypatch, market, symbols, hour, unavailable, has_position):
    now = pd.Timestamp(f"2026-11-25T{hour:02d}:00:00Z")
    tick = [100.0]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.to_pydatetime().astimezone(tz or timezone.utc)

    class Timestamp(pd.Timestamp):
        @classmethod
        def now(cls, tz=None):
            return now.tz_convert(tz or "UTC")

    proxy = Mock(wraps=pd)
    proxy.Timestamp = Timestamp
    proxy.DataFrame = pd.DataFrame
    monkeypatch.setattr(runtime, "pd", proxy)
    for module in (runtime, candle_readiness, market_schedule):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: tick[0], time=lambda: now.timestamp()))
    monkeypatch.setenv("BAR_CLOSE_EVENT_SCHEDULER_ENABLED", "0")
    monkeypatch.setenv("EQUITY_QUOTE_MAX_AGE_MINUTES", "16")
    specs = tuple(InstrumentSpec(market=market, symbol=symbol, market_type="spot") for symbol in symbols)
    members = [{**spec.metadata(), "key": spec.key} for spec in specs]
    keys = [spec.key for spec in specs]
    manifest = StrategyManifest(2, "fixture", "portfolio", UniverseSpec("static", instruments=specs),
                                (SubscriptionSpec(instruments=specs),), (), warmup_bars=2)
    program = SimpleNamespace(manifest=manifest, has_handler=lambda _: False, namespace={})
    monkeypatch.setattr(runtime, "inspect_strategy_v2", lambda _: program)
    frame = pd.DataFrame({"open": 100., "high": 101., "low": 99., "close": 100., "volume": 1.},
                         index=pd.date_range("2026-11-20", "2026-11-24", freq="B"))
    frames = {key: frame for key in keys}
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "resolve_candidates", lambda *a, **kw: (members, 0))
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "fetch_frequency_frames", lambda *a, **kw: ({"1d": frames}, []))

    def quotes(*args, **kwargs):
        output = {symbols[0]: {"last": 100., "quote_time": now.timestamp(), "quote_source": "test"}}
        if unavailable == "recovered":
            return {symbol: dict(output[symbols[0]]) for symbol in symbols} if tick[0] >= 220 else {}
        if unavailable == "all":
            return {}
        if unavailable != "missing":
            output[symbols[1]] = {"last": 100., "quote_time": now.timestamp() - 1077 if unavailable == "stale" else 0,
                                  "quote_source": "test"}
        return output

    monkeypatch.setattr(runtime.DataSourceFactory, "get_tickers", quotes)
    intents = [SimpleNamespace(symbol=key, position_side="", signal_time=None, client_order_id=f"order-{i}")
               for i, key in enumerate(keys)]
    session = Mock()
    session.context.order_references.return_value = set()
    session.context.order_status_snapshot.return_value = {}
    session.evaluate_equity_risk.return_value = ([], [], "")
    session.evaluate_protections.return_value = []
    session.pending_protection_exit_symbols.return_value = set()
    session.process.return_value = (intents, [], frame.index[-1])
    session.session_snapshot.return_value = {}
    monkeypatch.setattr(runtime, "StrategyV2LiveSession", Mock(return_value=session))
    monkeypatch.setattr(runtime, "build_runtime_event_bus", Mock(return_value=Mock()))
    executor = runtime.TradingExecutor(external_bar_triggers=False)
    strategy = {"id": 1, "user_id": 1, "execution_mode": "live", "initial_capital": 1000, "market_category": market}
    positions = {keys[1]: {"amount": 1., "avg_cost": 90., "last_price": 100.}} if has_position else {}
    monkeypatch.setattr(executor, "_load_strategy", lambda _: strategy)
    monkeypatch.setattr(executor, "_load_source", lambda _: (1, "fixture"))
    monkeypatch.setattr(executor, "_load_schedule_timezone", lambda _: "UTC")
    monkeypatch.setattr(executor, "_positions_by_symbol", lambda *a, **kw: positions)
    monkeypatch.setattr(executor, "_calculate_current_equity", lambda *a, **kw: 1000.)
    monkeypatch.setattr(executor, "_register_event_subscriptions", lambda *a: None)
    monkeypatch.setattr("app.services.live_trading.records.mark_live_positions", Mock())
    monkeypatch.setattr(executor, "_mark_stopped", Mock())
    heartbeat, submit, logs = Mock(), Mock(return_value=True), Mock()
    monkeypatch.setattr(executor, "_heartbeat", heartbeat)
    monkeypatch.setattr(executor, "_execute_strategy_v2_intent", submit)
    monkeypatch.setattr(runtime, "append_strategy_log", logs)
    monkeypatch.setattr(runtime, "ensure_strategy_run", lambda **kw: SimpleNamespace(strategy_run_id=1, runtime_epoch=1))
    monkeypatch.setattr(runtime, "finish_strategy_run", Mock())
    store = Mock()
    store.load.return_value = {}
    monkeypatch.setattr(runtime, "RuntimeStateStore", lambda **kw: store)
    monkeypatch.setattr(runtime, "OrderIntentService", Mock())
    monkeypatch.setattr(runtime, "persist_cancellations", Mock())
    batches = Mock(side_effect=lambda **kw: nullcontext("batch"))
    monkeypatch.setattr(runtime, "rebalance_batch", batches)
    cycles = iter([True, True, False])
    monkeypatch.setattr(executor, "_is_strategy_running", lambda *a: next(cycles))
    try:
        for _ in executor._run_strategy_loop(1):
            tick[0] += 60
    finally:
        executor.close()
    assert not executor._last_exit_reason, logs.call_args_list
    executor._mark_stopped.assert_not_called()
    assert session.synchronize_positions.call_args.args[0] == positions
    expected_cash = (900 if unavailable == "recovered" else 0) if has_position else 1000
    assert session.synchronize_positions.call_args.kwargs["available_cash"] == expected_cash
    if unavailable == "all":
        session.process.assert_not_called()
        submit.assert_not_called()
        batches.assert_not_called()
        assert heartbeat.call_args.kwargs["status"] == "degraded"
        assert "Daily signal waiting for fresh quotes: 2/2" in str(logs.call_args_list)
    elif unavailable == "recovered":
        session.process.assert_called_once()
        assert submit.call_count == 2
        assert {call.kwargs["intent"].symbol for call in submit.call_args_list} == set(keys)
        assert "Daily signal quote requirements recovered" in str(logs.call_args_list)
        assert heartbeat.call_args.kwargs["status"] == "healthy"
    else:
        session.process.assert_called_once()
        assert session.process.call_args.kwargs["universe_members"] == keys
        assert set(session.process.call_args.args[0]) == set(keys)
        submit.assert_called_once()
        assert submit.call_args.kwargs["intent"].symbol == keys[0]
        assert submit.call_args.kwargs["current_price_override"] == 100.
        statuses = {key: value for call in session.context.update_order_statuses.call_args_list
                    for key, value in call.args[0].items()}
        assert statuses["order-1"]["status"] == "rejected"
        assert statuses["order-0"]["status"] == "submitted"
        assert heartbeat.call_args.kwargs["status"] == ("degraded" if has_position else "healthy")
        assert heartbeat.call_args.kwargs["last_error"] == ("live_price_stale" if has_position else "")
        assert ("scope=positions" in str(logs.call_args_list)) == has_position
        assert "Daily signal skipping unavailable quotes: 1/2" in str(logs.call_args_list)
        assert "Daily signal skipped 1 order intent(s)" in str(logs.call_args_list)
