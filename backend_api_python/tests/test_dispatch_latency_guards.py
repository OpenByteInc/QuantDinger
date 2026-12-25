"""Offline checks for dispatch under contention and delayed order reads."""

from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from app.services.pending_orders.dispatch_scheduler import AccountDispatchScheduler
from app.services.pending_orders.alpaca_sync_persistence import broker_retry_note
from app.services.pending_orders.broker_fills import broker_read_reason, verify_recovered_stock_order


VENUES = ("binance", "okx", "bitget", "gate", "htx", "bybit")


@pytest.mark.parametrize("venue", VENUES)
def test_saturated_entry_cannot_delay_other_instruments_exits(venue):
    release = Event()
    started = [Event() for _ in range(3)]

    def dispatch(row):
        started[row["id"]].set()
        release.wait(5)

    scheduler = AccountDispatchScheduler(dispatch, capacity=1)
    entry = dict(id=0, user_id=1, credential_id=33, exchange_id=venue, symbol="BTC/USDT", signal_type="open_long")
    try:
        assert scheduler.submit(entry) and started[0].wait(2)
        assert not scheduler.submit(dict(entry, credential_id=34, symbol="XAU/USDT"))
        assert not scheduler.submit(dict(entry, symbol="XAU/USDT", signal_type="add_short"))
        for alias in ("BTCUSDT", "BTC_USDT", "btc/usdt:usdt", "BTC-USDT"):
            assert not scheduler.submit(dict(entry, symbol=alias, signal_type="close_long"))
        assert scheduler.submit(dict(entry, id=1, symbol="XAU/USDT", signal_type="close_short"))
        assert scheduler.submit(dict(entry, id=2, symbol="XAUT/USDT", signal_type="reduce_long"))
        assert started[1].wait(2) and started[2].wait(2) and scheduler.full
    finally:
        release.set()
        scheduler.close()


def test_spot_sales_cannot_race_for_the_same_base_asset():
    release = Event()
    scheduler = AccountDispatchScheduler(lambda _: release.wait(4))
    order = dict(exchange_id="gate", user_id=1, credential_id=2, signal_type="close_long", market_type="spot")
    try:
        assert scheduler.submit(dict(order, symbol="BTC/USDT"))
        assert not scheduler.submit(dict(order, symbol="BTC_USDC"))
        assert scheduler.submit(dict(order, symbol="ETH/USDT"))
    finally:
        release.set()
        scheduler.close()


@pytest.mark.parametrize("venue", VENUES)
def test_parallel_basket_quotes_use_independent_clients_and_preserve_context(monkeypatch, venue):
    from app.services.live_trading import factory
    from app.services.market_data_service import market_data
    from app.services.trading_executor import TradingExecutor

    group = Barrier(4)
    context = ContextVar("request_priority", default="ordinary")
    context.set("critical")
    observations = {}
    monkeypatch.setattr(factory, "create_client", lambda *a, **k: object())

    def execution_price(client, symbol, market_type, **kwargs):
        observations[symbol] = (client, context.get(), kwargs["venue"])
        group.wait(timeout=3)
        return float(symbol[0]) + 1

    monkeypatch.setattr(market_data, "execution_price", execution_price)
    rows = [dict(market="Crypto", key=str(i), symbol=f"{i}/USDT", market_type="swap") for i in range(4)]
    prices = TradingExecutor._execution_account_prices(rows, {"exchange_id": venue}, {})
    assert list(prices.items()) == [(str(i), i + 1) for i in range(4)]
    assert len({item[0] for item in observations.values()}) == 4
    assert {item[1:] for item in observations.values()} == {("critical", venue)}


def test_cached_rules_are_scoped_and_never_used_for_exits(monkeypatch):
    from app.services.live_trading import public_specs as specs

    clock = [10]
    monkeypatch.setattr(specs, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    lookup = Mock(return_value={"symbol": "BTCUSDT", "lotSizeFilter": {"qtyStep": "0.1"}})

    class Client:
        base_url = "test"
        simulated_trading = False

        @specs.public_spec("symbol")
        def read(self, *, symbol):
            return lookup()

        @specs.entry_specs
        def submit(self, *, order_row, payload):
            return self.read(symbol=order_row["symbol"])

    def submit(client, signal="open_long", symbol="BTC/USDT"):
        return client.submit(order_row=dict(signal_type=signal, symbol=symbol), payload={})

    submit(Client())["lotSizeFilter"]["qtyStep"] = "1"
    assert submit(Client())["lotSizeFilter"]["qtyStep"] == "0.1"
    assert lookup.call_count == 1
    demo = Client()
    demo.simulated_trading = True
    submit(demo)
    demo.base_url = "other"
    submit(demo)
    clock[0] += 46
    submit(Client())
    Client().read(symbol="BTCUSDT")
    for signal in ("close_long", "close_short", "reduce_long", "reduce_short"):
        submit(Client(), signal)
    assert lookup.call_count == 9
    for invalid in ({}, {"symbol": "BTCUSDT", "quantityPrecision": 4}, {"symbol": "XAUTUSDT"}):
        lookup.return_value = invalid
        for _ in range(2):
            assert submit(Client(), symbol="XAUT/USDT") == invalid
    assert lookup.call_count == 15


def test_notification_waits_for_virtual_commit_but_does_not_delay_next_order(monkeypatch):
    from app.services import virtual_trading
    from app.services.pending_orders import signal_execution

    monkeypatch.setattr(virtual_trading, "execute_virtual_signal_order", Mock(return_value={
        "virtual_order_id": 5, "fill_price": 10, "fill_quantity": 1, "status": "filled",
    }))
    record = Mock()
    monkeypatch.setattr(signal_execution, "_record_delivery", record)
    scheduled = []
    worker = Mock()
    worker._dispatch_scheduler.schedule_notice.side_effect = lambda _, send: scheduled.append(send) or True
    worker._notifier.notify_signal.return_value = {"email": {"ok": True}}
    signal_execution.dispatch_virtual_signal_order(
        worker=worker, order_row={}, payload={}, order_id=3, strategy_id=4, strategy_name="demo",
        signal_type="open_long", symbol="BTC/USDT", price=10, amount=1, direction="long",
        notification_config={"channels": ["email"]}, append_log=Mock(), logger=Mock(),
    )
    assert worker._mark_sent.call_args.kwargs["final_filled"]
    worker._notifier.notify_signal.assert_not_called()
    scheduled.pop()()
    worker._notifier.notify_signal.assert_called_once()
    record.assert_called_once()
    assert record.call_args.args[1] == worker._mark_sent.call_args.kwargs["note"]
    assert "notified_ok=email" in record.call_args.args[2]


@pytest.mark.parametrize("minutes,delay", [(1, ""), (16, "_30"), (90, "_120"), (13 * 1440, "_900")])
def test_only_old_unidentified_sent_orders_slow_down(minutes, delay):
    row = dict(exchange_id="forthright", client_order_id="qd1", dispatch_note="broker_fill_sync:sent",
               sent_at=datetime.now(timezone.utc) - timedelta(minutes=minutes))
    assert broker_retry_note(row) == "broker_fill_sync:retry" + delay
    for change in (dict(exchange_id="tiger"), dict(exchange_order_id="987"),
                   dict(payload_json={"strategy_cancel_requested": True}), dict(dispatch_note="broker_fill_sync:filled")):
        assert broker_retry_note({**row, **change}) == "broker_fill_sync:retry"


@pytest.mark.parametrize("market,symbol,product", [("US", "CPRT", "CPRT"), ("HK", "00700.HK", "700")])
def test_forthright_recovered_order_requires_matching_identity(market, symbol, product):
    row = dict(symbol=symbol, signal_type="close_long", amount=50, client_order_id="qd12")
    raw = dict(exchange_code=market, product_code=product, side="S", order_qty="50", external_serial_no="qd12")
    verify_recovered_stock_order(row, SimpleNamespace(order_id="42", raw=raw))
    for change in (dict(product_code="AAPL"), dict(side="B"), dict(order_qty="51"), dict(external_serial_no="x")):
        with pytest.raises(ValueError, match="orderIdentityMismatch"):
            verify_recovered_stock_order(row, SimpleNamespace(order_id="42", raw={**raw, **change}))
    assert broker_read_reason(ValueError("Forthright API error 123")) == "Forthright API error 123"
    assert broker_read_reason(ValueError("private account details")) == "ValueError"
