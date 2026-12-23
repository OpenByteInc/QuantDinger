from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.data_sources.errors import MarketDataUnavailableError, classify_market_data_failure
from app.services import trading_executor as runtime
from app.services.strategy_runtime import candle_readiness
from app.services.strategy_runtime.cooldown import exchange_cooldown_seconds
from app.services.strategy_runtime.timeframes import load_live_frequency_frames, live_ready_universe_symbols
from app.services.strategy_v2.contract import StrategyV2ContractError
from app.services.strategy_v2.service import StrategyV2BacktestService


BTC = "Crypto:BTC/USDT@okx:swap"
ETH = "Crypto:ETH/USDT@okx:swap"
CODE = f'''
def initialize(context):
    context.set_universe(["{BTC}", "{ETH}"])
    context.subscribe(frequency="1d")
    context.set_warmup(2)

def handle_data(context, data):
    order_target_percent("{BTC}", 0.1)
'''


@pytest.fixture
def market_data():
    state = SimpleNamespace(
        now=datetime(2026, 12, 9, 12, 5, tzinfo=timezone.utc),
        failures={},
        members=[
            {"key": key, "market": "Crypto", "symbol": symbol,
             "exchange_id": "okx", "market_type": "swap"}
            for key, symbol in [(BTC, "BTC/USDT"), (ETH, "ETH/USDT")]
        ],
    )

    def fetch(_market, symbol, frequency, *_args, **_kwargs):
        member = next(member for member in state.members if member["symbol"] == symbol)
        error = state.failures.get((symbol, frequency))
        if error:
            raise MarketDataUnavailableError(classify_market_data_failure(
                error, exchange_id=member.get("exchange_id", ""), market_type=member.get("market_type", ""),
                symbol=symbol, timeframe=frequency,
            ))
        latest = candle_readiness.expected_bar(member, frequency, state.now)
        return pd.DataFrame(
            {"open": 100., "high": 101., "low": 99., "close": 100., "volume": 1000.},
            index=pd.date_range(end=latest, periods=10, freq=frequency.replace("d", "D")),
        )

    state.fetch = Mock(side_effect=fetch)
    state.service = StrategyV2BacktestService(
        repository=object(), universe_service=object(), frame_fetcher=state.fetch,
        snapshot_store=object(), instrument_rules_provider=object(),
    )
    state.manifest = SimpleNamespace(
        universe=SimpleNamespace(kind="static"), frequencies=("1d",),
        driving_frequency="1d", warmup_bars=2, fundamental_dependencies=(),
    )
    return state


def load(state):
    return load_live_frequency_frames(
        service=state.service, candidates=state.members,
        manifest=state.manifest, end_date=state.now,
    )


def test_live_priority_crosses_frame_pool_without_promoting_backtests(market_data):
    from app.utils.request_priority import Priority, current_priority

    seen = []
    fetch = market_data.fetch.side_effect

    def record(*args, **kwargs):
        seen.append(current_priority())
        return fetch(*args, **kwargs)

    market_data.fetch.side_effect = record
    load(market_data)
    assert seen == [Priority.LIVE_DATA] * 2
    market_data.service.fetch_frequency_frames(
        market_data.members, ("1d",), {"1d": market_data.now - timedelta(days=10)}, market_data.now,
    )
    assert seen[2:] == [Priority.NORMAL] * 2


@pytest.mark.parametrize("frequency", ["1d", "1h"])
@pytest.mark.parametrize("detail,seconds", [
    ("OKX rate limit: endpoint cooldown; retry after 37s", 37),
    ("OKX rate limit: shared coordinator unavailable; retry after 5s", 5),
    ("HTTP 429 too many requests", 60),
])
def test_partial_static_throttle_preserves_failure_until_complete_recovery(market_data, frequency, detail, seconds):
    state = market_data
    state.manifest.frequencies = tuple(dict.fromkeys(("1d", frequency)))
    state.failures[("BTC/USDT", frequency)] = detail
    with pytest.raises(MarketDataUnavailableError) as caught:
        load(state)
    failure = caught.value.failure
    assert failure.code == "rate_limited"
    assert failure.symbol == "BTC/USDT" and failure.timeframe == frequency
    assert failure.exchange_id == "okx" and failure.market_type == "swap"
    assert failure.technical_detail == detail
    assert exchange_cooldown_seconds(caught.value) == seconds

    state.failures.clear()
    bundles = load(state)
    ready, shortfalls = live_ready_universe_symbols(bundles, state.manifest, state.now, state.members)
    assert ready == {BTC, ETH} and shortfalls == []
    assert all(set(panel) == {BTC, ETH} for panel in bundles.values())


def test_dynamic_universe_keeps_available_members_during_partial_throttle(market_data):
    state = market_data
    state.manifest.universe.kind = "index"
    state.failures[("BTC/USDT", "1d")] = "HTTP 429"
    bundles = load(state)
    ready, _ = live_ready_universe_symbols(bundles, state.manifest, state.now, state.members)
    assert ready == {ETH}


@pytest.mark.parametrize("market,venue,market_type,symbols", [
    ("Crypto", "okx", "swap", ("ETH/USDT", "BTC/USDT")),
    ("Crypto", "binance", "swap", ("SOL/USDT", "AVAX/USDT")),
    ("Crypto", "gate", "spot", ("ADA/USDT", "DOGE/USDT")),
    ("USStock", "", "spot", ("AAPL", "MSFT")),
    ("HKStock", "", "spot", ("00700.HK", "00941.HK")),
    ("CNStock", "", "spot", ("600519.SH", "600036.SH")),
    ("Forex", "", "", ("EURUSD", "GBPUSD")),
])
def test_partial_throttle_is_independent_of_instrument_or_venue(market_data, market, venue, market_type, symbols):
    state = market_data
    suffix = f"@{venue}:{market_type}" if venue else ""
    state.members = [
        {"key": f"{market}:{symbol}{suffix}", "market": market, "symbol": symbol,
         "exchange_id": venue, "market_type": market_type}
        for symbol in symbols
    ]
    state.failures[(symbols[0], "1d")] = "HTTP 429 too many requests"
    with pytest.raises(MarketDataUnavailableError) as caught:
        load(state)
    assert caught.value.failure.symbol == symbols[0]
    assert caught.value.failure.exchange_id == venue
    assert exchange_cooldown_seconds(caught.value) == 60
    state.failures.clear()
    bundles = load(state)
    ready, shortfalls = live_ready_universe_symbols(bundles, state.manifest, state.now, state.members)
    assert ready == {member["key"] for member in state.members}
    assert shortfalls == []


@pytest.mark.parametrize("detail", ["invalid symbol", "HTTP 451 restricted location", "unsupported timeframe"])
@pytest.mark.parametrize("also_throttled", [False, True])
def test_partial_permanent_failure_retains_contract_stop_policy(market_data, detail, also_throttled):
    state = market_data
    state.failures[("BTC/USDT", "1d")] = detail
    if also_throttled:
        state.manifest.frequencies = ("1d", "1h")
        state.failures[("BTC/USDT", "1h")] = "HTTP 429"
    bundles = load(state)
    with pytest.raises(StrategyV2ContractError, match="strategyV2.noMarketData:"):
        live_ready_universe_symbols(bundles, state.manifest, state.now, state.members)


@pytest.fixture(params=["portfolio", "cta", "cta_multitimeframe"])
def executor_case(monkeypatch, market_data, request):
    state = market_data
    state.tick = 100.
    code = CODE
    if request.param.startswith("cta"):
        state.members = [state.members[1]]
        code = code.replace(f'["{BTC}", "{ETH}"]', f'["{ETH}"]').replace(
            f'order_target_percent("{BTC}"', f'order_target_percent("{ETH}"',
        )
        if request.param == "cta_multitimeframe":
            code = code.replace(
                'context.subscribe(frequency="1d")',
                'context.subscribe(frequency="1d")\n    context.subscribe(frequency="1h")',
            )
    expected_type = "cta" if request.param.startswith("cta") else "portfolio"
    assert runtime.inspect_strategy_v2(code).manifest.strategy_type == expected_type

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return state.now.astimezone(tz or timezone.utc)

    for module in (runtime, candle_readiness):
        monkeypatch.setattr(module, "datetime", Clock)
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: state.tick, time=lambda: state.now.timestamp()))
    monkeypatch.setenv("BAR_CLOSE_EVENT_SCHEDULER_ENABLED", "0")
    monkeypatch.setattr(runtime, "build_runtime_event_bus", Mock(return_value=Mock()))
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "resolve_candidates", lambda *a, **kw: (state.members, 0))
    from app.services.strategy_v2 import market_data as provider
    from app.services import exchange_execution
    monkeypatch.setattr(provider, "load_strategy_frame", state.fetch)
    monkeypatch.setattr(exchange_execution, "resolve_exchange_config", lambda *a, **kw: {})
    monkeypatch.setattr(runtime.DataSourceFactory, "get_tickers", lambda *a, **kw: {
        member["symbol"]: {"last": 100.} for member in state.members
    })
    executor = runtime.TradingExecutor(external_bar_triggers=False)
    state.executor = executor
    state.strategy = {"id": 1387, "user_id": 1, "desired_runtime_epoch": 7,
                      "execution_mode": "live", "initial_capital": 1000}
    for name, value in {
        "_load_strategy": state.strategy, "_load_source": (1, code),
        "_load_schedule_timezone": "UTC", "_positions_by_symbol": {},
        "_calculate_current_equity": 1000, "_register_event_subscriptions": None,
        "_heartbeat": None, "_mark_stopped": None, "_defer_exchange_start": None,
        "_execute_strategy_v2_intent": True, "_is_strategy_running": True,
        "_execution_account_prices": {BTC: 100., ETH: 100.},
    }.items():
        monkeypatch.setattr(executor, name, Mock(return_value=value))
    state.logs = Mock()
    monkeypatch.setattr(runtime, "append_strategy_log", state.logs)
    monkeypatch.setattr(runtime, "ensure_strategy_run", lambda **kw: SimpleNamespace(strategy_run_id=1, runtime_epoch=7))
    monkeypatch.setattr(runtime, "finish_strategy_run", Mock())
    store = Mock()
    store.load.return_value = {}
    monkeypatch.setattr(runtime, "RuntimeStateStore", lambda **kw: store)
    intent_service = Mock()
    intent_service.statuses_by_client_order_ids.return_value = {}
    monkeypatch.setattr(runtime, "OrderIntentService", lambda **kw: intent_service)
    monkeypatch.setattr(runtime, "persist_cancellations", Mock())
    monkeypatch.setattr(runtime, "rebalance_batch", lambda **kw: nullcontext("test-batch"))
    state.processed = []
    process = runtime.StrategyV2LiveSession.process

    def record_process(session, *args, **kwargs):
        state.processed.append(args[0])
        return process(session, *args, **kwargs)

    monkeypatch.setattr(runtime.StrategyV2LiveSession, "process", record_process)
    try:
        yield state
    finally:
        executor.close()


def test_repeated_exit_failure_keeps_retrying_while_logging_once_per_minute(executor_case, monkeypatch):
    state = executor_case
    executor = state.executor
    state.strategy["execution_mode"] = "signal"
    monkeypatch.setenv("SHARED_PUBLIC_MARKET_FEED_ENABLED", "0")
    monkeypatch.setattr("app.services.virtual_trading.reconcile_virtual_tick", Mock(return_value=False))
    executor._positions_by_symbol.return_value = {ETH: {"amount": 1., "avg_cost": 100., "last_price": 100.}}
    executor._execute_strategy_v2_intent.return_value = False
    intent = SimpleNamespace(symbol=ETH, position_side="long", signal_time=None, kind="target_quantity",
                             value=0., client_order_id="")
    evaluate = Mock(return_value=([intent], [], "strategy_stop_loss"))
    monkeypatch.setattr(runtime.StrategyV2LiveSession, "evaluate_equity_risk", evaluate)
    loop = executor._run_strategy_loop(1387)
    try:
        assert next(loop) == 0
        for tick in (100., 101., 159., 160.):
            state.tick = tick
            next(loop)
            assert executor._heartbeat.call_args.kwargs["last_error"] == "equity_risk_exit_pending"
        assert executor._execute_strategy_v2_intent.call_count == 4
        assert str(state.logs.call_args_list).count("Equity risk exit submission failed") == 2
        executor._mark_stopped.assert_not_called()
        evaluate.return_value = ([], [], "")
        next(loop)
        assert executor._heartbeat.call_args.kwargs["status"] == "healthy"
    finally:
        loop.close()


def test_startup_partial_throttle_defers_without_stopping_or_processing(executor_case):
    state = executor_case
    state.failures[(state.members[0]["symbol"], "1d")] = "OKX rate limit: retry after 37s"
    assert list(state.executor._run_strategy_loop(1387)) == []
    state.executor._mark_stopped.assert_not_called()
    state.executor._defer_exchange_start.assert_called_once()
    strategy_id, error, strategy = state.executor._defer_exchange_start.call_args.args
    assert strategy_id == 1387 and strategy == state.strategy
    assert isinstance(error, MarketDataUnavailableError)
    assert exchange_cooldown_seconds(error) == 37
    assert state.processed == []
    state.executor._execute_strategy_v2_intent.assert_not_called()
    assert state.executor._last_exit_reason[1387] == "marketData.rate_limited"


def test_startup_partial_invalid_symbol_still_stops(executor_case):
    state = executor_case
    state.failures[(state.members[0]["symbol"], "1d")] = "invalid symbol"
    assert list(state.executor._run_strategy_loop(1387)) == []
    state.executor._mark_stopped.assert_called_once_with(1387, expected_epoch=7)
    state.executor._defer_exchange_start.assert_not_called()
    assert state.processed == []
    state.executor._execute_strategy_v2_intent.assert_not_called()


def test_running_partial_throttles_wait_and_recover_without_exhausting_failure_budget(executor_case):
    state = executor_case
    executor = state.executor
    loop = executor._run_strategy_loop(1387)
    try:
        assert next(loop) == 0.0
        next(loop)
        assert len(state.processed) == 1
        executor._execute_strategy_v2_intent.reset_mock()
        state.failures[(state.members[0]["symbol"], "1d")] = "OKX rate limit: retry after 37s"
        state.now += timedelta(days=1)
        state.tick += 86400
        for _ in range(6):
            next(loop)
            assert executor._heartbeat.call_args.kwargs["last_error"] == "marketData.rate_limited"
            fetches = state.fetch.call_count
            state.tick += 1
            next(loop)
            assert state.fetch.call_count == fetches
            assert len(state.processed) == 1
            executor._execute_strategy_v2_intent.assert_not_called()
            executor._mark_stopped.assert_not_called()
            state.tick += 37
        state.failures.clear()
        next(loop)
        assert len(state.processed) == 2
        assert set(state.processed[-1]) == {member["key"] for member in state.members}
        assert executor._heartbeat.call_args.kwargs["status"] == "healthy"
        assert "Market data feed recovered" in str(state.logs.call_args_list)
        assert executor._last_exit_reason == {}
        executor._mark_stopped.assert_not_called()
    finally:
        loop.close()
