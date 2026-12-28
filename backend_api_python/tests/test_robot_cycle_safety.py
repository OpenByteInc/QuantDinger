"""Exercise the visual templates with live ledger keys and asynchronous fills."""

from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services.strategy_runtime.executors import build_executor_strategy_payload
from app.services.strategy_v2 import StrategyV2LiveSession


MARTINGALES = ("martingale", "layered_martingale")
SPOT = "Crypto:BTC/USDT@spot"
SWAP = "Crypto:BTC/USDT@swap"


def _bars(*prices):
    return pd.DataFrame(
        {"open": prices, "high": prices, "low": prices, "close": prices, "volume": 10000},
        index=pd.date_range("2026-01-01", periods=len(prices), freq="1h"),
    )


def _session(kind, *, market="spot", side="long", restored=None, key=None, **overrides):
    payload = {
        "executor_type": kind, "strategy_name": kind, "symbol": "BTC/USDT",
        "market_type": market, "timeframe": "1h", "side": side, "initial_capital": 1000,
        "entry_price": 100, "base_order_size": 1, "safety_order_size": 1,
        "max_layers": 3, "layer_count": 2, "orders_per_layer": 2, "volume_multiplier": 1,
        "price_deviation_pct": 0.02, "hard_stop_pct": 0.1, "take_profit_pct": 0.05,
        "trailing_take_profit_enabled": False, "dca_interval_minutes": 60,
        "dca_max_orders": 2, "dca_total_budget_pct": 0.4, **overrides,
    }
    code = build_executor_strategy_payload(payload, user_id=7)["code"]
    session = StrategyV2LiveSession(
        code=code, frames={key or (SPOT if market == "spot" else SWAP): _bars(100)},
        initial_capital=1000, params={"commission": 0, "execution_mode": "live"},
    )
    if restored:
        session.restore_session_snapshot(restored)
    return session


def _report(session, order, status, notional=0, fee=0):
    ref = order.client_order_id
    session.context.update_order_statuses({ref: {
        "status": status, "client_order_id": ref, "filled_quantity": notional / 100,
        "filled_notional": notional, "fee": fee,
    }})


def _tick(session, price, symbol=SPOT):
    return session.evaluate_price_tick({symbol: price})[0]


def _bar(session, *prices):
    frame = _bars(*prices)
    return session.process({SPOT: frame}, schedule_time=frame.index[-1])[0]


def _position(session, amount=1, *, leg=""):
    key = SWAP + "::" + leg if leg else SPOT
    session.synchronize_positions({key: {
        "side": leg or "long", "position_side": leg, "amount": amount,
        "avg_cost": 100, "last_price": 100,
    }})


@pytest.mark.parametrize("kind", MARTINGALES)
@pytest.mark.parametrize("leg,price,reason", [
    ("", 89, "stop_loss"), ("", 106, "take_profit"),
    ("long", 89, "stop_loss"), ("short", 111, "stop_loss"), ("short", 94, "take_profit"),
])
def test_robot_protects_actual_ledger_leg_after_restart(kind, leg, price, reason):
    symbol = SWAP if leg else SPOT
    options = {"market": "swap" if leg else "spot", "side": leg or "long"}
    session = _session(kind, **options)
    entry, = _tick(session, 100, symbol)
    _report(session, entry, "filled", 100)
    session = _session(kind, restored=session.session_snapshot(), **options)
    _position(session, leg=leg)
    exits = session.evaluate_protections({symbol: price})
    assert [(e.position_side, e.value, e.reason) for e in exits] == [(leg, 0, reason)]
    assert not session.evaluate_protections({symbol: price})


@pytest.mark.parametrize("kind", MARTINGALES)
def test_wait_for_first_fill_and_position_before_prices_can_cross_more_levels(kind):
    session = _session(kind)
    entry, = _tick(session, 100)
    _report(session, entry, "partial", 10)
    assert not _tick(session, 95)
    _report(session, entry, "filled", entry.value)
    assert not _tick(session, 95)
    _position(session)
    assert len(_tick(session, 95)) == 1


@pytest.mark.parametrize("kind", MARTINGALES)
def test_cancelled_partial_batch_retry_only_uses_remaining_budget(kind):
    session = _session(kind)
    batch, = _tick(session, 80)
    _report(session, batch, "partial", 120)
    _position(session, 1.2)
    assert not _tick(session, 80)
    _report(session, batch, "cancelled", 120, 0.12)
    session = _session(kind, restored=session.session_snapshot())
    _position(session, 1.2)
    retry, = _tick(session, 80)
    assert retry.client_order_id != batch.client_order_id
    assert retry.value == pytest.approx(879.88)
    _report(session, retry, "filled", retry.value)
    assert not _tick(session, 80)
    assert sum(session.program.state.level_spend) == pytest.approx(1000)


def test_dca_terminal_partial_counts_spend_and_purchase_once():
    session = _session("dca")
    order, = _bar(session, 100)
    _report(session, order, "partial", 75)
    _position(session, 0.75)
    assert not _bar(session, 100, 100)
    _report(session, order, "expired", 75, 0.25)
    session = _session("dca", restored=session.session_snapshot())
    _position(session, 0.75)
    second, = _bar(session, 100, 100, 100)
    assert session.program.state.dca_spent_value == pytest.approx(75.25)
    assert session.program.state.dca_order_count == 1
    _report(session, second, "filled", 200)
    assert not _bar(session, 100, 100, 100, 100)


def test_dca_waits_for_ledger_and_reserves_the_last_fee():
    session = _session("dca")
    session.context.params["commission"] = 0.001
    first, = _bar(session, 100)
    _report(session, first, "filled", 200, 0.2)
    assert not _bar(session, 100, 100)
    _position(session, 2)
    last, = _bar(session, 100, 100, 100)
    assert last.value * 1.001 + 200.2 == pytest.approx(400)


@pytest.mark.parametrize("kind", MARTINGALES)
def test_spot_preview_and_live_orders_agree_on_direction(kind):
    session = _session(kind, side="short", leverage=5)
    first, = _tick(session, 100)
    assert first.value > 0 and not first.position_side
    _report(session, first, "filled", first.value)
    _position(session)
    assert not _tick(session, 103)
    assert _tick(session, 97)


@pytest.mark.parametrize("kind", ("dca", *MARTINGALES))
def test_user_callbacks_are_never_overwritten_by_a_version_number(kind):
    from app.services.strategy_runtime.robot_v2 import migrate_legacy_robot_v2_source

    code = _session(kind).program.code.replace("_TEMPLATE_VERSION = 7", "_TEMPLATE_VERSION = 6")
    edited = code + "\n    g.custom_rule = True"
    assert migrate_legacy_robot_v2_source(edited, kind) == edited


def test_dca_exit_retries_after_rejection_without_duplicate_or_early_reentry():
    session = _session("dca")
    order, = _bar(session, 100)
    _report(session, order, "filled", 200)
    _position(session, 2)
    close, = _bar(session, 100, 89)
    assert close.reason == "dca_hard_stop"
    _report(session, close, "submitted")
    assert not _bar(session, 100, 89, 101)
    _report(session, close, "rejected")
    session = _session("dca", restored=session.session_snapshot())
    _position(session, 2)
    retry, = _bar(session, 100, 89, 101, 101)
    assert retry.reason == close.reason and retry.value == 0
    assert retry.client_order_id != close.client_order_id


@pytest.mark.parametrize("kind", ("dca", *MARTINGALES))
def test_zero_fixed_profit_is_not_replaced_by_a_default(kind):
    session = _session(kind, take_profit_pct=0)
    order, = _bar(session, 100) if kind == "dca" else _tick(session, 100)
    assert not order.protection.take_profit_pct
    assert order.protection.stop_loss_pct == pytest.approx(0.1)


VENUES = ("binance", "okx", "bybit", "gate", "bitget", "htx")


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("kind", MARTINGALES)
@pytest.mark.parametrize("market,leg", [("spot", ""), ("swap", "long"), ("swap", "short")])
def test_venue_qualified_ticks_and_stop_recovery(kind, venue, market, leg):
    key = f"Crypto:BTC/USDT@{venue}:{market}"
    session = _session(kind, market=market, side=leg or "long", key=key)
    entry, = _tick(session, 100, key)
    assert entry.symbol == key
    _report(session, entry, "filled", entry.value)
    ledger = {key: {"amount": 1, "side": leg or "long", "position_side": leg, "avg_cost": 100}}
    session.synchronize_positions(ledger)
    price = 112 if leg == "short" else 88
    exit_order, = session.evaluate_protections({key: price})
    assert exit_order.reason == "stop_loss" and exit_order.position_side == leg
    session.synchronize_positions({})
    assert not _tick(session, price, key)
    assert session.program.state.halted_after_stop
    assert not _tick(session, 100, key)


@pytest.mark.parametrize("venue", VENUES)
def test_dca_venue_qualified_take_profit_releases_cycle(venue):
    key = f"Crypto:BTC/USDT@{venue}:spot"
    session = _session("dca", key=key)
    entry, = session.process({key: _bars(100)})[0]
    _report(session, entry, "filled", 200)
    session.synchronize_positions({key: {"amount": 2, "avg_cost": 100}})
    exit_order, = session.evaluate_protections({key: 106})
    assert exit_order.reason == "take_profit"
    session.synchronize_positions({})
    assert not session.process({key: _bars(100, 106)})[0]
    assert session.program.state.dca_cycle_no == 2
    new, = session.process({key: _bars(100, 106, 106)})[0]
    assert new.client_order_id.startswith("dca:2:")


@pytest.mark.parametrize("kind", MARTINGALES)
def test_no_cross_venue_or_cross_market_tick(kind):
    key = "Crypto:BTC/USDT@binance:spot"
    session = _session(kind, key=key)
    assert not session.process({key: _bars(100, 95)})[0]
    assert not _tick(session, 100, "Crypto:BTC/USDT@okx:spot")
    assert not _tick(session, 100, "Crypto:BTC/USDT@binance:swap")
    assert not _tick(session, 100, "Crypto:ETH/USDT@binance:spot")
    assert len(_tick(session, 100, key)) == 1


@pytest.mark.parametrize("kind", MARTINGALES)
def test_cancelled_single_level_cannot_buy_the_whole_level_again(kind):
    session = _session(kind)
    first, = _tick(session, 100)
    _position(session, 1)
    _report(session, first, "cancelled", 100)
    second, = _tick(session, 100)
    assert second.value == pytest.approx(first.value - 100)
    _report(session, second, "canceled", 50)
    _position(session, 1.5)
    third, = _tick(session, 100)
    assert third.value == pytest.approx(first.value - 150)
    _report(session, third, "filled", third.value)
    assert not _tick(session, 100)
    assert session.program.state.level_spend[0] == pytest.approx(first.value)


@pytest.mark.parametrize("kind", ("dca", *MARTINGALES))
def test_spot_trailing_profit_uses_the_peak_after_restart(kind):
    options = dict(trailing_take_profit_enabled=True, trailing_activation_pct=0.05, trailing_callback_pct=0.02)
    session = _session(kind, **options)
    entry, = _bar(session, 100) if kind == "dca" else _tick(session, 100)
    _report(session, entry, "filled", entry.value)
    _position(session)
    assert not session.evaluate_protections({SPOT: 110})
    session = _session(kind, restored=session.session_snapshot(), **options)
    _position(session)
    exit_order, = session.evaluate_protections({SPOT: 107})
    assert exit_order.reason == "trailing_stop" and exit_order.value == 0


@pytest.mark.parametrize("kind", ("dca", *MARTINGALES))
def test_pending_protection_blocks_callbacks_but_retries_failed_stop(monkeypatch, kind):
    from app.services import trading_executor as runtime
    from app.services.live_trading import records

    key = "Crypto:BTC/USDT@binance:spot"
    seed = _session(kind, key=key)
    frame = _bars(100, 100)
    entry, = seed.process({key: frame})[0] if kind == "dca" else _tick(seed, 100, key)
    _report(seed, entry, "filled", 100)
    snapshot = seed.session_snapshot()
    if kind != "dca":
        specs = snapshot["protection"]["specs"]
        specs[key + "::long"] = specs.pop(key)
    candidate = dict(key=key, symbol="BTC/USDT", market="Crypto", exchange_id="binance", market_type="spot")
    universe = Mock(candidates=[candidate], ready={key}, required_daily=set(), skipped_daily=set())
    universe.load.return_value = ({"1h": {key: frame}}, [candidate])
    universe.resolve.return_value = [key]
    monkeypatch.setattr(runtime, "_RuntimeUniverse", Mock(return_value=universe))
    monkeypatch.setattr(runtime, "acquire_runtime_feed", Mock(return_value=None))
    monkeypatch.setattr(runtime, "build_runtime_event_bus", Mock(return_value=Mock()))
    monkeypatch.setattr(records, "mark_live_positions", Mock())
    for name in ("append_strategy_log", "finish_strategy_run", "persist_cancellations"):
        monkeypatch.setattr(runtime, name, Mock())
    store = Mock()
    store.load.return_value = snapshot
    monkeypatch.setattr(runtime, "RuntimeStateStore", Mock(return_value=store))
    statuses = {}
    service = Mock()
    service.statuses_by_client_order_ids.side_effect = lambda refs: dict(statuses)
    monkeypatch.setattr(runtime, "OrderIntentService", Mock(return_value=service))
    executor = runtime.TradingExecutor(external_bar_triggers=False)
    strategy = {"id": 1, "user_id": 1, "execution_mode": "live", "initial_capital": 1000,
                "trading_config": {"executor_type": kind}}
    monkeypatch.setattr(executor, "_load_strategy", lambda _: strategy)
    monkeypatch.setattr(executor, "_load_source", lambda _: (1, seed.program.code))
    monkeypatch.setattr(executor, "_load_schedule_timezone", lambda _: "UTC")
    monkeypatch.setattr(executor, "_runtime_account", lambda *_: ({}, "live", "binance", 1))
    monkeypatch.setattr(executor, "_ensure_order_run", lambda *_: SimpleNamespace(strategy_run_id=8))
    monkeypatch.setattr(executor, "_subscribe_runtime_bars", lambda *_: (False, [], None))
    monkeypatch.setattr(executor, "_execution_account_prices", lambda *a, **kw: {key: 85})
    monkeypatch.setattr(executor, "_calculate_current_equity", lambda *a, **kw: 985)
    monkeypatch.setattr(executor, "_positions_by_symbol", lambda *a, **kw: {
        key: {"amount": 1, "side": "long", "avg_cost": 100, "last_price": 85},
    })
    monkeypatch.setattr(executor, "_is_strategy_running", Mock(side_effect=[True, True, True, False]))
    for name in ("_heartbeat", "_mark_stopped", "_register_event_subscriptions"):
        monkeypatch.setattr(executor, name, Mock())
    submit = Mock(return_value=True)
    monkeypatch.setattr(executor, "_execute_strategy_v2_intent", submit)
    try:
        loop = executor._run_strategy_loop(1)
        assert next(loop) == 0
        next(loop)
        first = submit.call_args.kwargs["intent"]
        assert first.reason == "stop_loss" and first.symbol == key and first.value == 0
        next(loop)
        assert submit.call_count == 1
        actual = store.save.call_args.args[0]["strategyState"]
        assert actual.get("level_refs") == snapshot["strategyState"].get("level_refs")
        assert actual.get("dca_pending_ref") == snapshot["strategyState"].get("dca_pending_ref")
        statuses[first.client_order_id] = {"status": "rejected"}
        next(loop)
        second = submit.call_args.kwargs["intent"]
        assert submit.call_count == 2 and second.reason == "stop_loss"
        assert first.client_order_id != second.client_order_id
    finally:
        loop.close()
        executor.close()


@pytest.mark.parametrize("kind", ("dca", *MARTINGALES))
def test_robot_checkpoint_is_immediate_only_on_progress(kind):
    from app.services.strategy_runtime.protection_recovery import ProtectionContinuity

    session = _session(kind)
    continuity = ProtectionContinuity(1, 1, "live", {})
    store = Mock()
    snapshot = session.session_snapshot()
    continuity.checkpoint(snapshot, store, 10)
    _bar(session, 100) if kind == "dca" else _tick(session, 100)
    changed = session.session_snapshot()
    snapshot["protection"] = changed["protection"]
    continuity.checkpoint(snapshot, store, 10)
    continuity.checkpoint(changed, store, 10)
    assert store.save.call_args.kwargs["min_interval_seconds"] == 0
    continuity.checkpoint(session.session_snapshot(), store, 10)
    assert store.save.call_args.kwargs["min_interval_seconds"] == 10


@pytest.mark.parametrize("leverage", [1, 5, 10, 20, 50])
@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("fee_rate", [0, 0.001])
def test_layered_margin_budget_across_15_separate_fills(leverage, side, fee_rate):
    session = _session(
        "layered_martingale", market="swap", side=side, first_order_amount=10,
        layer_count=5, orders_per_layer=3, volume_multiplier=1.8,
        hard_stop_pct=0, take_profit_pct=0, dynamic_anchor=False,
    )
    session.context.params.update(_execution_leverage=leverage, commission=fee_rate)
    direction = 1 if side == "long" else -1
    spent = 0
    for i, price in enumerate(session.program.namespace["PRICE_LEVELS"]):
        order, = _tick(session, price - direction * 0.00001, SWAP)
        planned = [10, 18, 32.4][i % 3] if i < 14 else (302 - spent) / (1 + leverage * fee_rate)
        assert order.value == pytest.approx(planned * direction)
        notional = abs(order.value) * leverage
        fee = notional * fee_rate
        spent += notional / leverage + fee
        _report(session, order, "filled", notional, fee)
        _position(session, leg=side)
    assert not _tick(session, price, SWAP)
    assert spent == pytest.approx(302)
    assert sum(session.program.state.level_spend) == pytest.approx(302)


def test_layered_margin_partial_fill_and_retry_keep_fees_unscaled():
    session = _session(
        "layered_martingale", market="swap", first_order_amount=10, hard_stop_pct=0,
    )
    session.context.params.update(_execution_leverage=10, commission=0.001)
    first, = _tick(session, 100, SWAP)
    _report(session, first, "partial", 40, 0.04)
    _position(session, leg="long")
    assert not _tick(session, 100, SWAP)
    _report(session, first, "cancelled", 40, 0.04)
    retry, = _tick(session, 100, SWAP)
    assert retry.value == pytest.approx(10 - 4 - 0.04)
    _report(session, retry, "filled")
    assert not _tick(session, 100, SWAP)
    assert session.program.state.level_spend[0] == pytest.approx(10)
