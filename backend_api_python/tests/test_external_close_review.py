"""Offline user-initiated position repair tests. No broker credentials required."""

import inspect
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from flask import g

from app.services.instrument_rules import InstrumentRules
from app.services.live_trading import external_close_review as review
from app.services.live_trading import position_ownership, spot_sizing, stopped_account_sync
from app.services.live_trading.gate import GateSpotClient
from app.services.pending_orders import order_quantities

SYMBOL = "PYTH/USDT"
QTY = 69.56037
OPEN = datetime(2025, 1, 1, tzinfo=timezone.utc)


def case(venue="gate", symbol=SYMBOL, balance=0, quantity=QTY):
    rows = position_ownership.build_ownership_rows(
        account_rows=[dict(symbol=symbol, side="long", size=balance)],
        allocated_rows=[dict(strategy_id=7, symbol=symbol, size=quantity, side="long", status="stopped", market_type="spot")],
        reservation_rows=[],
    )
    return dict(strategy_id=7, user_id=4, rows=rows, symbol=symbol, side="long", context=dict(
        exchange={"exchange_id": venue}, snapshot_venue=venue, credential_id=12,
        strategy={"execution_mode": "live", "status": "stopped"}, market_type="spot", open_orders=[],
    ))


@pytest.fixture
def ledger(monkeypatch):
    leg = dict(id=11, user_id=4, strategy_id=7, strategy_run_id=8, symbol=SYMBOL, size=QTY, side="long",
               credential_id=12, entry_price=0.04308, inst_id="PYTH_USDT", market_type="spot")
    gate = MagicMock(spec=GateSpotClient)
    gate.get_accounts.return_value = []
    gate._order_trade_rows.return_value = []
    db = MagicMock()
    cur = db.cursor.return_value
    cur.rowcount = 1
    cur.fetchone.side_effect = [
        {"status": "stopped", "credential": "12"}, None,
        {"status": "stopped", "credential": "12"}, None, {"id": 11},
    ]
    cur.fetchall.return_value = []
    monkeypatch.setattr(review, "get_db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(review, "get_db_transaction", nullcontext)
    monkeypatch.setattr(review, "lock_strategy_fills", Mock())
    monkeypatch.setattr(review, "create_client", Mock(return_value=gate))
    monkeypatch.setattr(review, "list_strategy_allocations_for_account", Mock(return_value=[leg]))
    monkeypatch.setattr(review, "_fetch_position", Mock(side_effect=[leg, leg, {}]))
    monkeypatch.setattr(review, "_last_open_trade", Mock(return_value={
        "id": 77, "credential_id": 12, "strategy_run_id": 8, "created_at": OPEN}))
    monkeypatch.setattr(review, "trade_side_net_qty", Mock(return_value=QTY))
    monkeypatch.setattr(review, "record_external_flat_close", Mock(return_value=1234))
    monkeypatch.setattr(review, "repair_position_ownership", Mock())
    monkeypatch.setattr(review, "logger", Mock())
    return gate, leg, cur


def test_gate_successful_flash_swap_posts_actual_proceeds(ledger):
    gate, _, cur = ledger
    gate._order_trade_rows.side_effect = [[], [
        dict(id=23, create_time=1740000000000, sell_currency="PYTH", buy_currency="USDT",
             sell_amount="69.56037", buy_amount="2.82", status=1),
        dict(id=22, status=2, sell_currency="PYTH", buy_currency="USDT"),
    ]]
    args = case()
    assert args["rows"][0]["reconcile_strategy_id"] == 7
    assert review.review_external_close(**args)["status"] == "reconciled"
    assert gate._order_trade_rows.call_args.args[0] == "/api/v4/flash_swap/orders"
    fill = review.record_external_flat_close.call_args.kwargs
    assert fill["amount"] == QTY and fill["close_price"] == pytest.approx(2.82 / QTY)
    assert fill["exchange_fill_id"] == "gate:flash:23" and fill["strategy_run_id"] == 8
    assert not any("DELETE FROM" in c.args[0] for c in cur.execute.call_args_list)
    assert not gate._signed_request.called


@pytest.mark.parametrize("balance", [0, 0.00037, 1e-12])
def test_gate_external_exit_without_exact_receipts_never_creates_fake_trade(monkeypatch, ledger, balance):
    gate, _, cur = ledger
    gate._order_trade_rows.side_effect = [[dict(id=22, order_id="23", side="sell", amount="69.56",
                                               price="0.04055", create_time=1740000000)], []]
    gate.get_accounts.return_value = [dict(currency="PYTH", available=str(balance), locked="0")]
    monkeypatch.setattr(order_quantities._instrument_rules, "get_rules", Mock(return_value=InstrumentRules(
        key="gate:spot", symbol=SYMBOL, exchange_id="gate", market_type="spot", amount_step=0.01, min_notional=3)))
    assert review.review_external_close(**case(balance=balance if balance > 1e-10 else 0))["status"] == "adjusted"
    assert any("INSERT INTO qd_external_position_adjustments" in c.args[0] for c in cur.execute.call_args_list)
    assert any("DELETE FROM qd_strategy_positions" in c.args[0] for c in cur.execute.call_args_list)
    review.record_external_flat_close.assert_not_called()
    assert review.repair_position_ownership.call_args.kwargs["account_qty"] == balance


@pytest.mark.parametrize("symbol,market,currency", [("00152.HK", "HKStock", "HKD"), ("MSFT", "USStock", "USD")])
def test_forthright_manual_execution_uses_venue_fills(monkeypatch, ledger, symbol, market, currency):
    _, leg, _ = ledger
    leg.update(symbol=symbol, market_type=market, size=100, inst_id=symbol)
    review.trade_side_net_qty.return_value = 100
    client = Mock(is_futures=False)
    client.get_transactions.return_value = [dict(symbol=symbol, market=market, currency=currency, id="exec-1",
        order_id="order-1", side="sell", filled_qty=100, filled_avg_price=23.9, status="filled",
        filled_at="2025-04-23T11:30:00", commission=1.5, commission_ccy=currency)]
    review.create_client.return_value = client
    monkeypatch.setattr(review, "fetch_account_snapshot", Mock(return_value={
        "exchange_id": "forthright", "spot_positions": [], "open_orders": []}))
    result = review.review_external_close(**case("forthright", symbol, quantity=100))
    assert result["status"] == "reconciled"
    fill = review.record_external_flat_close.call_args.kwargs
    assert fill["commission_ccy"] == currency and fill["commission"] == 1.5
    assert fill["created_at"].astimezone(timezone.utc).hour == 3
    assert fill["market_type"] == market
    client.place_market_order.assert_not_called()


@pytest.mark.parametrize("reason", ["orders", "shared", "stop", "snapshot", "balance"])
def test_unsafe_repair_does_not_touch_strategy(reason, ledger):
    gate, _, cur = ledger
    args = case()
    if reason == "orders":
        args["context"]["open_orders"] = [{"symbol": SYMBOL}]
    elif reason == "shared":
        args["rows"][0]["allocations"].append(dict(strategy_id=8))
    elif reason == "stop":
        args["context"]["strategy"]["status"] = "running"
    elif reason == "snapshot":
        args["context"]["open_orders"] = None
    else:
        gate.get_accounts.return_value = [dict(currency="PYTH", available="0", locked="1")]
    with pytest.raises(review.ReviewBlocked, match=reason):
        review.review_external_close(**args)
    review.record_external_flat_close.assert_not_called()
    review.repair_position_ownership.assert_not_called()
    assert not any("DELETE FROM" in c.args[0] for c in cur.execute.call_args_list)


@pytest.mark.parametrize("recheck", [None, {"status": "running", "credential": "12"},
                                      {"status": "stopped", "credential": "88"}])
def test_recheck_under_lock_blocks_replay_restart_and_account_switch(ledger, recheck):
    _, _, cur = ledger
    cur.fetchone.side_effect = [{"status": "stopped", "credential": "12"}, None, recheck]
    with pytest.raises(review.ReviewBlocked):
        review.review_external_close(**case())
    review.lock_strategy_fills.assert_called_once_with(7)
    review.repair_position_ownership.assert_not_called()


@pytest.mark.parametrize("price,expected", [(0.04055, True), (0.05, False), (0, False)])
def test_small_exit_uses_actual_exchange_minimum(monkeypatch, price, expected):
    rules = InstrumentRules(key="gate:spot", symbol=SYMBOL, exchange_id="gate", market_type="spot",
                            min_amount=0.01, amount_step=0.01, min_notional=3)
    monkeypatch.setattr(order_quantities._instrument_rules, "get_rules", Mock(return_value=rules))
    monkeypatch.setattr(spot_sizing, "fetch_spot_last_price", Mock(return_value=price))
    assert order_quantities.spot_exit_below_minimum(None, exchange_id="gate", symbol=SYMBOL, quantity=QTY) is expected


def test_stopped_sweep_ignores_partial_snapshot(monkeypatch):
    monkeypatch.setattr(stopped_account_sync, "fetch_account_snapshot", Mock(return_value={"partial": True}))
    refresh = Mock()
    monkeypatch.setattr(stopped_account_sync, "refresh_account_ownership_from_snapshot", refresh)
    stopped_account_sync._refresh(4, 12, [{"strategy_id": 7, "market_type": "spot"}])
    refresh.assert_not_called()


def test_stopped_sweep_updates_account_once_for_multiple_stopped_strategies(monkeypatch):
    snapshot = Mock(return_value={"exchange_id": "gate", "spot_positions": [], "open_orders": []})
    monkeypatch.setattr(stopped_account_sync, "fetch_account_snapshot", snapshot)
    for name in ("refresh_account_ownership_from_snapshot", "persist_fresh_account_mirror",
                 "resolve_exchange_config", "create_client", "reconcile_spot_exit_residuals"):
        monkeypatch.setattr(stopped_account_sync, name, Mock())
    stopped_account_sync._refresh(4, 12, [{"strategy_id": sid, "market_type": "spot"} for sid in [7, 8]])
    snapshot.assert_called_once_with(user_id=4, credential_id=12)
    stopped_account_sync.persist_fresh_account_mirror.assert_called_once_with(
        rows=[], user_id=4, credential_id=12, exchange_id="gate", market_type="spot")
    assert stopped_account_sync.reconcile_spot_exit_residuals.call_count == 2


@pytest.mark.parametrize("symbol,balance", [("00152.HK", 1), ("MSFT", 0.001), (SYMBOL, QTY - 0.001)])
def test_no_repair_prompt_for_fractional_shares_or_rounding(symbol, balance):
    assert "reconcile_strategy_id" not in case(symbol=symbol, balance=balance)["rows"][0]


@pytest.mark.parametrize("row", [{"available": "0", "locked": "0"},
                                 {"currency": "PYTH", "available": "0", "locked": "invalid"}])
def test_malformed_spot_balance_cannot_clear_a_position(row, ledger):
    gate, _, cur = ledger
    gate.get_accounts.return_value = [row]
    with pytest.raises(spot_sizing.LiveTradingError):
        review.review_external_close(**case())
    assert not any("DELETE FROM" in c.args[0] for c in cur.execute.call_args_list)


def test_zero_account_repair_uses_fresh_snapshot_and_ignores_submitted_quantity(app, monkeypatch, ledger):
    from app.routes import strategy_position_ownership_routes as routes

    args = case()
    args["context"]["allowed"] = {SYMBOL}
    load = Mock(return_value=(args["rows"], args["context"]))
    monkeypatch.setattr(routes, "_load_ownership_rows", load)
    monkeypatch.setattr(routes, "_repair_guard", lambda *a: nullcontext())
    with app.test_request_context("/api/strategies/position-ownership/repair", method="POST", json={
        "id": 7, "symbol": SYMBOL, "side": "long", "action": "reconcile_external_close",
        "user_id": 99, "quantity": 100, "price": 6,
    }):
        g.user_id = 4
        response = inspect.unwrap(routes.repair_position_ownership_route)()
    assert response.get_json()["data"] == {"status": "adjusted"}
    load.assert_called_once_with(7, 4, fresh=True, review=True)
    review.record_external_flat_close.assert_not_called()
    assert review.repair_position_ownership.call_args.kwargs["user_id"] == 4


def test_small_market_sell_is_retired_without_broker_failure_or_user_warning(monkeypatch, ledger):
    from app.services import pending_order_worker as worker_module
    from app.services.live_trading import position_query
    from app.services.strategy_runtime import exit_residuals

    gate, _, cur = ledger
    gate.get_accounts.return_value = [dict(currency="PYTH", available=str(QTY), locked="0")]
    ctx = SimpleNamespace(strategy_id=7, strategy_user_id=4, signal_type="close_long", symbol=SYMBOL, amount=QTY,
                          cfg={"user_id": 4}, exchange_config={"exchange_id": "gate"},
                          safe_exchange_config={}, exchange_id="gate", market_category="Crypto", market_type="spot")
    monkeypatch.setattr(worker_module, "build_live_order_context", lambda **kw: ctx)
    monkeypatch.setattr(worker_module, "create_client", lambda *a, **kw: gate)
    monkeypatch.setattr(worker_module, "get_db_connection", review.get_db_connection)
    monkeypatch.setattr(worker_module, "append_strategy_log", Mock())
    monkeypatch.setattr(worker_module, "LiveOrderNotifier", Mock())
    monkeypatch.setattr(worker_module, "MarketOrderExecutor", Mock())
    monkeypatch.setattr(worker_module, "resolve_reduce_only_quantity", Mock(return_value=(QTY, {"resolved": QTY})))
    monkeypatch.setattr(position_query, "query_exchange_position_size", Mock(return_value=QTY))
    monkeypatch.setattr(exit_residuals, "reconcile_spot_exit_residuals", Mock())
    monkeypatch.setattr(order_quantities._instrument_rules, "get_rules", Mock(return_value=InstrumentRules(
        key="gate:spot", symbol=SYMBOL, exchange_id="gate", market_type="spot", amount_step=0.01, min_notional=3)))
    monkeypatch.setattr(spot_sizing, "fetch_spot_last_price", Mock(return_value=0.04055))
    worker = object.__new__(worker_module.PendingOrderWorker)
    for name in ("_notifier", "_load_notification_config", "_load_strategy_name", "_register_pending_order_binding",
                 "_sync_positions_best_effort", "_mark_failed", "_log_live_order_sizing"):
        setattr(worker, name, MagicMock())
    worker._execute_live_order(order_id=15, order_row={"amount": QTY, "user_id": 4},
                               payload={"amount": QTY, "order_mode": "market"})
    worker_module.MarketOrderExecutor.assert_not_called()
    worker._mark_failed.assert_not_called()
    worker_module.append_strategy_log.assert_not_called()
    exit_residuals.reconcile_spot_exit_residuals.assert_called_once()
    sql, params = cur.execute.call_args.args
    assert "status = 'cancelled'" in sql and "sent_at IS NULL" in sql and params == (15, 7)
    gate._signed_request.assert_not_called()
