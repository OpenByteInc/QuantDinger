from unittest.mock import Mock

import pytest

from app.services import trading_executor as runtime
from app.services.strategy_runtime import hk_order_sizing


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
