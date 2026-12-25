"""Offline account, quote and order-entry regression tests."""

import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.live_trading.base import LiveTradingError
from app.services.live_trading.binance import BinanceFuturesClient
from app.services.live_trading.binance_spot import BinanceSpotClient
from app.services.live_trading import factory
from app.services.market_data_service import market_data
from app.services.quick_trade.entry_quotes import QuoteRejected, entry_price
from app.services.quick_trade.entry_support import DEMO_UNAVAILABLE, UNAVAILABLE, _listed, entry_hint
from app.services.quick_trade.sizing import QuickTradeSizingError, convert_usdt_to_base_qty

SYMBOL = "XAU/USDT"
VENUES = ["binance", "okx", "bybit", "bitget", "gate", "htx"]


def book(venue, timestamp, bid=3614.33, ask=3614.34):
    rows = {"bids": [[bid, 2]], "asks": [[ask, 1]]}
    short = {"b": rows["bids"], "a": rows["asks"], "ts": timestamp}
    return {
        "binance": dict(rows, E=timestamp),
        "okx": {"data": [dict(rows, ts=str(timestamp))]},
        "bybit": {"result": dict(short, s="XAUUSDT")},
        "bitget": {"data": short},
        "gate": {"bids": [{"p": bid, "s": 2}], "asks": [{"p": ask, "s": 1}], "current": timestamp / 1000},
        "htx": {"tick": rows, "ts": timestamp},
    }[venue]


@pytest.mark.parametrize("venue,environment", [(v, "live") for v in VENUES] + [
    ("binance", "demo"), ("bitget", "demo"), ("okx", "demo"), ("gate", "testnet"), ("bybit", "demo"),
])
@pytest.mark.parametrize("product", ["spot", "swap"])
def test_client_factory_routes_to_selected_environment(monkeypatch, venue, environment, product):
    monkeypatch.setattr(factory, "is_trading_venue_enabled", lambda _: True)
    monkeypatch.setattr(market_data, "stream_price", Mock(return_value=None))
    config = {"exchange_id": venue, "environment": environment,
              "api_key": "test", "secret_key": "test", "passphrase": "test"}
    client = factory.create_client(config, market_type=product)
    calls = []

    def fetch(method, path, **kwargs):
        calls.append((method, client.base_url, path, kwargs.get("headers") or {}))
        raw = book(venue, int(time.time() * 1000))
        if venue == "bitget":
            raw["code"] = "00000"
        return 200, raw, ""

    monkeypatch.setattr(client, "_request", fetch)
    assert entry_price(client, "XAU/USDT:USDT", product, venue, "buy") == 3614.34
    assert len(calls) == 1
    method, host, path, headers = calls[0]
    assert method == "GET"
    assert any(token in path for token in ("depth", "orderbook", "order_book", "books"))
    if venue in {"okx", "bitget"}:
        flag = "PAPTRADING" if venue == "bitget" else "x-simulated-trading"
        assert headers.get(flag) == ("1" if environment == "demo" else None)
    elif venue == "htx":
        assert host == ("https://api.htx.com" if product == "spot" else "https://api.hbdm.com")
    else:
        assert ("demo" in host or "testnet" in host) == (environment != "live")
    if environment != "live":
        market_data.stream_price.assert_not_called()


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("product", ["spot", "swap"])
@pytest.mark.parametrize("side,price", [("buy", 3614.34), ("sell", 3614.33)])
def test_entry_sizes_from_correct_venue_book(venue, product, side, price):
    reader = Mock(return_value=book(venue, int(time.time() * 1000)))
    client = SimpleNamespace(_public_request=reader, _spot_public_request=reader, _swap_public_request=reader)
    qty = convert_usdt_to_base_qty(client, SYMBOL, 100, product, venue=venue, side=side)
    assert qty == pytest.approx(100 / price)
    reader.assert_called_once()
    assert reader.call_args.args[0] == "GET"
    assert reader.call_args.args[1].startswith("/")
    assert "xau" in str(reader.call_args.kwargs["params"]).lower()


@pytest.mark.parametrize("venue", VENUES)
@pytest.mark.parametrize("bad", ["crossed", "wide", "wrong", "nonfinite"])
def test_invalid_book_must_not_be_overridden_by_a_ticker(venue, bad):
    payload = book(venue, int(time.time() * 1000), ask={"wide": 3900, "crossed": 3500, "nonfinite": "NaN"}.get(bad, 3614.34))
    if bad == "wrong":
        payload["symbol"] = "XAUTUSDT"
    request = Mock(return_value=payload)
    client = SimpleNamespace(_public_request=request, _swap_public_request=request)
    with pytest.raises(QuoteRejected):
        entry_price(client, SYMBOL, "swap", venue, "buy")
    request.assert_called_once()


def test_binance_fresh_trade_then_index_checked_mark():
    now = int(time.time() * 1000)
    trade = dict(symbol="XAUUSDT", price="3614.34", time=now)
    mark = dict(symbol="XAUUSDT", markPrice="3610", indexPrice=3611, time=now)
    stale = book("binance", now - 6000)
    request = Mock(side_effect=[stale, trade, stale, dict(trade, time=now - 6000), mark])
    client = SimpleNamespace(_public_request=request)
    assert entry_price(client, SYMBOL, "swap", "binance", "buy") == 3614.34
    assert entry_price(client, SYMBOL, "swap", "binance", "buy") == 3610
    assert [call.args[1] for call in request.call_args_list][-3:] == [
        "/fapi/v1/depth", "/fapi/v2/ticker/price", "/fapi/v1/premiumIndex"
    ]


@pytest.mark.parametrize("change", [{"time": 1}, {"indexPrice": 1}, {"symbol": "BTCUSDT"}, {"markPrice": "inf"}])
def test_no_unsafe_mark_fallback(change):
    mark = {"symbol": "XAUUSDT", "markPrice": 3610, "indexPrice": 3611, "time": int(time.time() * 1000)}
    client = SimpleNamespace(_public_request=Mock(side_effect=[{}, {}, {**mark, **change}]))
    with pytest.raises(QuickTradeSizingError):
        convert_usdt_to_base_qty(client, SYMBOL, 100, "swap", venue="binance", side="buy")


@pytest.mark.parametrize("client_type", [BinanceFuturesClient, BinanceSpotClient])
def test_different_binance_instrument_cannot_lend_filters(client_type):
    client = client_type(api_key="test", secret_key="test", enable_demo_trading=True)
    client._public_request = Mock(return_value={"symbols": [
        {"symbol": "BTCUSDT", "status": "TRADING", "filters": [{"filterType": "LOT_SIZE", "stepSize": "1"}]},
    ]})
    assert client.get_symbol_filters(symbol="XAUT/USDT") == {"_meta": {"listed": False}}
    assert "LOT_SIZE" in client.get_symbol_filters(symbol="BTC/USDT")


def test_live_and_demo_do_not_share_cache_or_price(monkeypatch):
    cache = {}
    storage = SimpleNamespace(get=cache.get, set=lambda key, value, ttl: cache.update({key: value}))
    monkeypatch.setattr("app.services.quick_trade.entry_support.CacheManager", lambda: storage)
    config = {"exchange_id": "binance"}
    live, demo = [BinanceFuturesClient(api_key="test", secret_key="test", enable_demo_trading=v) for v in (False, True)]
    live.get_symbol_filters = Mock(return_value={"_meta": {"symbol": "XAUUSDT", "status": "TRADING"}})
    demo.get_symbol_filters = Mock(return_value={"_meta": {"listed": False}})
    assert entry_hint(live, config, SYMBOL, "swap") == ""
    assert entry_hint(demo, dict(config, enable_demo_trading=True), SYMBOL, "swap") == DEMO_UNAVAILABLE
    assert entry_hint(live, config, SYMBOL, "swap") == ""
    live.get_symbol_filters.assert_called_once()
    monkeypatch.setattr(market_data, "stream_price", Mock(return_value={"price": 1}))
    assert entry_price(live, SYMBOL, "swap", "binance", "buy") == 1
    demo._public_request = Mock(return_value=book("binance", int(time.time() * 1000)))
    assert entry_price(demo, SYMBOL, "swap", "binance", "buy") == 3614.34


@pytest.mark.parametrize("venue,method,response", [
    ("binance", "get_symbol_filters", {"_meta": {"symbol": "XAUUSDT", "status": "BREAK"}}),
    ("okx", "get_instrument", {"instId": "XAU-USDT-SWAP", "state": "suspend"}),
    ("bitget", "_public_request", {"data": [{"symbol": "XAUUSDT", "symbolStatus": "offLine"}]}),
    ("bybit", "get_instrument_info", {"symbol": "XAUUSDT", "status": "Settled"}),
    ("gate", "get_contract", {"name": "XAU_USDT", "in_delisting": True}),
    ("htx", "get_contract_info", {"contract_code": "XAU-USDT", "contract_status": 2}),
])
def test_product_support_is_positive_evidence_only(venue, method, response):
    client = SimpleNamespace(**{method: Mock(return_value=response)})
    assert _listed(client, venue, SYMBOL, "swap") is False
    getattr(client, method).return_value = {}
    assert _listed(client, venue, SYMBOL, "swap") is None


def test_invalid_symbol_does_not_retry_book_or_guess_product():
    request = Mock(side_effect=LiveTradingError('Binance HTTP 400: {"code":-1121,"msg":"Invalid symbol."}'))
    client = SimpleNamespace(_public_request=request)
    with pytest.raises(QuoteRejected, match=UNAVAILABLE):
        entry_price(client, "XAUT/USDT", "swap", "binance", "buy")
    request.assert_called_once()
    assert request.call_args.kwargs["params"]["symbol"] == "XAUTUSDT"


@pytest.mark.parametrize("product", ["spot", "swap"])
def test_bitget_demo_requests_stay_in_demo(product):
    timestamp = int(time.time() * 1000)
    meta = {"code": "00000", "data": [{"symbol": "XAUUSDT", "status": "online"}]}
    depth = dict(book("bitget", timestamp), code="00000")
    request = Mock(side_effect=[(200, meta, ""), (200, depth, "")])
    client = SimpleNamespace(simulated_trading=True, _request=request)
    assert _listed(client, "bitget", SYMBOL, product) is True
    assert entry_price(client, SYMBOL, product, "bitget", "sell") == 3614.33
    for call in request.call_args_list:
        assert call.kwargs["headers"] == {"PAPTRADING": "1"}
        assert call.kwargs["params"]["category"] == ("SPOT" if product == "spot" else "USDT-FUTURES")


@pytest.mark.parametrize("row", [
    {"contract": "XAUT_USDT", "last": "3614"},
    {"contract": "XAU_USDT", "mark_price": "3614", "index_price": "3613"},
    {"contract": "XAU_USDT", "last": "3614", "time": 1},
])
def test_gate_never_substitutes_another_contract_or_unverified_mark(row):
    client = SimpleNamespace(_public_request=Mock(side_effect=[{}, [row]]))
    assert entry_price(client, SYMBOL, "swap", "gate", "buy") == 0


@pytest.mark.parametrize("venue,error", [
    ("binance", "Invalid symbol."),
    ("okx", "Instrument ID does not exist."),
    ("bitget", "Symbol not exist"),
    ("bybit", "Symbol Is Invalid"),
    ("gate", "CONTRACT_NOT_FOUND"),
    ("htx", "invalid contract code"),
])
def test_rejected_product_is_not_treated_as_a_missing_price(venue, error):
    reader = Mock(side_effect=LiveTradingError(error))
    client = SimpleNamespace(_public_request=reader, _swap_public_request=reader)
    with pytest.raises(QuoteRejected, match=UNAVAILABLE):
        entry_price(client, SYMBOL, "swap", venue, "buy")
    reader.assert_called_once()


def test_timed_out_stream_can_fall_back_to_bound_book(monkeypatch):
    monkeypatch.setattr(market_data, "execution_stream_price", Mock(side_effect=TimeoutError()))
    reader = Mock(return_value=book("binance", int(time.time() * 1000)))
    client = SimpleNamespace(_public_request=reader)
    assert entry_price(client, SYMBOL, "swap", "binance", "buy") == 3614.34
    reader.assert_called_once()


def test_mismatched_ticker_never_falls_through_to_mark():
    ticker = {"symbol": "XAUTUSDT", "price": 3614, "time": int(time.time() * 1000)}
    reader = Mock(side_effect=[{}, ticker])
    with pytest.raises(QuoteRejected):
        entry_price(SimpleNamespace(_public_request=reader), SYMBOL, "swap", "binance", "buy")
    assert reader.call_count == 2


@pytest.mark.parametrize("venue", VENUES)
def test_live_strategy_uses_its_own_account_prices_without_quick_trade_checks(monkeypatch, venue):
    from app.services.trading_executor import TradingExecutor

    def unexpected(*args, **kwargs):
        pytest.fail("strategy consulted Quick Trade entry checks")

    monkeypatch.setattr("app.services.quick_trade.entry_support.entry_hint", unexpected)
    monkeypatch.setattr("app.services.quick_trade.sizing.entry_price", unexpected)
    monkeypatch.setattr(market_data, "execution_stream_price", unexpected)
    client = SimpleNamespace(get_ticker=Mock(return_value={"last": "3614.34"}))
    if venue == "binance":
        client.get_mark_price = Mock(return_value=3614.35)
    monkeypatch.setattr(factory, "create_client", lambda *a, **kw: client)
    member = {"key": SYMBOL, "symbol": SYMBOL, "market": "Crypto", "market_type": "swap"}
    prices = TradingExecutor._execution_account_prices([member], {"exchange_id": venue}, {})
    assert prices == {SYMBOL: 3614.35 if venue == "binance" else 3614.34}
    if venue == "binance":
        client.get_mark_price.assert_called_once_with(symbol=SYMBOL)
        client.get_ticker.assert_not_called()
    else:
        client.get_ticker.assert_called_once()
