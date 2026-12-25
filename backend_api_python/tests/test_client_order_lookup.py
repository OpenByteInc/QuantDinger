"""Read-only adapter checks using the same client IDs as order placement."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.grid.exchange_orders import (
    BinanceFuturesClient, BinanceSpotClient, BitgetMixClient, BitgetSpotClient, BybitClient,
    GateSpotClient, GateUsdtFuturesClient, HtxClient, OkxClient,
)
from app.services.live_trading.base import LiveTradingError
from app.services.pending_orders.unresolved import (
    ClientOrderMissing, lookup_exchange_id, lookup_overdue, read_broker_order,
)


@pytest.mark.parametrize("market", ["spot", "swap"])
@pytest.mark.parametrize("venue", ["binance", "bybit", "okx", "gate", "htx", "bitget"])
def test_lookup_uses_the_submitted_client_order_id(venue, market):
    spot = market == "spot"
    cls, field, expected = {
        "binance": (BinanceSpotClient if spot else BinanceFuturesClient, "client_order_id", "x-testqt12ab34"),
        "gate": (GateSpotClient if spot else GateUsdtFuturesClient, "order_id", "t-qt12ab34"),
        "htx": (HtxClient, "client_order_id", "test-qt12ab34" if spot else "1234"),
        "bitget": (BitgetSpotClient if spot else BitgetMixClient, "client_order_id", "qt12ab34"),
        "okx": (OkxClient, "cl_ord_id", "qt12ab34"),
        "bybit": (BybitClient, "client_order_id", "qt12ab34"),
    }[venue]
    client = object.__new__(cls)
    client.broker_id = "test"
    reply = {"orderId": "7788", "clientOrderId": expected}
    if venue == "bitget" and not spot:
        reply = {"filled": 0, "raw": {"data": reply}}
    client.get_order = Mock(return_value=reply)
    row = dict(client_order_id="qt12ab34", symbol="BTC/USDT", market_type=market)
    assert lookup_exchange_id(client, row, {}) == "7788"
    assert client.get_order.call_count == 1
    assert client.get_order.call_args.kwargs[field] == expected


def test_no_match_requires_a_negative_order_read():
    row = dict(client_order_id="qt1", symbol="BTC/USDT")
    client = SimpleNamespace(get_order=Mock())
    client.get_order.return_value = {"orderId": "12", "clientOrderId": "other"}
    with pytest.raises(ValueError, match="identity_mismatch"):
        lookup_exchange_id(client, row, {})
    client.get_order.return_value = {"orderId": "12", "symbol": "ETHUSDT"}
    with pytest.raises(ValueError, match="instrument_mismatch"):
        lookup_exchange_id(client, row, {})
    client.get_order.return_value = {"orderId": "12", "side": "Buy"}
    with pytest.raises(ValueError, match="side_mismatch"):
        lookup_exchange_id(client, {**row, "signal_type": "close_long"}, {})
    for error in (TimeoutError(), LiveTradingError("invalid signature"), LiveTradingError("429 rate limit")):
        client.get_order.side_effect = error
        with pytest.raises(type(error)):
            lookup_exchange_id(client, row, {})
    client.get_order.side_effect = LiveTradingError('{"code":-2013,"msg":"Order does not exist."}')
    with pytest.raises(ClientOrderMissing):
        lookup_exchange_id(client, row, {})


def test_lookup_age_uses_dispatch_not_last_poll_or_early_creation():
    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=25)
    assert not lookup_overdue({"created_at": old, "sent_at": now})
    assert lookup_overdue({"sent_at": old, "updated_at": now})
    assert lookup_overdue({"processed_at": old.replace(tzinfo=None)})
    assert not lookup_overdue({})


def test_ibkr_failed_history_read_does_not_count_as_missing():
    from app.services.ibkr_trading.client import IBKRClient
    client = object.__new__(IBKRClient)
    client._ensure_connected = lambda: None
    client._ib = SimpleNamespace(reqAllOpenOrders=lambda: [], reqCompletedOrders=Mock(side_effect=TimeoutError))
    assert read_broker_order(client, "", "qd_7").status == "Unknown"
    client._ib.reqCompletedOrders = lambda _: []
    with pytest.raises(ClientOrderMissing):
        read_broker_order(client, "", "qd_7")
