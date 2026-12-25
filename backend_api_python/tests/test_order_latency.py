"""Offline regression tests for live submission and fill reconciliation."""

import json
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import pending_order_worker as worker_module
from app.services.live_trading import adapters
from app.services.live_trading.base import LiveOrderResult, LiveTradingError
from app.services.live_trading.binance import BinanceFuturesClient
from app.services.live_trading.contracts import OrderIntent, FillSnapshot
from app.services.live_trading.executors import MarketOrderExecutor, can_defer_entry_fill
from app.services.pending_orders.dispatch_scheduler import AccountDispatchScheduler
from app.services.pending_orders.live_order_support import LiveOrderNotifier

VENUES = ["binance", "okx", "bybit", "gate", "bitget", "htx"]


def test_ack_timing_uses_actual_intent_time_instead_of_bar_timestamp(monkeypatch):
    from app.services import pending_order_loops as loops

    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: 9.0, time=lambda: 100.0))
    log = Mock()
    monkeypatch.setattr(loops, "logger", log)
    loops.log_order_ack(
        {"id": 22, "_dispatch_started": 8.8, "created_at": datetime.fromtimestamp(99.7, timezone.utc)},
        {"signal_ts": 1, "submit_started_ms": 99600, "intent_received_ms": 99500}, 8.95,
    )
    assert log.info.call_args.args[1:] == pytest.approx((22, 100, 150, 50, 400, 500))


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("signal", ["open_long", "open_short", "add_long", "add_short"])
def test_confirmed_plain_entry_is_not_a_fill(venue, signal):
    assert can_defer_entry_fill(venue, signal, {"protection": {}})
    adapter = Mock()
    adapter.place_market_order.return_value = LiveOrderResult(venue, "123", 0, 0, {"status": "NEW"})
    result = MarketOrderExecutor(adapter, defer_fill=True).execute(
        OrderIntent("XAUT/USDT", "sell" if "short" in signal else "buy", 0.027))
    assert result.status == "submitted" and result.success and result.exchange_order_id == "123"
    assert result.filled_qty == result.avg_price == 0
    assert result.raw["fill_deferred"]
    adapter.wait_for_fill.assert_not_called()
    adapter.place_market_order.assert_called_once()


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("action,config", [
    ("close_long", {}), ("close_short", {}), ("reduce_long", {}), ("reduce_short", {}),
    ("open_long", {"protection": {"stop_loss_pct": 0.04}}),
    ("open_short", {"take_profit_price": 3500}),
    ("add_long", {"trailing_stop_pct": 0.01}),
    ("open_short", {"rebalance_group_id": 88}),
])
def test_exit_and_protected_orders_still_confirm_before_returning(venue, action, config):
    defer = can_defer_entry_fill(venue, action, config)
    assert not defer
    adapter = Mock()
    adapter.place_market_order.return_value = LiveOrderResult(venue, "123", 0, 0, {"status": "NEW"})
    adapter.wait_for_fill.return_value = FillSnapshot(0.027, 3600, "filled")
    result = MarketOrderExecutor(adapter, defer_fill=defer).execute(
        OrderIntent("XAUT/USDT", "sell", 0.027, reduce_only=action.startswith(("close", "reduce"))))
    assert result.filled_qty == 0.027 and result.avg_price == 3600
    adapter.wait_for_fill.assert_called_once()


@pytest.mark.parametrize("oid,quantity,raw,reduce", [
    ("", 0, {}, False), ("cid", 0, {}, False), ("0", 0, {}, False),
    ("123", 0.01, {"status": "PARTIALLY_FILLED"}, False),
    ("123", 0, {"executedQty": "0.027"}, False),
    ("123", 0, {"state": "canceled"}, False),
    ("123", 0, {"status": "NEW"}, True),
])
def test_non_ack_does_not_take_the_fast_path(oid, quantity, raw, reduce):
    adapter = Mock()
    adapter.place_market_order.return_value = LiveOrderResult("binance", oid, quantity, 0, raw)
    adapter.wait_for_fill.return_value = None
    result = MarketOrderExecutor(adapter, defer_fill=True).execute(
        OrderIntent("XAUT/USDT", "sell", 0.027, reduce_only=reduce, client_order_id="cid"))
    adapter.wait_for_fill.assert_called_once()
    assert not result.raw.get("fill_deferred")


def test_rejected_order_cannot_become_a_deferred_success():
    adapter = Mock()
    adapter.place_market_order.side_effect = LiveTradingError("Invalid symbol")
    result = MarketOrderExecutor(adapter, defer_fill=True).execute(OrderIntent("XAUT/USDT", "buy", 1))
    assert not result.success
    adapter.place_market_order.assert_called_once()
    adapter.wait_for_fill.assert_not_called()


def test_success_notification_cannot_hold_trade_lane():
    started, release, complete = threading.Event(), threading.Event(), threading.Event()
    def send(**kwargs):
        started.set()
        release.wait(3)
        complete.set()
        return {}
    scheduler = AccountDispatchScheduler(lambda row: None)
    try:
        notice = LiveOrderNotifier(12, 34, {}, {"symbol": "BTC/USDT", "notification_config": {"channels": ["mail"]}},
                                   SimpleNamespace(notify_signal=send), Mock(), Mock(return_value="Example"),
                                   schedule_notice=scheduler.schedule_notice)
        notice._clear_exit_failure_notices = Mock()
        notice.notify(status="sent", exchange_id="binance")
        assert started.wait(1) and not complete.is_set()
        assert scheduler.submit({"user_id": 1, "credential_id": 2})
    finally:
        release.set()
        scheduler.close()
    assert complete.wait(1)


def test_new_acks_reconcile_across_accounts_and_preserve_order_within_account():
    worker = object.__new__(worker_module.PendingOrderWorker)
    worker._init_dispatch()
    worker._dispatch_scheduler = AccountDispatchScheduler(lambda _: None, capacity=2)
    worker._fee_sync_batch_per_account = 5
    worker._stop_event = threading.Event()
    worker.lease_guard = None
    worker._should_rest_reconcile = lambda _: True
    rows = [dict(id=i, status="sent", dispatch_note="live_order_sent", credential_id=account, user_id=1)
            for i, account in [(1, 11), (2, 11), (3, 12)]]
    rows.append(dict(id=4, status="filled", fee_reconciliation_needed=True, credential_id=11, user_id=1))
    worker._fetch_live_sent_orders = lambda **kw: rows
    barrier = threading.Barrier(2)
    seen = []
    def sync(row):
        if row["id"] in (1, 3):
            barrier.wait(timeout=2)
        seen.append(row["id"])
    worker._sync_one_live_sent_order = sync
    try:
        worker._sync_live_sent_orders()
    finally:
        worker._dispatch_scheduler.close()
    assert sorted(seen) == [1, 2, 3, 4]
    assert seen.index(1) < seen.index(2)
    assert seen[-1] == 4


@pytest.mark.parametrize("venue", ["bitget", "gate"])
def test_strategy_market_buy_never_sends_base_amount_as_quote(venue):
    from app.services.live_trading.bitget_spot import BitgetSpotClient
    from app.services.live_trading.gate import GateSpotClient

    client = Mock(spec=BitgetSpotClient if venue == "bitget" else GateSpotClient)
    intent = OrderIntent("XAUT/USDT", "buy", 0.025, market_type="spot")
    adapter = adapters.LiveOrderPhaseAdapter(client=client, exchange_id=venue, payload={}, exchange_config={})
    with pytest.raises(LiveTradingError, match="sizingUnavailable"):
        adapter.place_market_order(intent)
    client.place_market_order.assert_not_called()
    adapter.ref_price = 3600
    adapter.place_market_order(intent)
    assert client.place_market_order.call_args.kwargs["size"] == 90
    adapter.place_market_order(OrderIntent("XAUT/USDT", "sell", 0.025, market_type="spot", reduce_only=True))
    assert client.place_market_order.call_args.kwargs["size"] == 0.025


@pytest.mark.parametrize("protected", [True, False])
def test_worker_durable_market_ack_and_position_reuse(monkeypatch, protected):
    client = BinanceFuturesClient(api_key="test", secret_key="test")
    client._request = Mock(side_effect=AssertionError("unexpected network request"))
    client._signed_request = Mock(return_value=[{
        "symbol": "XAUTUSDT", "positionAmt": "0", "positionSide": "BOTH",
        "leverage": "5", "marginType": "isolated",
    }])
    client.place_market_order = Mock(return_value=LiveOrderResult("binance", "777", 0, 0, {"status": "NEW"}))
    client.set_margin_type = Mock()
    client.set_leverage = Mock()
    ctx = SimpleNamespace(strategy_id=7, strategy_user_id=4, signal_type="open_long", symbol="XAUT/USDT",
                          amount=0.027, cfg={"user_id": 4}, exchange_config={"exchange_id": "binance"},
                          safe_exchange_config={}, exchange_id="binance", market_category="Crypto", market_type="swap")
    monkeypatch.setattr(worker_module, "build_live_order_context", lambda **kw: ctx)
    monkeypatch.setattr(worker_module, "append_strategy_log", Mock())
    monkeypatch.setattr(worker_module, "exchange_quantity_snapshot", lambda client, **kw: (0.027, {}))
    persist = Mock(return_value=(None, None))
    monkeypatch.setattr(worker_module, "persist_strategy_fill", persist)
    monkeypatch.setattr(worker_module, "evaluate_entry_position_guard",
                        Mock(return_value=SimpleNamespace(ownership={}, error="")))
    wait = Mock(return_value={"filled": 0.027, "avg_price": 3600, "status": "filled"})
    monkeypatch.setattr(adapters, "wait_live_order_fill", wait)
    worker = object.__new__(worker_module.PendingOrderWorker)
    worker._dispatch_scheduler = object()
    worker._sync_wake = threading.Event()
    worker._connect_live_order_client = Mock(return_value=client)
    worker._live_order_notifier = Mock()
    worker._submission_preparer = Mock(return_value=Mock())
    worker._log_live_order_sizing = Mock()
    worker._mark_sent = Mock()
    worker._mark_failed = Mock()
    worker._attach_native_protection = Mock(return_value=[])
    payload = dict(execution_algo="market", leverage=5, margin_mode="isolated", ref_price=3600,
                   protection={"stop_loss_pct": 0.05} if protected else {})
    worker._execute_live_order(order_id=15, order_row={"id": 15, "amount": 0.027}, payload=payload)
    worker._mark_failed.assert_not_called()
    worker._mark_sent.assert_called_once()
    saved = worker._mark_sent.call_args.kwargs
    assert saved["exchange_order_id"] == "777"
    client.place_market_order.assert_called_once()
    client._signed_request.assert_called_once_with("GET", "/fapi/v2/positionRisk", params={"symbol": "XAUTUSDT"})
    client.set_margin_type.assert_not_called()
    client.set_leverage.assert_not_called()
    if protected:
        wait.assert_called_once()
        persist.assert_called_once()
        assert saved["filled"] == 0.027 and saved["final_filled"]
        worker._attach_native_protection.assert_called_once()
    else:
        wait.assert_not_called()
        persist.assert_not_called()
        worker._attach_native_protection.assert_not_called()
        assert saved["filled"] == 0 and not saved["final_filled"] and saved["executed_at"] is None
        assert json.loads(saved["exchange_response_json"])["phases"]["executor"]["fill_deferred"]
        assert worker._sync_wake.is_set()
