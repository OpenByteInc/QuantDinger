"""Manual commands reach the venue without releasing background REST budgets."""

import inspect
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask, g

from app.utils.binance_request_guard import BinanceRateLimitError, BinanceRequestGuard
from app.utils.exchange_request_budget import ExchangeRateLimitError
from app.utils.manual_exchange_request import is_manual_exchange_request, manual_exchange_request


URL = "https://fapi.binance.com/fapi/v2/positionRisk"


@pytest.fixture
def guard():
    instance = BinanceRequestGuard()
    instance._redis_url = ""
    return instance


@pytest.mark.parametrize("cooldown", ["pressure", "ban", "coordinator"])
@pytest.mark.parametrize("mode", ["auto", "5"])
def test_manual_reads_and_commands_ignore_local_gate_only(guard, cooldown, monkeypatch, mode):
    monkeypatch.setenv("BINANCE_REST_READS_PER_SECOND", mode)
    if cooldown == "coordinator":
        monkeypatch.setattr(guard, "_connection", Mock(side_effect=ConnectionError("offline")))
    else:
        guard._extend("live", cooldown, 60)
    with pytest.raises(BinanceRateLimitError):
        guard.before_request(URL)
    with manual_exchange_request():
        for method in ("GET", "POST", "DELETE"):
            guard.before_request(URL, method)
    with pytest.raises(BinanceRateLimitError):
        guard.before_request(URL)


def test_scope_resets_after_nested_exception_and_does_not_leak_to_workers(guard):
    guard._extend("live", "pressure", 60)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with manual_exchange_request():
            with pytest.raises(ValueError):
                with manual_exchange_request():
                    raise ValueError("failed")
            assert is_manual_exchange_request()
            with pytest.raises(BinanceRateLimitError):
                pool.submit(guard.before_request, URL).result(timeout=3)
    assert not is_manual_exchange_request()
    with pytest.raises(BinanceRateLimitError):
        guard.before_request(URL)


@pytest.mark.parametrize("status", [200, 418, 429])
def test_manual_http_is_sent_once_and_upstream_rejection_is_preserved(guard, monkeypatch, status):
    from app.services.live_trading import base

    guard._extend("live", "ban", 60)
    monkeypatch.setattr(base, "binance_request_guard", guard)
    response = Mock(status_code=status, headers={"Retry-After": "10"}, text='{"orderId":1}')
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    client = base.BaseRestClient("https://fapi.binance.com")
    client._request_session = Mock()
    client._request_session.request.return_value = response
    with manual_exchange_request():
        if status == 200:
            assert client._request("POST", "/fapi/v1/order")[0] == 200
        else:
            with pytest.raises(BinanceRateLimitError, match=f"HTTP {status}"):
                client._request("POST", "/fapi/v1/order")
    client._request_session.request.assert_called_once()
    with pytest.raises(BinanceRateLimitError):
        client._request("POST", "/fapi/v1/order")
    client._request_session.request.assert_called_once()


@pytest.mark.parametrize("url", [
    "https://www.okx.com/api/v5/trade/order", "https://api.bitget.com/api/v2/mix/order/place-order",
    "https://api.gateio.ws/api/v4/futures/usdt/orders", "https://api.bybit.com/v5/order/create",
    "https://api.hbdm.com/linear-swap-api/v1/swap_order",
])
def test_other_venues_keep_observing_upstream_limits_in_manual_scope(isolated_exchange_request_guard, url):
    guard = isolated_exchange_request_guard
    scope = guard.scope(url, "POST")
    guard.budgets[scope.venue]._extend(scope.ip, "ban", 60)
    with manual_exchange_request():
        assert guard.before_request(url, "POST") == scope
        with pytest.raises(ExchangeRateLimitError):
            guard.observe(scope, 429, {"Retry-After": "10"}, "{}")
    with pytest.raises(ExchangeRateLimitError):
        guard.before_request(url, "POST")


@pytest.mark.parametrize("position_error", [False, True])
def test_close_route_reads_fresh_size_under_pressure_and_never_closes_on_failed_read(guard, monkeypatch, position_error):
    from app.routes import quick_trade
    from app.services.pending_orders import live_order_phases

    guard._extend("live", "pressure", 60)
    calls = []
    monkeypatch.setattr(quick_trade, "_build_product_aware_config", lambda *a, **k: ({"exchange_id": "binance"}, {}))
    monkeypatch.setattr(quick_trade, "create_exchange_client", lambda *a, **k: object())

    def positions(*args, **kwargs):
        guard.before_request(URL)
        calls.append("fresh_position")
        if position_error:
            guard.observe(URL, 429, {"Retry-After": "10"})
        return [{"symbol": "BTC/USDT", "size": .0061, "side": "long", "entry_price": 100}]

    def submit(**kwargs):
        guard.before_request(URL, "POST")
        calls.append(kwargs)
        return SimpleNamespace(exchange_order_id="close-1", filled=0, avg_price=0, raw={})

    monkeypatch.setattr(quick_trade, "_fetch_exchange_positions_raw", positions)
    monkeypatch.setattr(live_order_phases, "place_live_limit_order", submit)
    monkeypatch.setattr(quick_trade, "enrich_fill", lambda *a, **k: {"filled": 0, "status": "open"})
    monkeypatch.setattr(quick_trade, "_record_quick_trade", lambda **k: 1)
    raw = inspect.unwrap(quick_trade.close_position)
    command = inspect.unwrap(quick_trade.close_position, stop=lambda f: getattr(f, "__wrapped__", None) is raw)
    app = Flask(__name__)
    with app.test_request_context():
        g.user_id = 101
        result = command({"credential_id": 9, "symbol": "BTC/USDT", "market_type": "swap",
                          "position_side": "long", "size": .1, "order_type": "limit", "price": 110})
    assert calls[0] == "fresh_position"
    if position_error:
        assert len(calls) == 1
        assert result[1] == 500
    else:
        assert result.json["code"] == 1
        assert len(calls) == 2
        assert calls[1]["amount"] == .0061
        assert calls[1]["reduce_only"] is True
    assert not is_manual_exchange_request()
