"""Offline checks for venue snapshots and prices used in execution."""

import importlib
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.live_trading.binance import BinanceFuturesClient
from app.services.market_data_service import market_data
from app.services.quick_trade import entry_quotes


@pytest.mark.parametrize("venue", ["binance", "bybit", "gate"])
@pytest.mark.parametrize("fresh", [True, False])
def test_depth_uses_snapshot_generation_not_last_change(venue, fresh):
    now = int(time.time() * 1000)
    snapshot, change = (now, now - 60000) if fresh else (now - 60000, now)
    bids, asks = [["3599", "1"]], [["3600", "2"]]
    book = {
        "binance": dict(bids=bids, asks=asks, E=snapshot, T=change),
        "bybit": {"result": dict(b=bids, a=asks, ts=snapshot, cts=change, s="XAUTUSDT")},
        "gate": dict(bids=[dict(p=3599, s=1)], asks=[dict(p=3600, s=2)],
                     current=snapshot / 1000, update=change / 1000),
    }[venue]
    client = SimpleNamespace(_public_request=Mock(side_effect=[book, {}, {}]))
    price = entry_quotes.entry_price(client, "XAUT/USDT", "swap", venue, "buy")
    assert price == (3600 if fresh else 0)
    if fresh:
        client._public_request.assert_called_once()


def test_slow_unavailable_book_cannot_expire_a_new_ticker(monkeypatch):
    clock = [0.0]

    def request(method, path, params):
        if path.endswith("/depth"):
            clock[0] += 5.1
            raise TimeoutError()
        assert path == "/fapi/v2/ticker/price"
        return dict(symbol="XAUTUSDT", price="3600", time=int(time.time() * 1000))

    monkeypatch.setattr(entry_quotes, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    client = SimpleNamespace(_public_request=request)
    assert entry_quotes.entry_price(client, "XAUT/USDT", "swap", "binance", "buy") == 3600


def test_newly_generated_book_after_slow_request_is_still_current(monkeypatch):
    clock = [0.0]

    def request(method, path, params):
        assert path.endswith("/depth")
        clock[0] += 5.1
        return dict(E=int(time.time() * 1000), bids=[[3599, 1]], asks=[[3600, 1]])

    monkeypatch.setattr(entry_quotes, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    assert entry_quotes.entry_price(SimpleNamespace(_public_request=request),
                                    "XAUT/USDT", "swap", "binance", "buy") == 3600


def test_slow_unstamped_spot_depth_is_not_fresh(monkeypatch):
    clock = [0.0]

    def request(method, path, params):
        if path.endswith("/depth"):
            clock[0] += 5.1
            return dict(lastUpdateId=1, bids=[[3599, 1]], asks=[[3600, 1]])
        return {}

    monkeypatch.setattr(entry_quotes, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))
    assert entry_quotes.entry_price(SimpleNamespace(_public_request=request),
                                    "XAUT/USDT", "spot", "binance", "buy") == 0


@pytest.mark.parametrize("stamp,expected", [(0, 3600), (-60, 0), (None, 0)])
def test_strategy_prices_use_venue_time_when_available(monkeypatch, stamp, expected):
    from app.services import market_data_service

    clock = iter([1, 7])
    monkeypatch.setattr(market_data_service, "time",
                        SimpleNamespace(time=time.time, monotonic=lambda: next(clock)))
    row = {"last": 3600}
    if stamp is not None:
        row["ts"] = int((time.time() + stamp) * 1000)
    client = SimpleNamespace(get_ticker=Mock(return_value=row))
    assert market_data.execution_price(client, "XAUT/USDT", "swap") == expected


def test_binance_execution_uses_current_futures_ticker():
    client = object.__new__(BinanceFuturesClient)
    client.base_url = "https://example.invalid"
    client._request = Mock(return_value=(200, dict(symbol="XAUTUSDT", price="3600", time=time.time()), ""))
    assert market_data.execution_price(client, "XAUT/USDT", "swap") == 3600
    client._request.assert_called_once_with("GET", "/fapi/v2/ticker/price", params={"symbol": "XAUTUSDT"})


@pytest.mark.parametrize("module,cls_name", [
    ("bitget", "BitgetMixClient"), ("bitget_classic", "BitgetClassicMixClient"),
    ("bitget_spot", "BitgetSpotClient"), ("bitget_spot_classic", "BitgetClassicSpotClient"),
    ("bitget_reality", "BitgetRealityClient"), ("bybit", "BybitClient"),
    ("gate", "GateSpotClient"), ("gate", "GateUsdtFuturesClient"),
    ("binance_spot", "BinanceSpotClient"), ("okx", "OkxClient"),
])
@pytest.mark.parametrize("present", [True, False])
def test_filtered_ticker_never_uses_another_instrument(module, cls_name, present):
    cls = getattr(importlib.import_module(f"app.services.live_trading.{module}"), cls_name)
    client = object.__new__(cls)
    client.instrument_id = ""
    client.category = "linear"
    field = "symbol"
    if module == "gate":
        field = "currency_pair" if cls_name == "GateSpotClient" else "contract"
    if module == "okx":
        field = "instId"
    symbols = ["XAU", "XAUT"] if present else ["XAU"]
    suffix = {"gate": "_USDT", "okx": "-USDT"}.get(module, "USDT")
    rows = [{field: base + suffix,
             "last": 3000 + i, "lastPrice": 3000 + i} for i, base in enumerate(symbols)]
    payload = {"gate": rows, "binance_spot": rows, "bybit": {"result": {"list": rows}}}.get(module, {"data": rows})
    client._public_request = Mock(return_value=payload)
    result = client.get_ticker(symbol="XAUT/USDT")
    assert (result.get("last") if present else result) == (3001 if present else {})


def test_binance_mark_cannot_use_a_different_contract():
    from app.services.live_trading.binance import BinanceFuturesClient

    client = object.__new__(BinanceFuturesClient)
    client._public_request = Mock(return_value={"symbol": "XAUUSDT", "markPrice": "3600"})
    assert client.get_mark_price(symbol="XAUT/USDT") == 0


@pytest.mark.parametrize("product", ["spot", "swap"])
def test_htx_ticker_checks_channel(product):
    from app.services.live_trading.htx import HtxClient

    client = object.__new__(HtxClient)
    client.market_type = product
    raw = {"ch": "market.btcusdt.detail.merged", "tick": {"close": 92000}}
    client._spot_public_request = client._swap_public_request = Mock(return_value=raw)
    assert client.get_ticker(symbol="XAUT/USDT") == {}
