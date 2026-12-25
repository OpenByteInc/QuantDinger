import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.alpaca_trading.client import AlpacaClient, AlpacaConfig
from app.services.alpaca_trading import prepared
from app.services.ibkr_trading.client import IBKRClient


@pytest.mark.parametrize("kind", ["market", "limit"])
def test_alpaca_returns_ack_without_sleep_or_fill_read(monkeypatch, kind):
    from app.services.alpaca_trading import client as module
    sdk = dict(OrderSide=SimpleNamespace(BUY="buy", SELL="sell"),
               TimeInForce=SimpleNamespace(DAY="day", GTC="gtc"),
               MarketOrderRequest=SimpleNamespace, LimitOrderRequest=SimpleNamespace)
    monkeypatch.setattr(module, "_ensure_alpaca", lambda: sdk)
    monkeypatch.setattr(module.time, "sleep", Mock(side_effect=AssertionError("fixed sleep")))
    client = AlpacaClient()
    client._ensure_connected = lambda: None
    client._trading_client = Mock()
    client._trading_client.get_asset.return_value = SimpleNamespace(tradable=True, fractionable=True)
    client._trading_client.submit_order.return_value = SimpleNamespace(
        id="accepted-id", status="accepted", filled_qty=0, filled_avg_price=None, submitted_at="now")
    method = client.place_market_order if kind == "market" else client.place_limit_order
    result = method("AAPL", "buy", 1, **({"price": 50} if kind == "limit" else {}))
    assert result.success and result.status == "accepted" and result.filled == 0
    client._trading_client.get_order_by_id.assert_not_called()
    client._trading_client.submit_order.assert_called_once()


def test_alpaca_preparation_scopes_credentials_and_reuses_metadata():
    config = AlpacaConfig(api_key="PK_test", secret_key="one", paper=True)
    first = prepared.prepared_client(config, scope=1, client_class=AlpacaClient)
    assert prepared.prepared_client(config, scope=1, client_class=AlpacaClient) is first
    explicit = AlpacaConfig(api_key="PK_test", secret_key="one", paper=True, base_url="https://paper-api.alpaca.markets/v2")
    assert prepared.prepared_client(explicit, scope=1, client_class=AlpacaClient) is first
    assert prepared.prepared_client(config, scope=2, client_class=AlpacaClient) is not first
    assert prepared.prepared_client(AlpacaConfig(api_key="PK_test", secret_key="two", paper=True), scope=1, client_class=AlpacaClient) is not first
    first._ensure_connected = lambda: None
    first._trading_client = Mock()
    first.prepare_order("AAPL")
    first._asset("AAPL")
    first._trading_client.get_asset.assert_called_once_with("AAPL")
    first._trading_client.get_all_positions.assert_not_called()


@pytest.mark.parametrize("status", ["Submitted", "PreSubmitted", "Filled", "Inactive", "Cancelled"])
def test_ibkr_wait_finishes_on_first_order_event(status):
    client = IBKRClient()
    trade = SimpleNamespace(orderStatus=SimpleNamespace(status="PendingSubmit"))
    client._ib = Mock(waitOnUpdate=lambda timeout: setattr(trade.orderStatus, "status", status))
    started = time.monotonic()
    client._wait_for_order_update([trade])
    assert time.monotonic() - started < 0.2
    assert trade.orderStatus.status == status


def test_ibkr_timeout_preserves_pending_and_does_not_resubmit(monkeypatch):
    from app.services.ibkr_trading import client as module
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    client = IBKRClient()
    trade = SimpleNamespace(orderStatus=SimpleNamespace(status="PendingSubmit"))
    client._ib = Mock(waitOnUpdate=lambda timeout: clock.__setitem__(0, clock[0] + timeout))
    client._wait_for_order_update([trade])
    assert clock[0] == 2 and trade.orderStatus.status == "PendingSubmit"
    client._ib.placeOrder.assert_not_called()


def test_ibkr_submit_snapshot_does_not_wait_for_commissions():
    client = IBKRClient()
    client._ib = Mock()
    trade = SimpleNamespace(order=SimpleNamespace(orderId=12), fills=[],
        orderStatus=SimpleNamespace(status="Filled", filled=1, remaining=0, avgFillPrice=123))
    result = client._trade_result(trade, include_execution_fees=False)
    assert result.filled == 1 and result.avg_price == 123
    client._ib.reqExecutions.assert_not_called()


def test_ibkr_session_keeps_all_socket_calls_on_one_owner(monkeypatch):
    from app.services.ibkr_trading import session
    from app.services.ibkr_trading.client import IBKRConfig
    monkeypatch.setattr(session, "require_local_desktop_brokers_allowed", lambda uid: uid)
    owner_threads = []

    class Client:
        def __init__(self, config):
            self.connected = False
            self._ib = SimpleNamespace(sleep=lambda _: None)
        def connect(self):
            owner_threads.append(threading.get_ident())
            self.connected = True
            return True
        def prepare_order(self, symbol):
            owner_threads.append(threading.get_ident())
            return symbol
        def disconnect(self):
            self.connected = False

    config = IBKRConfig(owner_user_id=51)
    owned = session.prepared_session(config, Client)
    try:
        assert owned.connect()
        assert session.prepared_session(config, Client) is owned
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert list(pool.map(owned.prepare_order, ["AAPL"] * 8)) == ["AAPL"] * 8
        assert len(set(owner_threads)) == 1
        assert owner_threads[0] != threading.get_ident()
        with pytest.raises(ConnectionError, match="another account"):
            session.prepared_session(IBKRConfig(owner_user_id=52), Client)
    finally:
        session.close_sessions()
        owned._thread.join(timeout=2)
        assert not owned._thread.is_alive()


def test_ibkr_event_loop_failure_closes_owner_before_any_call(monkeypatch):
    from app.services.ibkr_trading import session
    from app.services.ibkr_trading.client import IBKRConfig

    def fail_loop():
        raise OSError("event loop unavailable")

    monkeypatch.setattr(session.asyncio, "new_event_loop", fail_loop)
    monkeypatch.setattr(session, "require_local_desktop_brokers_allowed", lambda uid: uid)
    owner = session.OwnedSession(IBKRConfig(owner_user_id=53), lambda _: pytest.fail("unexpected connection"))
    owner._thread.join(timeout=2)
    assert owner._closed and not owner._thread.is_alive()
    with pytest.raises(ConnectionError):
        owner._call("connect")


def test_ibkr_initialization_failure_rejects_queued_calls(monkeypatch):
    from app.services.ibkr_trading import session
    from app.services.ibkr_trading.client import IBKRConfig
    monkeypatch.setattr(session, "require_local_desktop_brokers_allowed", lambda uid: uid)
    ready = threading.Event()
    release = threading.Event()

    class BrokenClient:
        def __init__(self, config):
            ready.set()
            release.wait(2)
            raise RuntimeError("initialization failed")
        def connect(self):
            raise AssertionError("must not submit")

    owned = session.OwnedSession(IBKRConfig(owner_user_id=53), BrokenClient)
    assert ready.wait(2)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(owned.connect)
        release.set()
        with pytest.raises(ConnectionError):
            pending.result(timeout=3)
    owned._thread.join(timeout=2)
    assert not owned._thread.is_alive()
