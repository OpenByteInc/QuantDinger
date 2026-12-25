"""Real risk state with a deliberately stalled signal producer and no broker I/O."""

import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import trading_executor as runtime
from app.services.strategy_runtime import candle_readiness, signal_lane
from app.services.strategy_runtime.scheduler import CooperativeRuntimeScheduler, RiskWake
from app.services.strategy_v2.models import InstrumentSpec, StrategyManifest, SubscriptionSpec, UniverseSpec
from app.services.strategy_v2.runtime import LiveRiskSession, OrderIntent
from app.utils.request_priority import position_quotes, reading_positions


@pytest.mark.parametrize("market,product,side,stage", [
    ("HKStock", "spot", "", "warmup"),
    ("HKStock", "spot", "", "quotes"),
    ("USStock", "spot", "", "frames"),
    ("USStock", "spot", "", "callback"),
    ("Crypto", "spot", "", "callback"),
    ("Crypto", "swap", "short", "callback"),
    ("Crypto", "swap", "long", "frames"),
    ("Crypto", "spot", "", "crash"),
    ("USStock", "spot", "", "loss_limit"),
    ("HKStock", "spot", "", "no_history"),
    ("Crypto", "swap", "short", "partial"),
])
def test_protect_while_signal_is_stalled(monkeypatch, market, product, side, stage):
    entered, release = threading.Event(), threading.Event()
    now = [0.]
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: now[0], time=runtime.time.time))
    monkeypatch.setenv("BAR_CLOSE_EVENT_SCHEDULER_ENABLED", "0")
    symbols = {"HKStock": ["00152.HK", "00005.HK"], "USStock": ["AAPL", "MSFT"],
               "Crypto": ["BTC/USDT", "ETH/USDT"]}[market]
    specs = tuple(InstrumentSpec(market, s, "okx" if market == "Crypto" else "", product) for s in symbols)
    key = specs[0].key
    leg = key + ("::" + side if side else "")
    members = [dict(spec.metadata(), key=spec.key) for spec in specs]
    manifest = StrategyManifest(2, "fixture", "portfolio", UniverseSpec("static", instruments=specs),
                                (SubscriptionSpec(instruments=specs),), (), warmup_bars=2)
    program = SimpleNamespace(manifest=manifest, namespace={}, has_handler=lambda _: False)
    positions = {leg: dict(amount=10., avg_cost=100., side=side or "long", position_side=side)}
    if stage == "partial":
        positions[specs[1].key + "::long"] = dict(amount=1., avg_cost=100., side="long", position_side="long")
    frame = pd.DataFrame({"open": 100., "close": 100., "high": 101., "low": 99., "volume": 1.},
                         index=pd.date_range("2026-11-20", periods=3))
    calls = []

    def stall(name):
        if name == stage:
            entered.set()
            assert release.wait(5)

    def frames(**kwargs):
        calls.append("frames")
        if stage == "no_history" and len(calls) == 1:
            entered.set()
            raise RuntimeError("strategyV2.noMarketData")
        stall("warmup" if len(calls) == 1 else "frames")
        return {"1d": {spec.key: frame for spec in specs}}

    class Session(LiveRiskSession):
        def restore_session_snapshot(self, snapshot):
            self.restore_protection_snapshot(snapshot["protection"])

        def record_exit_reasons(self, reasons):
            self.context.restore_exit_reasons(reasons)

        def process(self, *args, **kwargs):
            if stage == "crash":
                entered.set()
                raise runtime.StrategySandboxTerminatedError("lost child")
            stall(stage if stage in {"loss_limit", "partial"} else "callback")
            return [OrderIntent(key, "target_quantity", 15., position_side=side,
                                client_order_id="stale-buy")], [], frame.index[-1]

        def close(self):
            pass

    session = Session(initial_capital=10000)
    monkeypatch.setattr(runtime, "StrategyV2LiveSession", lambda **kw: session)
    monkeypatch.setattr(runtime, "inspect_strategy_v2", lambda _: program)
    monkeypatch.setattr(runtime.StrategyV2BacktestService, "resolve_candidates", lambda *a, **kw: (members, 0))
    monkeypatch.setattr(runtime, "load_live_frequency_frames", frames)
    monkeypatch.setattr(runtime, "live_ready_universe_symbols", lambda *a: ({spec.key for spec in specs}, []))
    monkeypatch.setattr(candle_readiness, "runtime_frames_ready", lambda *a: True)
    monkeypatch.setattr(candle_readiness, "candles_settling", lambda *a: False)
    monkeypatch.setattr(runtime, "daily_equity_execution_policy", lambda *a, **kw: (market, True) if stage in {
        "frames", "quotes"} else None)
    monkeypatch.setattr("app.services.market_schedule.equity_daily_execution_session", lambda *a: frame.index[-1])
    monkeypatch.setattr(runtime, "equity_daily_frames_ready", lambda *a: True)
    monkeypatch.setattr(runtime, "equity_order_session_error", lambda *a, **kw: "")
    monkeypatch.setattr("app.services.strategy_runtime.price_freshness.equity_order_session_error", lambda *a, **kw: "")
    monkeypatch.setattr("app.services.live_trading.records.mark_live_positions", Mock())
    monkeypatch.setattr(runtime, "acquire_runtime_feed", lambda **kw: None)
    monkeypatch.setattr(runtime, "build_runtime_event_bus", Mock())
    monkeypatch.setattr(runtime, "ensure_strategy_run", lambda **kw: SimpleNamespace(strategy_run_id=7))
    for name in ("persist_cancellations", "finish_strategy_run", "append_strategy_log"):
        monkeypatch.setattr(runtime, name, Mock())
    monkeypatch.setattr(runtime, "rebalance_batch", lambda **kw: nullcontext("batch"))
    monkeypatch.setattr(runtime, "OrderIntentService", lambda **kw: SimpleNamespace(
        statuses_by_client_order_ids=lambda refs: {}))
    store = Mock()
    store.load.return_value = {"protection": {"specs": {leg: {"stop_loss_pct": .05, "take_profit_pct": .05}}}}
    monkeypatch.setattr(runtime, "RuntimeStateStore", lambda **kw: store)
    executor = runtime.TradingExecutor(external_bar_triggers=False)
    strategy = {"user_id": 1, "execution_mode": "live", "initial_capital": 10000, "market_category": market}
    if stage in {"loss_limit", "partial"}:
        strategy["trading_config"] = {"deployment_risk": {"equity_stop_loss_pct": .05}}
    for name, result in {
        "_load_strategy": strategy, "_load_source": (1, "fixture"), "_load_schedule_timezone": "UTC",
        "_positions_by_symbol": positions, "_calculate_current_equity": 10000., "_heartbeat": None,
        "_register_event_subscriptions": None, "_is_strategy_running": True, "_mark_stopped": None,
        "_execute_strategy_v2_intent": True,
    }.items():
        monkeypatch.setattr(executor, name, Mock(return_value=result))
    if stage in {"loss_limit", "partial"}:
        executor._calculate_current_equity.side_effect = lambda *a, **kw: 9000. if entered.is_set() else 10000.

    def quotes(items, config, client, *, equity_quotes):
        if not reading_positions():
            stall("quotes")
        else:
            assert [item["key"] for item in items] == ([key, specs[1].key] if stage == "partial" else [key])
            items = items[:1]
        price = 100. if not entered.is_set() else (110. if side == "short" or market == "USStock" else 90.)
        for item in items:
            equity_quotes[item["key"]] = dict(last=price, quote_time=pd.Timestamp.now(tz="UTC").timestamp())
        return {item["key"]: price for item in items}

    monkeypatch.setattr(executor, "_execution_account_prices", quotes)
    loop = executor._run_strategy_loop(1, cooperative=True)
    submit = executor._execute_strategy_v2_intent
    try:
        for _ in range(20):
            delay = next(loop)
            if (isinstance(delay, RiskWake) or stage in {"crash", "no_history"}) and entered.wait(.05):
                break
        assert entered.is_set(), runtime.append_strategy_log.call_args_list
        if stage == "loss_limit":
            now[0] += 1.1
            with pytest.raises(StopIteration):
                next(loop)
            submit.assert_called_once()
            assert submit.call_args.kwargs["intent"].reason == "strategy_equity_stop_loss"
            assert submit.call_args.kwargs["reductions_only"]
            executor._mark_stopped.assert_called_once()
            return
        for _ in range(2):
            now[0] += 1.1
            delay = next(loop)
            if stage not in {"crash", "no_history"}:
                assert isinstance(delay, RiskWake)
        assert not release.is_set()
        submit.assert_called_once()
        intent = submit.call_args.kwargs["intent"]
        assert intent.symbol == key and intent.position_side == side
        assert intent.reason == ("take_profit" if market == "USStock" else "stop_loss")
        assert intent.value == 0
        assert submit.call_args.kwargs["reductions_only"]
        assert store.save.call_args.args[0]["protection"]["exitPending"] == [leg]
        if stage in {"crash", "no_history"}:
            assert executor._heartbeat.call_args.kwargs["status"] == "degraded"
            executor._mark_stopped.assert_not_called()
            return
        if stage == "partial":
            assert executor._heartbeat.call_args.kwargs["last_error"] == "live_price_stale"
        release.set()
        for _ in range(50):
            if not isinstance(next(loop), RiskWake):
                break
            threading.Event().wait(.005)
        submit.assert_called_once()
        assert session.pending_protection_exit_symbols() == {leg}
        assert not executor._last_exit_reason
    finally:
        release.set()
        loop.close()
        executor.close()


def test_risk_wakes_do_not_acknowledge_unfinished_bar_or_hold_scheduler_worker():
    scheduler = CooperativeRuntimeScheduler(worker_count=1)
    release, entered, tick = threading.Event(), threading.Event(), threading.Event()
    stop = threading.Event()

    def slow():
        entered.set()
        release.wait(4)

    def evaluate(pool):
        yield 30.
        lane = signal_lane.SignalLane(pool, .04, lambda: not stop.is_set(), tick.set)
        yield from lane.run(slow)
        yield 30.

    with ThreadPoolExecutor(max_workers=2) as pool:
        handle = scheduler.create(strategy_id=1, runtime=evaluate(pool), stop_event=stop)
        try:
            handle.start()
            assert handle.wait_ready(1)
            ack = pool.submit(scheduler.wake_strategy_and_wait, 1, timeout=3)
            assert entered.wait(1) and tick.wait(1)
            other = scheduler.create(strategy_id=2, runtime=iter([30.]), stop_event=threading.Event())
            other.start()
            assert other.wait_ready(1)
            assert not ack.done()
            release.set()
            assert ack.result(1)
        finally:
            release.set()
            scheduler.close()


def test_queued_signal_yields_early_and_keeps_servicing_risk(monkeypatch):
    now = [0.0]
    pool, tick = Mock(), Mock(return_value=False)
    future = pool.submit.return_value = Future()
    waits = []
    monkeypatch.setattr(signal_lane, "wait", lambda jobs, timeout: waits.append(timeout))
    lane = signal_lane.SignalLane(pool, 1.0, lambda: True, tick, clock=lambda: now[0])
    work = lane.run(lambda: None)

    assert isinstance(next(work), RiskWake)
    assert sum(waits) <= 0.002
    now[0] = 1.0
    assert isinstance(next(work), RiskWake)
    tick.assert_called_once()
    future.set_result("ready")
    with pytest.raises(StopIteration) as completed:
        next(work)
    assert completed.value.value == "ready"
    pool.submit.assert_called_once()


def test_stop_drops_in_flight_results():
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        lane = signal_lane.SignalLane(pool, .1, lambda: not stop.is_set(), Mock())
        work = lane.run(stop.wait, 1)
        assert isinstance(next(work), RiskWake)
        stop.set()
        with pytest.raises(signal_lane.RuntimeStopped):
            next(work)


def test_temporary_monitor_failure_never_releases_a_busy_callback():
    release = threading.Event()
    now = [0.]
    monitor = Mock(side_effect=[TimeoutError("position read"), False])
    with ThreadPoolExecutor(max_workers=1) as pool:
        lane = signal_lane.SignalLane(pool, .5, lambda: True, monitor, clock=lambda: now[0])
        work = lane.run(release.wait, 3)
        try:
            assert isinstance(next(work), RiskWake)
            for _ in range(2):
                now[0] += .6
                assert isinstance(next(work), RiskWake)
            assert monitor.call_count == 2 and lane.invalidated
        finally:
            release.set()
        assert pool.submit(lambda: True).result(1)
        with pytest.raises(StopIteration):
            next(work)


@pytest.mark.parametrize("source", ["HKStock", "USStock", "forthright"])
def test_held_read_does_not_queue_behind_blocked_scan(monkeypatch, source):
    entered, release = threading.Event(), threading.Event()

    def provider(symbols):
        if not reading_positions():
            entered.set()
            assert release.wait(4)
        return {symbol: {"last": 91., "quote_time": 1.} for symbol in symbols}

    if source == "forthright":
        from app.services.market import forthright_feed as feed
        entitlement = feed.Session()
        token = Mock(return_value=("app", "token", float("inf")))
        monkeypatch.setattr(feed, "_token", token)
        monkeypatch.setattr(feed.socket, "create_connection", lambda *a, **kw: nullcontext(None))
        monkeypatch.setattr(feed, "QuoteWire", Mock())

        def read():
            with entitlement.connect(SimpleNamespace(endpoint=None)):
                return provider(["HK"])["HK"]["last"]
    elif source == "HKStock":
        from app.data_sources import hk_stock
        stock = hk_stock.HKStockDataSource()
        monkeypatch.setattr(stock, "_quote_cache", {})
        monkeypatch.setattr(stock, "_held_cache", {})
        monkeypatch.setattr(hk_stock, "fetch_quotes", provider)
        monkeypatch.setattr(stock, "_quote_from_parts", lambda code, row: row)

        def read():
            return stock.get_tickers(["00152.HK"])["00152.HK"]["last"]
    else:
        from app.data_sources import us_stock
        stock = us_stock.USStockDataSource()
        monkeypatch.setattr(stock, "_held_quotes", us_stock._QuoteBatch())
        monkeypatch.setattr(stock, "_bulk_quotes", us_stock._QuoteBatch())
        monkeypatch.setattr(stock, "_fetch_yfinance_batch_quotes", provider)
        monkeypatch.setattr(stock, "_fill_quote_gaps", lambda *a: None)

        def read():
            return stock.get_tickers(["AAPL", "MSFT"])["AAPL"]["last"]

    def risk():
        with position_quotes():
            return read()

    with ThreadPoolExecutor(max_workers=2) as pool:
        slow = pool.submit(read)
        try:
            assert entered.wait(1)
            assert pool.submit(risk).result(1) == 91.
            assert not slow.done()
        finally:
            release.set()
        assert slow.result(1) == 91.
        if source == "forthright":
            token.assert_called_once()


@pytest.mark.parametrize("market,venue,product,held,other", [
    ("HKStock", "", "", "00152.HK", "00005.HK"),
    ("USStock", "", "", "AAPL", "MSFT"),
    ("Crypto", "okx", "spot", "BTC/USDT", "ETH/USDT"),
    ("Crypto", "okx", "swap", "BTC/USDT", "ETH/USDT"),
])
def test_risk_restores_removed_leg_without_adding_it_to_selection(market, venue, product, held, other):
    from app.services.strategy_runtime.live_portfolio import positions_by_symbol, pricing_members

    candidate = InstrumentSpec(market, other, venue, product)
    key = InstrumentSpec(market, held, venue, product).key
    pool = [dict(candidate.metadata(), key=candidate.key)]
    suffix = "::short" if product == "swap" else ""
    row = dict(symbol=held, side="short" if suffix else "long", size=5., entry_price=100.,
               market_type=product, credential_id=9)
    executor = SimpleNamespace(_get_current_positions=lambda *a: [row])
    strategy = {"execution_mode": "live", "trading_config": {"direction_mode": "both"}}
    extra = []
    positions = positions_by_symbol(executor, 7, pool, strategy, outside_pool=extra, credential_id=9)
    assert [item["key"] for item in pool] == [candidate.key]
    assert list(positions) == [key + suffix]
    assert pricing_members(pool + extra, positions, held_only=True) == extra
    assert positions_by_symbol(executor, 7, pool, strategy, outside_pool=[], credential_id=10) == {}


@pytest.mark.parametrize("amount,target,actions", [
    (0, 5, []), (3, 4, []), (3, 2, ["reduce_long"]), (3, -2, ["close_long"]),
    (-2, -3, []), (-2, 0, ["close_short"]),
])
def test_reductions_only_enforced_after_fresh_ledger_read(amount, target, actions):
    executor = runtime.TradingExecutor.__new__(runtime.TradingExecutor)
    executor._get_current_positions = lambda *a: [dict(side="short" if amount < 0 else "long", size=abs(amount))]
    submitted = []
    executor._execute_signal = lambda **kw: submitted.append(kw["signal_type"]) or True
    spec = InstrumentSpec("Crypto", "BTC/USDT", "okx", "swap")
    executor._execute_strategy_v2_intent(
        strategy_id=1, strategy_name="fixture", intent=OrderIntent(spec.key, "target_quantity", target),
        frames={}, candidates=[dict(spec.metadata(), key=spec.key)], initial_capital=10000., leverage=1.,
        execution_mode="live", notification_config={}, trading_config={}, exchange_config={},
        signal_ts=1, strategy_run_id=7, direction_mode="both", current_price_override=100., reductions_only=True,
    )
    assert submitted == actions
