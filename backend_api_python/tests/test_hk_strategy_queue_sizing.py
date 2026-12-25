import sys
from unittest.mock import Mock

import pytest

from app.services import trading_executor as runtime
from app.services.ai_investment_runtime import orders
from app.services.strategy_runtime import hk_order_sizing
from app.services.strategy_v2 import live_execution
from app.services.strategy_v2.runtime import OrderIntent


@pytest.fixture
def runner(monkeypatch):
    executor = runtime.TradingExecutor.__new__(runtime.TradingExecutor)
    executor._load_strategy = lambda _: {"user_id": 12, "status": "running", "market_category": "HKStock"}
    executor.runtime_guard = None
    executor.runtime_fencing_token = lambda _: 0
    executor.order_gateway = Mock()
    executor.order_gateway.has_inflight.return_value = False
    executor.order_gateway.submit.return_value = 81
    monkeypatch.setattr(runtime, "equity_order_session_error", lambda _: "")
    monkeypatch.setattr("app.services.strategy_live_guard.validate_strategy_signal_direction", lambda *a: None)
    monkeypatch.setattr("app.services.exchange_execution.resolve_exchange_config", lambda *a, **kw: {})
    monkeypatch.setattr("app.services.live_trading.position_ownership.supports_position_coexistence", lambda *a: False)
    logs = Mock()
    monkeypatch.setattr(runtime, "append_strategy_log", logs)
    return executor, logs


def _submit_hk_plan(executor, reference=14.66, price=14.70, owned=0, goal=1000, actual=None, session=None):
    key = "HKStock:00175.HK"
    obs = dict(prices={key: reference}, sizes={key: owned} if owned else {}, equity=50000,
               eligible=[key], weights={key: owned * reference / 500})
    state = dict(obs, prices={key: price}, weights={key: owned * price / 500})
    plan = dict(symbol=key, pct=round(goal * reference / 500, 4), lot_shares=1000)
    row = dict(cycle_id="a" * 32, decision=dict(targets=[plan]), observation=obs)
    target, = orders(row, state, dict(market="HKStock", frequency="adaptive", cap=100))
    if session:
        (intent,), _ = session.evaluate_price_tick({key: price}, timestamp="2026-12-23 03:50:26Z", ai_targets=[target])
    else:
        intent = OrderIntent(key, "target_percent", target["pct"] / 100,
                             reason="ai_allocation", client_order_id=target["ref"])
    held = owned if actual is None else actual
    executor._get_current_positions = lambda sid, symbol: [dict(side="long", size=held, entry_price=reference)] if held else []
    errors = []
    ok = executor._execute_strategy_v2_intent(
        strategy_id=7, strategy_run_id=42, strategy_name="test", intent=intent, frames={},
        candidates=[dict(symbol="00175.HK", key=key, market="HKStock", market_type="spot", exchange_id="forthright")],
        initial_capital=50000, strategy_equity=50000, leverage=1, execution_mode="live",
        notification_config={}, trading_config={}, exchange_config={"exchange_id": "forthright", "credential_id": 1},
        signal_ts=1797997500, current_price_override=price, ai_plan=target, on_reject=errors.append,
        direction_mode="long_only")
    return ok, errors


@pytest.mark.skipif(sys.platform != "linux", reason="The isolated live strategy runner requires Linux")
def test_hk_ai_sandbox_preserves_the_exact_lot_and_order_reference(runner, monkeypatch):
    import pandas as pd
    from app.services.ai_investment import source

    executor, _ = runner
    key = "HKStock:00175.HK"
    cfg = dict(market="HKStock", frequency="adaptive", instruments=[key], drawdown=10, stop=0, take=0)
    bars = pd.DataFrame(dict(open=[14.6], high=[14.8], low=[14.4], close=[14.66], volume=[10000]),
                        index=pd.date_range("2026-12-22", periods=1, tz="UTC"))
    monkeypatch.setattr(hk_order_sizing, "board_lot_rule", lambda _: {"lot_size": 1000})
    session = runtime.StrategyV2LiveSession(code=source(cfg), frames={key: bars}, initial_capital=50000)
    try:
        assert _submit_hk_plan(executor, session=session) == (True, [])
        request = executor.order_gateway.submit.call_args.args[0]
        assert request.client_order_id == "ai-" + "a" * 32 + "-0"
        assert request.quantity == 1000 and request.reference_price == 14.70
        assert not session.evaluate_price_tick({key: 14.70}, timestamp="2026-12-23 03:50:27Z")[0]
        executor.order_gateway.submit.assert_called_once()
    finally:
        session.close()


@pytest.mark.parametrize("reference,price,owned,goal,action", [
    (14.66, 14.70, 0, 1000, "open_long"), (14.69, 14.69, 0, 1000, "open_long"),
    (14.66, 14.70, 1000, 2000, "add_long"), (14.69, 14.65, 2000, 1000, "reduce_long"),
    (14.69, 14.65, 1000, 0, "close_long"),
])
def test_hk_order_preserves_one_lot_to_queue(runner, monkeypatch, reference, price, owned, goal, action):
    executor, _ = runner
    monkeypatch.setattr(hk_order_sizing, "board_lot_rule", lambda _: {"lot_size": 1000})
    assert _submit_hk_plan(executor, reference, price, owned, goal) == (True, [])
    executor.order_gateway.submit.assert_called_once()
    request = executor.order_gateway.submit.call_args.args[0]
    assert (request.action, request.quantity, request.reference_price) == (action, 1000, price)
    assert request.client_order_id == "ai-" + "a" * 32 + "-0"
    assert request.sizing["entry_pct"] == pytest.approx(price * 2)


@pytest.mark.parametrize("reason", ["lotChanged", "lotUnavailable", "inflight", "invalidated"])
def test_hk_local_rejection_returns_cause_without_queueing(runner, monkeypatch, reason):
    executor, _ = runner
    def rule(_):
        if reason == "lotUnavailable":
            raise ValueError("lotUnavailable")
        return {"lot_size": 500 if reason == "lotChanged" else 1000}
    monkeypatch.setattr(hk_order_sizing, "board_lot_rule", rule)
    executor.order_gateway.has_inflight.return_value = reason == "inflight"
    assert _submit_hk_plan(executor, actual=1000 if reason == "invalidated" else 0) == (False, [reason])
    executor.order_gateway.submit.assert_not_called()


@pytest.mark.parametrize("reason", ["circuit", "authorization", "exitCooldown"])
def test_hk_gateway_rejection_reaches_plan(runner, monkeypatch, reason):
    executor, _ = runner
    monkeypatch.setattr(hk_order_sizing, "board_lot_rule", lambda _: {"lot_size": 1000})
    gateway = live_execution.StrategyV2OrderGateway()
    executor.order_gateway = gateway
    monkeypatch.setattr(gateway, "has_inflight", lambda _: False)
    monkeypatch.setattr(gateway, "_assert_runtime_fence", lambda _: None)
    monkeypatch.setattr(gateway, "_failure_circuit_open", lambda _: reason == "circuit")
    monkeypatch.setattr(live_execution, "authorization_block_reason", lambda **kw: reason == "authorization")
    monkeypatch.setattr(gateway, "_exit_size_retry_deferred", lambda _: reason == "exitCooldown")
    assert _submit_hk_plan(executor) == (False, [reason])


@pytest.mark.parametrize("broker", ["forthright", "tiger"])
@pytest.mark.parametrize("symbol,quantity,price,lot,expected", [
    ("03968.HK", 289.2960462873674, 51.85, 500, 0),
    ("00941.HK", 193.050193050193, 77.7, 500, 0),
    ("06808.HK", 7170.350227454992, .985, 500, 7000),
    ("01112.HK", 325.851031551802, 22.78, 500, 0),
    ("01088.HK", 298.509025630298, 39.4, 500, 0),
    ("02419.HK", 159.848818114772, 53.45, 100, 100),
    ("00780.HK", 811.039546693182, 8.37, 400, 800),
    ("02723.HK", 61.796409512527, 22.88, 100, 0),
])
@pytest.mark.parametrize("action", ["open_long", "add_long", "reduce_long", "close_long"])
def test_hk_orders_are_sized_before_queue_and_budget(runner, monkeypatch, broker, symbol, quantity, price, lot, expected, action):
    executor, logs = runner
    monkeypatch.setattr(hk_order_sizing, "board_lot_rule", lambda _: {"lot_size": lot})
    result = executor._execute_signal(
        strategy_id=7, strategy_run_id=42, symbol=symbol, signal_type=action,
        script_base_qty=quantity, current_price=price, market_category="HKStock",
        market_type="spot", execution_mode="live", initial_capital=100000,
        exchange_config={"exchange_id": broker, "credential_id": 1},
    )
    assert result == bool(expected)
    if not expected:
        executor.order_gateway.submit.assert_not_called()
        assert "belowBoardLot" in str(logs.call_args)
        assert f"one_lot_value={lot * price:.2f} HKD" in str(logs.call_args)
        assert "Order queued:" not in str(logs.call_args_list)
    else:
        request = executor.order_gateway.submit.call_args.args[0]
        assert request.quantity == expected
        assert request.quantity <= quantity
        assert request.sizing["entry_pct"] == pytest.approx(expected * price / 100000 * 100)
        assert f"quantity={expected} " in logs.call_args.args[2]


def test_unavailable_rules_skip_locally(runner, monkeypatch):
    executor, logs = runner
    monkeypatch.setattr(hk_order_sizing, "board_lot_rule", Mock(side_effect=ValueError("brokerAccounts.forthright.lotUnavailable")))
    assert not executor._execute_signal(
        strategy_id=7, symbol="00700.HK", signal_type="open_long", script_base_qty=100,
        current_price=100, market_category="HKStock", market_type="spot", execution_mode="live",
        initial_capital=100000, exchange_config={"exchange_id": "forthright"},
    )
    executor.order_gateway.submit.assert_not_called()
    assert "lotUnavailable" in str(logs.call_args)


@pytest.mark.parametrize("market,broker,mode,quantity", [
    ("USStock", "forthright", "live", .15),
    ("USStock", "alpaca", "live", .15),
    ("Crypto", "binance", "live", .00001),
    ("HKStock", "forthright", "signal", 193.05),
    ("HKStock", "forthright", "live", 0),
])
def test_other_markets_and_close_all_keep_quantity(monkeypatch, market, broker, mode, quantity):
    monkeypatch.setattr(hk_order_sizing, "board_lot_rule", lambda _: pytest.fail("Must not read HK rules"))
    assert hk_order_sizing.size_hk_order(quantity=quantity, symbol="fixture", market=market,
        broker=broker, execution_mode=mode) == (quantity, None)
