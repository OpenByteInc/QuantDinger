"""Binance close intent must survive sizing and position-mode adaptation."""

import inspect
from unittest.mock import Mock

import pytest
from flask import Flask, g

from app.services.grid.exchange_orders import _place_grid_limit_order_once
from app.services.live_trading import ws_order_transport
from app.services.live_trading.adapters import LiveOrderPhaseAdapter
from app.services.live_trading.base import LiveTradingError
from app.services.live_trading.binance import BinanceFuturesClient
from app.services.live_trading.contracts import OrderIntent
from app.services.live_trading.execution import place_order_from_signal


@pytest.fixture
def client(monkeypatch):
    instance = BinanceFuturesClient(api_key="test", secret_key="test")
    lot = {"stepSize": "0.0001", "minQty": "0.0001"}
    monkeypatch.setattr(instance, "get_symbol_filters", Mock(return_value={
        "LOT_SIZE": lot, "MARKET_LOT_SIZE": lot,
        "PRICE_FILTER": {"tickSize": "0.1", "minPrice": "0.1"},
        "MIN_NOTIONAL": {"notional": "50"},
        "_meta": {"quantityPrecision": 4},
    }))
    monkeypatch.setattr(instance, "get_mark_price", Mock(return_value=46000))
    monkeypatch.setattr(instance, "get_dual_side_position", Mock(return_value=False))
    monkeypatch.setattr(instance, "_signed_request", Mock(return_value={"orderId": 7}))
    return instance


@pytest.mark.parametrize("signal,side,leg", [
    ("close_long", "SELL", "LONG"), ("close_short", "BUY", "SHORT"),
    ("reduce_long", "SELL", "LONG"), ("reduce_short", "BUY", "SHORT"),
])
@pytest.mark.parametrize("hedge", [False, True, None])
def test_small_close_reaches_venue_with_correct_side(client, signal, side, leg, hedge):
    client.get_dual_side_position.return_value = hedge
    result = place_order_from_signal(
        client=client, signal_type=signal, symbol="BTC/USDT", amount=0.0001,
        market_type="swap", client_order_id="close-dust",
    )
    assert result.exchange_order_id == "7"
    client._signed_request.assert_called_once()
    params = client._signed_request.call_args.kwargs["params"]
    assert params["side"] == side
    assert params["quantity"] == "0.0001"
    assert "reduceOnly" not in params
    if hedge:
        assert params["positionSide"] == leg
    else:
        assert "positionSide" not in params
    client.get_mark_price.assert_not_called()


@pytest.mark.parametrize("signal", ["open_long", "open_short"])
def test_opening_orders_still_require_minimum_notional(client, signal):
    with pytest.raises(LiveTradingError, match="below MIN_NOTIONAL"):
        place_order_from_signal(
            client=client, signal_type=signal, symbol="BTC/USDT", amount=0.0001,
        )
    client._signed_request.assert_not_called()


def test_entry_reuses_sizing_price_above_minimum(client):
    place_order_from_signal(client, signal_type="open_long", symbol="XAUT/USDT",
                            amount=0.0277, market_type="swap", reference_price=3600)
    client.get_mark_price.assert_not_called()
    client._signed_request.assert_called_once()
    params = client._signed_request.call_args.kwargs["params"]
    assert params["quantity"] == "0.0277"
    assert "quoteOrderQty" not in params


def test_small_reference_alone_cannot_veto_entry(client):
    place_order_from_signal(client, signal_type="open_long", symbol="BTC/USDT",
                            amount=0.002, market_type="swap", reference_price=10)
    client.get_mark_price.assert_called_once()
    client._signed_request.assert_called_once()


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_small_close_still_obeys_minimum_quantity(client, side):
    with pytest.raises(LiveTradingError, match="below step/minQty"):
        client.place_market_order(symbol="BTCUSDT", side=side, quantity=0.00001, reduce_only=True)
    client._signed_request.assert_not_called()


@pytest.mark.parametrize("method", ["place_market_order", "place_limit_order"])
@pytest.mark.parametrize("side,leg", [("BUY", "short"), ("SELL", "long")])
@pytest.mark.parametrize("hedge", [True, False, None])
def test_mode_mismatch_retry_keeps_close_semantics(client, method, side, leg, hedge):
    client.get_dual_side_position.return_value = hedge
    client._signed_request.side_effect = [
        LiveTradingError("Binance error: {'code': -4061, 'msg': 'Position side mismatch'}"),
        {"orderId": 8},
    ]
    extra = {"price": 46000} if method == "place_limit_order" else {}
    result = getattr(client, method)(
        symbol="BTCUSDT", side=side, quantity=0.0001, reduce_only=True,
        position_side=leg, client_order_id="mode-close", **extra,
    )
    assert result.exchange_order_id == "8"
    first, retry = [call.kwargs["params"] for call in client._signed_request.call_args_list]
    assert retry["side"] == side
    assert retry["quantity"] == "0.0001"
    assert retry["newClientOrderId"] == first["newClientOrderId"]
    assert "reduceOnly" not in first
    assert "reduceOnly" not in retry
    if hedge:
        assert first["positionSide"] == leg.upper()
        assert "positionSide" not in retry
    else:
        assert "positionSide" not in first
        assert retry["positionSide"] == leg.upper()


def test_position_conflict_does_not_replay_order(client):
    client._signed_request.side_effect = LiveTradingError(
        "Binance WebSocket order rejected: {'status': 400, 'error': "
        "{'code': -2022, 'msg': 'ReduceOnly Order is rejected.'}}"
    )
    with pytest.raises(LiveTradingError, match="-2022"):
        client.place_market_order(symbol="BTCUSDT", side="BUY", quantity=0.0107, reduce_only=True)
    client._signed_request.assert_called_once()
    assert "reduceOnly" not in client._signed_request.call_args.kwargs["params"]


@pytest.mark.parametrize("kind", ["market", "limit"])
@pytest.mark.parametrize("side,leg", [("buy", "short"), ("sell", "long")])
@pytest.mark.parametrize("hedge", [False, True])
def test_worker_close_intent_survives_wire_parameter_change(client, kind, side, leg, hedge):
    client.get_dual_side_position.return_value = hedge
    adapter = LiveOrderPhaseAdapter(client=client, exchange_id="binance", payload={}, exchange_config={})
    intent = OrderIntent(
        symbol="BTC/USDT", side=side, quantity=0.0053, pos_side=leg,
        price=46000 if kind == "limit" else 0, reduce_only=True, client_order_id="strategy-close",
    )
    getattr(adapter, f"place_{kind}_order")(intent)
    params = client._signed_request.call_args.kwargs["params"]
    assert intent.reduce_only
    assert params["side"] == side.upper()
    assert params["type"] == kind.upper()
    assert params["quantity"] == "0.0053"
    assert params.get("positionSide") == (leg.upper() if hedge else None)
    assert "reduceOnly" not in params


@pytest.mark.parametrize("order_type", ["market", "limit"])
@pytest.mark.parametrize("amount,expected", [
    ("-0.0107", "0.0053"), ("-0.0021", "0.0021"), ("0", None), ("0.0021", None),
])
def test_quick_trade_short_close_uses_fresh_venue_quantity(client, monkeypatch, order_type, amount, expected):
    from app.routes import quick_trade
    from app.services.live_trading import fee_quote

    position = {"symbol": "BTCUSDT", "positionSide": "BOTH", "positionAmt": amount, "entryPrice": "46000"}
    record = Mock(return_value=1)
    monkeypatch.setattr(quick_trade, "_build_product_aware_config", Mock(return_value=({"exchange_id": "binance"}, {})))
    monkeypatch.setattr(quick_trade, "create_exchange_client", Mock(return_value=client))
    monkeypatch.setattr(quick_trade, "_fetch_exchange_positions_raw", Mock(return_value=[position]))
    monkeypatch.setattr(quick_trade, "enrich_fill", Mock(return_value={"filled": 0, "status": "open"}))
    monkeypatch.setattr(fee_quote, "fee_to_quote", Mock(return_value=None))
    monkeypatch.setattr(quick_trade, "_record_quick_trade", record)

    with Flask(__name__).test_request_context():
        g.user_id = 101
        response = inspect.unwrap(quick_trade.close_position)({
            "credential_id": 9, "symbol": "BTC/USDT", "market_type": "swap", "order_type": order_type,
            "price": 46000, "size": 0.0053, "position_side": "short",
        })
    if expected is None:
        assert response[1] == 404
        client._signed_request.assert_not_called()
        record.assert_not_called()
        return

    assert response.json["code"] == 1
    client._signed_request.assert_called_once()
    params = client._signed_request.call_args.kwargs["params"]
    assert (params["side"], params["type"], params["quantity"]) == ("BUY", order_type.upper(), expected)
    assert "reduceOnly" not in params
    assert "positionSide" not in params
    metadata = record.call_args.kwargs["raw_result"]["_quick_trade"]
    assert metadata["is_close"] and metadata["close_side"] == "short"


@pytest.mark.parametrize("demo", [True, False])
@pytest.mark.parametrize("transport", ["rest", "ws", "unavailable", "unknown"])
def test_half_short_close_on_signed_transports(client, monkeypatch, demo, transport):
    instance = BinanceFuturesClient(api_key="test", secret_key="test", enable_demo_trading=demo)
    monkeypatch.setattr(instance, "get_symbol_filters", client.get_symbol_filters)
    monkeypatch.setattr(instance, "get_dual_side_position", client.get_dual_side_position)
    monkeypatch.setattr(instance, "_ensure_server_time", Mock())
    http = Mock(return_value=(200, {"orderId": 7}, ""))
    monkeypatch.setattr(instance, "_request", http)
    monkeypatch.setenv("LIVE_TRADING_WS_ORDER_ENTRY", "false" if transport == "rest" else "true")
    socket = Mock()
    monkeypatch.setattr(ws_order_transport, "_connection", Mock(return_value=socket))
    if transport == "unavailable":
        socket.request.side_effect = ws_order_transport.WebSocketOrderUnavailable("not sent")
    elif transport == "unknown":
        socket.request.side_effect = ws_order_transport.WebSocketOrderUnknown("sent without reply")
    else:
        socket.request.return_value = {"status": 200, "result": {"orderId": 7}}

    def submit():
        return place_order_from_signal(
            client=instance, signal_type="close_short", symbol="BTC/USDT", amount=0.0053,
            market_type="swap", client_order_id="half-short",
        )

    if transport == "unknown":
        with pytest.raises(ws_order_transport.WebSocketOrderUnknown):
            submit()
    else:
        assert submit().exchange_order_id == "7"
    assert http.call_count == int(transport in {"rest", "unavailable"})
    assert socket.request.call_count == int(transport != "rest")
    submitted = [call.kwargs["params"] for call in http.call_args_list]
    submitted.extend(call.args[0]["params"] for call in socket.request.call_args_list)
    for params in submitted:
        assert params["symbol"] == "BTCUSDT"
        assert (params["side"], params["type"], params["quantity"]) == ("BUY", "MARKET", "0.0053")
        assert params["newClientOrderId"].endswith("half-short")
        assert "signature" in params
        assert "reduceOnly" not in params
        assert "positionSide" not in params


@pytest.mark.parametrize("code,attempts", [(-2022, 1), (-1021, 2)])
def test_rest_retries_only_timestamp_code_not_incidental_digits(client, monkeypatch, code, attempts):
    monkeypatch.setenv("LIVE_TRADING_WS_ORDER_ENTRY", "false")
    monkeypatch.setattr(client, "_ensure_server_time", Mock())
    message = f'{{"code": {code}, "msg": "request 1021"}}'
    http = Mock(side_effect=[(400, {"code": code}, message), (200, {"orderId": 8}, "")])
    monkeypatch.setattr(client, "_request", http)
    monkeypatch.delattr(client, "_signed_request")
    if code == -2022:
        with pytest.raises(LiveTradingError, match="-2022"):
            client.place_market_order(symbol="BTCUSDT", side="BUY", quantity=0.0053, reduce_only=True)
    else:
        result = client.place_market_order(symbol="BTCUSDT", side="BUY", quantity=0.0053, reduce_only=True)
        assert result.exchange_order_id == "8"
    assert http.call_count == attempts
    assert all("reduceOnly" not in call.kwargs["params"] for call in http.call_args_list)


@pytest.mark.parametrize("hedge", [False, True])
def test_grid_resting_exit_keeps_venue_protection_across_mode_change(client, hedge):
    client.get_dual_side_position.return_value = hedge
    client._signed_request.side_effect = [LiveTradingError('HTTP 400: {"code": -4061}'), {"orderId": 8}]
    _place_grid_limit_order_once(
        client, symbol="BTCUSDT", side="buy", quantity=0.01, price=46000,
        market_type="swap", exchange_config={}, reduce_only=True,
    )
    first, retry = [call.kwargs["params"] for call in client._signed_request.call_args_list]
    net, dual = (retry, first) if hedge else (first, retry)
    assert "positionSide" not in net and net["reduceOnly"] == "true"
    assert dual["positionSide"] == "SHORT" and "reduceOnly" not in dual


@pytest.mark.parametrize("method", ["place_market_order", "place_limit_order"])
@pytest.mark.parametrize("hedge", [False, True])
def test_rejection_reports_submitted_fields_without_rechecking_mode(client, method, hedge):
    client.get_dual_side_position.return_value = hedge
    client._signed_request.side_effect = LiveTradingError('Binance HTTP 400: {"code":-2022}')
    extra = {"price": 46000} if method == "place_limit_order" else {}
    with pytest.raises(LiveTradingError, match="-2022") as caught:
        getattr(client, method)(
            symbol="BTCUSDT", side="BUY", position_side="short", quantity=0.0107,
            reduce_only=True, client_order_id="private-client-id", **extra,
        )
    client.get_dual_side_position.assert_called_once()
    client._signed_request.assert_called_once()
    params = client._signed_request.call_args.kwargs["params"]
    message = str(caught.value)
    assert "private-client-id" not in message
    if method == "place_market_order":
        assert "markPrice=n/a notional=n/a" in message
    for key in ("positionSide", "reduceOnly"):
        assert f"{key}={params.get(key, 'omitted')}" in message
