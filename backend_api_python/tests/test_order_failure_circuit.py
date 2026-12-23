"""Cross-order circuits use a disposable database and never contact a venue."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import strategy_lifecycle as lifecycle
from app.services.pending_order_worker import PendingOrderWorker
from app.services.pending_orders import submission_recovery
from app.services.strategy_v2 import live_execution
from tests.test_order_failure_stop import ledger  # noqa: F401
from tests.test_strategy_v2_order_gateway import _request


def scoped_counts(ledger):
    return sorted(row["state_json"]["count"] for row in ledger.query(
        "SELECT state_json FROM strategy_runtime_state WHERE state_key LIKE 'order_failures:%%'"
    ))


def batch_leg(ledger, oid, **kwargs):
    return ledger.add(oid, payload_json=json.dumps({"rebalance_group_id": f"round-{oid}"}), **kwargs)


@pytest.mark.parametrize("reason", [
    "ibkr_order_failed:Inactive", "ibkr_order_failed:Invalid contract",
    "tiger_exception:brokerAccounts.forthright.wholeBoardLot",
    "webull_order_failed:Order rejected", "OKX error 51008 insufficient margin",
    "binance invalid API key", "gate BALANCE_NOT_ENOUGH", "Bybit error 170130",
    "bitget invalid quantity", "htx order rejected", "alpaca insufficient buying power",
    "contract delisted",
])
def test_definitive_broker_errors_count_for_entries_and_exits(reason):
    for action in ("open_long", "add_short", "close_long", "reduce_short"):
        assert lifecycle.counts_toward_order_failure_stop(reason, action)


@pytest.mark.parametrize("reason", [
    "strategyV2.noMarketData:USStock:ROST", "marketData.rate_limited",
    "marketData.incomplete", "strategyRuntime.liveStalePrice",
    "HTTP 503 Service Unavailable", "network timeout", "rate limit exceeded",
    "Order price exceeds the allowable range", "market is closed",
    "brokerAccounts.forthright.executionUnknown",
    'could not translate host name "postgres" to address',
])
def test_transient_failures_do_not_count(reason):
    assert not lifecycle.counts_toward_order_failure_stop(reason, "close_long")


@pytest.mark.parametrize("reason", ["min_notional", "minimum_trade_unit", "below lot step/minqty"])
def test_minimum_entry_size_counts_but_exit_dust_keeps_its_guard(reason):
    assert lifecycle.counts_toward_order_failure_stop(reason, "open_long")
    assert not lifecycle.counts_toward_order_failure_stop(reason, "close_long")


def test_sibling_success_new_ids_and_worker_recovery_do_not_erase_failed_leg(ledger):
    for index in range(5):
        oid = index * 2 + 1
        batch_leg(ledger, oid, symbol="ROST", signal_type="close_long", amount=index + 1)
        ledger.worker._mark_failed(oid, "ibkr_order_failed:Inactive")
        if index < 4:
            batch_leg(ledger, oid + 1, symbol="AAPL")
            ledger.worker._mark_sent(oid + 1, exchange_order_id=str(oid + 1), filled=1, final_filled=True)
            ledger.worker = object.__new__(PendingOrderWorker)
            ledger.worker._register_pending_order_binding = Mock()
            assert ledger.query("SELECT status FROM qd_strategies_trading")[0]["status"] == "running"
    assert scoped_counts(ledger) == [0, 5]
    assert ledger.query("SELECT status FROM qd_strategies_trading")[0]["status"] == "stopped"
    commands = ledger.query("SELECT * FROM qd_strategy_commands")
    assert len(commands) == 1
    assert commands[0]["payload_json"]["close_positions"] is False


@pytest.mark.parametrize("broker", [False, True])
def test_acceptance_then_terminal_rejection_cannot_reset_circuit(ledger, broker):
    for oid in range(1, 6):
        batch_leg(ledger, oid)
        ledger.worker._mark_sent(oid, exchange_order_id=f"venue-{oid}")
        update = ledger.worker._update_alpaca_sent_order_snapshot if broker else ledger.worker._update_live_sent_order_snapshot
        args = dict(order_id=oid, status="failed", exchange_status="rejected", filled=0,
                    avg_price=0, exchange_response_json="{}")
        if broker:
            args["final"] = False
        update(**args)
        update(**args)
        assert scoped_counts(ledger) == [oid]
    assert ledger.count() == 5
    assert len(ledger.query("SELECT * FROM qd_strategy_commands")) == 1


@pytest.mark.parametrize("difference", [
    {"credential_id": 8}, {"exchange_id": "okx"}, {"market_type": "spot"},
    {"symbol": "ETH/USDT"}, {"signal_type": "close_short"},
])
def test_other_account_market_or_operation_fill_does_not_clear_failures(ledger, difference):
    for oid in range(1, 5):
        ledger.fail(batch_leg(ledger, oid))
    batch_leg(ledger, 5, **difference)
    ledger.worker._mark_sent(5, exchange_order_id="filled-5", filled=1, final_filled=True)
    assert scoped_counts(ledger) == [0, 4]
    ledger.fail(batch_leg(ledger, 6))
    assert ledger.count() == 5


def test_same_operation_fill_clears_only_older_failures(ledger):
    for oid in range(1, 5):
        ledger.fail(batch_leg(ledger, oid))
    batch_leg(ledger, 5)
    ledger.worker._mark_sent(5, exchange_order_id="fill-5", filled=1, final_filled=True)
    assert scoped_counts(ledger) == [0]
    batch_leg(ledger, 6)
    ledger.worker._mark_sent(6, exchange_order_id="late-6")
    ledger.fail(batch_leg(ledger, 7))
    ledger.worker._mark_sent(6, exchange_order_id="late-6", filled=1, final_filled=True)
    assert scoped_counts(ledger) == [1]


def test_transient_results_do_not_erase_previous_definitive_failures(ledger):
    for oid in range(1, 5):
        ledger.fail(batch_leg(ledger, oid))
    for oid, reason in enumerate(("marketData.incomplete", "HTTP 429", "network timeout"), 5):
        ledger.fail(batch_leg(ledger, oid), reason)
    assert scoped_counts(ledger) == [4]
    ledger.fail(batch_leg(ledger, 8))
    assert ledger.count() == 5


def test_open_circuit_blocks_new_intents_and_already_claimed_submissions(ledger, monkeypatch):
    ledger.add(20, status="processing")
    for oid in range(1, 6):
        ledger.fail(ledger.add(oid))
    monkeypatch.setattr(live_execution, "get_db_connection", ledger.connect)
    monkeypatch.setattr(submission_recovery, "get_db_connection", ledger.connect)
    gateway = live_execution.StrategyV2OrderGateway()
    create = Mock(side_effect=AssertionError("A stopped run must not create another intent"))
    monkeypatch.setattr(live_execution.OrderIntentService, "create_from_signal", create)
    assert gateway.submit(_request(strategy_run_id=11, user_id=3)) is None
    create.assert_not_called()
    with pytest.raises(RuntimeError, match="submission_lease_lost"):
        ledger.worker._prepare_submission(order_id=20, exchange_id="okx", market_type="swap", client_order_id="blocked")
    ledger.worker._register_pending_order_binding.assert_not_called()
    assert not ledger.query("SELECT client_order_id FROM pending_orders WHERE id=20")[0]["client_order_id"]


def test_grid_purpose_count_survives_sibling_success_and_actor_recovery(monkeypatch):
    from app.services.grid.engine import GridEngine

    monkeypatch.setattr("app.services.grid.engine.append_strategy_log", Mock())
    monkeypatch.setenv("GRID_ORDER_ERROR_STOP_THRESHOLD", "5")
    def engine():
        return GridEngine(575, "ETH/USDT", {"initial_capital": 1000, "market_type": "spot"},
                          {"exchange_id": "bybit", "credential_id": 7},
                          create_client_fn=Mock(), enqueue_market=Mock())
    first = engine()
    for _ in range(4):
        first._record_order_error("long_exit", RuntimeError("invalid quantity"))
        first._record_order_success("short_entry")
        first._record_order_error("long_exit", RuntimeError("marketData.incomplete"))
    resumed = engine()
    resumed.restore_actor_snapshot(first.actor_snapshot())
    assert not resumed.stop_requested
    resumed._record_order_error("long_exit", RuntimeError("invalid quantity"))
    assert resumed.stop_requested
    assert resumed._paused_entries


@pytest.fixture
def rejection_projector(ledger, monkeypatch):
    from app.services.execution_streams import processor as module

    monkeypatch.setattr(module, "get_db_connection", ledger.connect)
    monkeypatch.setattr(module, "posted_totals", lambda *a: {"quantity": 0, "average": 0, "quote": 0})
    monkeypatch.setattr(module, "load_strategy_configs", lambda *a: {"user_id": 3})
    monkeypatch.setattr(module, "resolve_exchange_config", lambda *a, **k: {})
    monkeypatch.setattr(module, "bind_instrument_product_contract", lambda cfg, *a, **k: cfg)
    monkeypatch.setattr(module, "create_client", lambda *a, **k: object())
    projector = module.ExecutionEventProcessor()
    monkeypatch.setattr(projector, "_already_projected", lambda *a: False)
    monkeypatch.setattr(projector, "_fees", lambda *a, **k: ({}, 0))
    monkeypatch.setattr(projector, "_incremental_fees", lambda *a: ({}, 0))
    return projector


def test_websocket_rejections_stop_once_without_fabricating_fills(ledger, rejection_projector):
    for oid in range(1, 6):
        batch_leg(ledger, oid, status="sent")
        event = {"order_status": "rejected", "is_cumulative": True, "raw_json": '{"rejectReason":"Invalid contract"}'}
        binding = {"pending_order_id": oid, "strategy_id": 7}
        rejection_projector._project_pending_order(event, binding)
        rejection_projector._project_pending_order(event, binding)
        assert scoped_counts(ledger) == [oid]
    assert ledger.count() == 5
    assert len(ledger.query("SELECT * FROM qd_strategy_commands")) == 1
    assert not ledger.query("SELECT * FROM qd_strategy_trades")


def test_grid_rejection_replay_and_cancel_are_not_counted_twice(ledger, rejection_projector):
    engine = Mock()
    runner = SimpleNamespace(engine=engine, exchange_config={})
    for oid, status in ((1, "rejected"), (2, "cancelled")):
        ledger.query("""INSERT INTO qd_grid_resting_orders
            (id,strategy_id,symbol,purpose,side,price,quantity,status)
            VALUES (%s,7,'TEST','long_entry','buy',100,1,'open')""", (oid,))
        event = {"order_status": status, "is_cumulative": True, "_runner": runner,
                 "rejection_reason": "invalid quantity"}
        rejection_projector._project_grid(event, {"owner_id": oid, "strategy_id": 7})
        rejection_projector._project_grid(event, {"owner_id": oid, "strategy_id": 7})
    engine._record_order_error.assert_called_once()
    assert engine._record_order_error.call_args.args[0] == "long_entry"
    assert str(engine._record_order_error.call_args.args[1]) == "invalid quantity"
    engine.on_order_filled.assert_not_called()


@pytest.mark.parametrize("broker", [False, True])
def test_late_price_band_rejection_still_waits_for_recovery(ledger, broker):
    for oid in range(1, 7):
        batch_leg(ledger, oid, status="sent")
        args = dict(order_id=oid, status="failed", exchange_status="rejected", filled=0, avg_price=0,
                    exchange_response_json=json.dumps({"rejectReason": "Order price exceeds the allowable range"}))
        if broker:
            ledger.worker._update_alpaca_sent_order_snapshot(**args, final=False)
        else:
            ledger.worker._update_live_sent_order_snapshot(**args)
    assert not scoped_counts(ledger)
    assert not ledger.query("SELECT * FROM qd_strategy_commands")


def test_stream_and_rest_preserve_rejection_separately_from_cancellation():
    from app.services.execution_streams.events import normalize_status
    from app.services.grid.fill_units import order_status_from_data

    for raw in ("Rejected", "rejected"):
        assert normalize_status(raw) == "rejected"
        assert order_status_from_data({"status": raw}) == "rejected"
    for raw in ("cancelled", "expired"):
        assert normalize_status(raw) == "cancelled"
        assert order_status_from_data({"status": raw}) == "cancelled"


def test_zero_fill_rejections_reach_the_projector_without_inventing_execution(monkeypatch):
    from app.services.execution_streams import normalizers
    from app.services.execution_streams.fill_snapshot import complete_snapshot

    rejected = [
        normalizers.parse_binance({"e": "executionReport", "X": "REJECTED", "t": -1, "l": "0", "s": "BTCUSDT", "i": 11}, market_type="spot"),
        normalizers.parse_okx({"arg": {"channel": "orders", "instType": "SPOT"}, "data": [{"state": "rejected", "ordId": "12"}]}),
        normalizers.parse_bitget({"arg": {"topic": "order"}, "data": [{"orderStatus": "rejected", "orderId": "13", "qty": "99", "cumExecQty": "0"}]}),
        normalizers.parse_alpaca({"stream": "trade_updates", "data": {"event": "rejected", "order": {"id": "14", "filled_qty": "0"}}}),
    ]
    monkeypatch.setattr("app.services.grid.exchange_orders.wait_grid_market_fill",
                        Mock(side_effect=AssertionError("An explicit zero-fill rejection needs no fill query")))
    for events in rejected:
        assert len(events) == 1
        event = events[0]
        assert event.order_status == "rejected"
        assert event.quantity == event.cumulative_quantity == 0
        snapshot = {"order_status": event.order_status, "quantity": event.quantity, "cumulative_quantity": event.cumulative_quantity}
        assert complete_snapshot(snapshot) == snapshot
