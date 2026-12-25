"""Exercise order routing up to the signed request boundary, without a trading account."""

from decimal import Decimal
from time import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.live_trading import factory
from app.services.live_trading.execution import place_order_from_signal
from app.services.market_data_service import market_data
from app.services.quick_trade.entry_quotes import entry_price
from app.services.quick_trade.orderbook import _request_spec, fetch_order_book, normalize_symbol


@pytest.mark.parametrize("count,depth", [(5, 5), (8, 10), (12, 20), (20, 20), (25, 50), (50, 50)])
def test_binance_perpetual_book_depth(count, depth):
    parts = normalize_symbol("XAUT/USDT:USDT")
    _, params = _request_spec("binance", parts, "swap", count)
    assert params == {"symbol": "XAUTUSDT", "limit": depth}
    assert _request_spec("binance", parts, "spot", count)[1]["limit"] == count


@pytest.mark.parametrize("venue,field,response", [
    ("binance", "quoteOrderQty", {"orderId": "123"}),
    ("okx", "sz", {"code": "0", "data": [{"sCode": "0", "ordId": "123"}]}),
    ("bybit", "qty", {"retCode": 0, "result": {"orderId": "123"}}),
    ("bitget", "qty", {"code": "00000", "data": {"orderId": "123"}}),
    ("bitget", "size", {"code": "00000", "data": {"orderId": "123"}}),
    ("gate", "amount", {"id": "123"}),
    ("htx", "amount", {"status": "ok", "data": "123"}),
])
def test_spot_market_buy_wire_format(monkeypatch, venue, field, response):
    monkeypatch.setattr(factory, "is_trading_venue_enabled", lambda _: True)
    client = factory.create_client({"exchange_id": venue, "api_key": "test", "secret_key": "test",
                                    "passphrase": "test", "bitget_account_mode": "classic" if field == "size" else "uta"},
                                   market_type="spot")
    client._request = Mock(side_effect=AssertionError("unexpected network request"))
    client.get_ticker = Mock(side_effect=AssertionError("unexpected ticker"))
    client._get_spot_account_id = Mock(return_value="101")
    client._normalize_quote_order_qty = lambda **kw: (Decimal(str(kw["quote_amount"])), 2)
    client._normalize_quote_size = lambda **kw: (Decimal(str(kw["quote_size"])), 2)
    wire = Mock(return_value=response)
    client._signed_request = client._spot_private_request = client._post_place_order = wire
    if venue == "bitget":
        routed = client._resolve_bitget_client()
        routed._request = client._request
        routed._signed_request = wire
        routed._normalize_quote_size = lambda **kw: (Decimal(str(kw["quote_size"])), 2)
    result = place_order_from_signal(client, symbol="XAUT/USDT", signal_type="open_long",
                                     amount=0, quote_amount=20.25, market_type="spot")
    assert result.exchange_order_id == "123"
    assert result.filled == 0
    wire.assert_called_once()
    client.get_ticker.assert_not_called()
    body = wire.call_args.kwargs.get("params") or wire.call_args.kwargs.get("json_body") or wire.call_args.args[0]
    assert Decimal(body[field]) == Decimal("20.25")
    assert "quantity" not in body
    if venue == "bybit":
        assert body["marketUnit"] == "quoteCoin"
    if venue == "okx":
        assert body["tgtCcy"] == "quote_ccy"
    if venue == "htx":
        assert body["type"] == "buy-market"


def test_public_depth_reused_only_for_matching_live_book(monkeypatch):
    now = int(time() * 1000)
    raw = {"E": now, "symbol": "XAUTUSDT", "bids": [["3600", "1"]], "asks": [["3601", "1"]]}
    response = Mock()
    response.json.return_value = raw
    monkeypatch.setattr("app.services.quick_trade.orderbook.guarded_binance_request", lambda *a, **kw: response)
    monkeypatch.setattr(market_data, "execution_stream_price", lambda *a: 0)
    store = {}
    cache = SimpleNamespace(set_newer_tick=lambda k, value, ttl: store.update({k: value}))
    monkeypatch.setattr("app.utils.cache.CacheManager", lambda: cache)
    monkeypatch.setattr(market_data, "read_quote", store.get)
    fetch_order_book(Mock(), exchange_id="binance", market_type="swap", symbol="XAUT/USDT")
    client = SimpleNamespace(base_url="https://fapi.binance.com", _public_request=Mock(return_value={}))
    assert entry_price(client, "XAUT/USDT", "swap", "binance", "buy") == 3601
    assert entry_price(client, "XAUT/USDT", "swap", "binance", "sell") == 3600
    client._public_request.assert_not_called()
    assert not entry_price(client, "XAU/USDT", "swap", "binance", "buy")
    client.enable_demo_trading = True
    assert not entry_price(client, "XAUT/USDT", "swap", "binance", "buy")
    client.enable_demo_trading = False
    next(iter(store.values()))["event_at_ms"] -= 2000
    assert not entry_price(client, "XAUT/USDT", "swap", "binance", "buy")


def test_timeout_on_depth_still_uses_fresh_last_without_changing_order_timeout(monkeypatch):
    monkeypatch.setattr(market_data, "execution_stream_price", lambda *a: 0)
    request = Mock(side_effect=[TimeoutError(), {"symbol": "XAUTUSDT", "price": "3600", "time": int(time() * 1000)}])
    client = SimpleNamespace(base_url="https://demo-fapi.binance.com", timeout_sec=15, _public_request=request)
    assert entry_price(client, "XAUT/USDT", "swap", "binance", "buy") == 3600
    assert request.call_count == 2
    assert client.timeout_sec == 15
