"""Regression tests for spot grid base-currency fee fallback."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.grid import fill_handler
from app.services.grid.engine import GridEngine
from app.services.grid.resting_orders_repo import GridRestingOrder
from app.services.live_trading.grid_cells import GridCellState
from app.services.live_trading.leg_context import LegContext


def test_apply_grid_fill_spot_buy_falls_back_to_scalar_base_commission(monkeypatch):
    position_calls = []
    trade_calls = []

    monkeypatch.setattr(
        fill_handler,
        "resolve_leg_context",
        lambda **kwargs: LegContext(market_type="spot", credential_id=1),
    )
    monkeypatch.setattr(
        fill_handler,
        "apply_fill_to_local_position",
        lambda **kwargs: position_calls.append(kwargs) or (None, None, None),
    )
    monkeypatch.setattr(
        fill_handler,
        "record_trade",
        lambda **kwargs: trade_calls.append(kwargs) or 1,
    )

    order = GridRestingOrder(
        id=11,
        strategy_id=7,
        symbol="BTC/USDT",
        cell_index=0,
        purpose="long_entry",
        side="buy",
        pos_side="long",
        price=100.0,
        quantity=1.0,
    )

    fill_handler.apply_grid_fill_to_local_state(
        7,
        "BTC/USDT",
        order,
        1.0,
        100.0,
        {"market_type": "spot"},
        commission=0.01,
        commission_ccy="BTC",
    )

    assert len(position_calls) == 1
    assert position_calls[0]["filled"] == pytest.approx(0.99)
    assert len(trade_calls) == 1
    assert trade_calls[0]["amount"] == pytest.approx(1.0)
    assert trade_calls[0]["fees_by_ccy"] == {"BTC": pytest.approx(0.01)}


def test_apply_grid_fill_spot_sell_falls_back_to_lowercase_base_commission(monkeypatch):
    position_calls = []
    trade_calls = []

    monkeypatch.setattr(
        fill_handler,
        "resolve_leg_context",
        lambda **kwargs: LegContext(market_type="spot", credential_id=1),
    )
    monkeypatch.setattr(
        fill_handler,
        "apply_fill_to_local_position",
        lambda **kwargs: position_calls.append(kwargs) or (11.0, None, 100.0),
    )
    monkeypatch.setattr(
        fill_handler,
        "record_trade",
        lambda **kwargs: trade_calls.append(kwargs) or 2,
    )

    order = GridRestingOrder(
        id=12,
        strategy_id=7,
        symbol="BTC/USDT",
        cell_index=0,
        purpose="long_exit",
        side="sell",
        pos_side="long",
        price=110.0,
        quantity=0.98,
    )

    fill_handler.apply_grid_fill_to_local_state(
        7,
        "BTC/USDT",
        order,
        0.98,
        110.0,
        {"market_type": "spot"},
        commission=0.01,
        commission_ccy="btc",
    )

    assert position_calls[0]["filled"] == pytest.approx(0.99)
    assert trade_calls[0]["fees_by_ccy"] == {"BTC": pytest.approx(0.01)}


@pytest.mark.parametrize(
    ("market_type", "commission", "commission_ccy", "fees_by_ccy", "expected_filled"),
    [
        ("spot", 1.0, "USDT", None, 1.0),
        ("spot", 1.0, "USDT", {"USDT": 1.0}, 1.0),
        ("spot", 1.0, "USDT", {"BTC": 0.02}, 0.98),
        ("spot", 0.5, "MIXED", None, 1.0),
        ("swap", 0.01, "BTC", None, 1.0),
    ],
)
def test_apply_grid_fill_preserves_quote_swap_and_explicit_breakdown_semantics(
    monkeypatch,
    market_type,
    commission,
    commission_ccy,
    fees_by_ccy,
    expected_filled,
):
    position_calls = []

    monkeypatch.setattr(
        fill_handler,
        "resolve_leg_context",
        lambda **kwargs: LegContext(market_type=market_type, credential_id=1),
    )
    monkeypatch.setattr(
        fill_handler,
        "apply_fill_to_local_position",
        lambda **kwargs: position_calls.append(kwargs) or (None, None, None),
    )
    monkeypatch.setattr(fill_handler, "record_trade", lambda **kwargs: 1)

    order = GridRestingOrder(
        id=13,
        strategy_id=7,
        symbol="BTC/USDT",
        cell_index=0,
        purpose="long_entry",
        side="buy",
        pos_side="long",
        price=100.0,
        quantity=1.0,
    )

    fill_handler.apply_grid_fill_to_local_state(
        7,
        "BTC/USDT",
        order,
        1.0,
        100.0,
        {"market_type": market_type},
        commission=commission,
        commission_ccy=commission_ccy,
        fees_by_ccy=fees_by_ccy,
    )

    assert position_calls[0]["filled"] == pytest.approx(expected_filled)


def test_apply_grid_fill_uses_resolved_leg_market_type_when_config_omits_it(monkeypatch):
    position_calls = []

    monkeypatch.setattr(
        fill_handler,
        "resolve_leg_context",
        lambda **kwargs: LegContext(market_type="spot", credential_id=1),
    )
    monkeypatch.setattr(
        fill_handler,
        "apply_fill_to_local_position",
        lambda **kwargs: position_calls.append(kwargs) or (None, None, None),
    )
    monkeypatch.setattr(fill_handler, "record_trade", lambda **kwargs: 1)

    order = GridRestingOrder(
        id=14,
        strategy_id=7,
        symbol="BTC/USDT",
        cell_index=0,
        purpose="long_entry",
        side="buy",
        pos_side="long",
        price=100.0,
        quantity=1.0,
    )

    fill_handler.apply_grid_fill_to_local_state(
        7,
        "BTC/USDT",
        order,
        1.0,
        100.0,
        {},
        commission=0.01,
        commission_ccy="BTC",
    )

    assert position_calls[0]["filled"] == pytest.approx(0.99)


def test_grid_engine_on_order_filled_spot_base_fee_updates_cell_and_exit_order(monkeypatch):
    cell = SimpleNamespace(index=0, lower_price=100.0, upper_price=110.0)
    state = SimpleNamespace(state=GridCellState.IDLE, leg_size=0.0, leg_entry_price=0.0, extra={})

    monkeypatch.setattr("app.services.grid.fill_handler.apply_grid_fill_to_local_state", lambda *a, **k: None)
    monkeypatch.setattr("app.services.grid.engine.append_strategy_log", lambda *a, **k: None)

    engine = object.__new__(GridEngine)
    engine.strategy_id = 7
    engine.symbol = "BTC/USDT"
    engine.trading_config = {"market_type": "spot"}
    engine._order_errors_by_purpose = {}
    engine._levels_and_cells = lambda: ([], [cell])
    engine._cell_record = lambda index: state
    engine._paused_entries = True
    engine._ensure_cell_exit_coverage = MagicMock(return_value=True)
    engine._orders = MagicMock()
    engine._orders.has_open_for_cell.return_value = False
    engine._cells = MagicMock()

    def update_cell(*args, **kwargs):
        state.__dict__.update(kwargs)
        return True

    engine._cells.update_state.side_effect = update_cell

    opening = GridRestingOrder(
        id=21,
        strategy_id=7,
        symbol="BTC/USDT",
        cell_index=0,
        purpose="long_entry",
        side="buy",
        pos_side="long",
    )
    engine.on_order_filled(opening, 1.0, 100.0, commission=0.01, commission_ccy="BTC")

    assert state.state == GridCellState.LONG_HELD
    assert state.leg_size == pytest.approx(0.99)
    assert state.leg_entry_price == pytest.approx(100.0)
    engine._ensure_cell_exit_coverage.assert_called_once()
    assert engine._ensure_cell_exit_coverage.call_args.kwargs["quantity"] == pytest.approx(0.99)

    closing = GridRestingOrder(
        id=22,
        strategy_id=7,
        symbol="BTC/USDT",
        cell_index=0,
        purpose="long_exit",
        side="sell",
        pos_side="long",
    )
    engine.on_order_filled(closing, 0.98, 110.0, commission=0.01, commission_ccy="BTC")

    assert state.state == GridCellState.IDLE
    assert state.leg_size == pytest.approx(0.0)


def test_grid_engine_startup_initial_fill_falls_back_to_scalar_base_fee():
    engine = object.__new__(GridEngine)
    engine.symbol = "BTC/USDT"
    engine.cfg = SimpleNamespace(market_type="spot")
    engine._startup_initial_fills = []

    engine._remember_startup_initial_fill(
        "open_long",
        1.0,
        None,
        commission=0.01,
        commission_ccy="BTC",
    )

    assert engine._startup_initial_fills == [
        {"signal_type": "open_long", "quantity": pytest.approx(0.99)}
    ]
