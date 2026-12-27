from decimal import Decimal
from unittest.mock import Mock

import pytest

from app.services.live_trading.base import LiveTradingError
from app.services.live_trading.native_protection import NativeProtectionRequest, place_native_protection_orders
from app.services.quick_trade.protection_policy import validate_manual_protection


def request(**overrides):
    return NativeProtectionRequest(**dict(
        dict(symbol="BTC/USDT", pos_side="long", quantity=0.002, entry_price=100,
             trailing_stop_pct=0.02, trailing_activation_pct=0.05, client_order_id="entry-1"),
        **overrides,
    ))


@pytest.mark.parametrize("side,amount,activation,rises", [("long", "-2", "105.0", True), ("short", "2", "95.0", False)])
def test_gate_native_trailing_preserves_percent_signed_quantity_and_activation(side, amount, activation, rises):
    from app.services.live_trading.gate import GateUsdtFuturesClient
    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client._resolve_order_size = Mock(return_value=(amount, None))
    client._normalize_price = lambda **kw: (Decimal(str(kw["price"])), 1)
    client._signed_request = Mock(return_value={"code": 0, "data": {"id": "trail-1"}})
    receipt = place_native_protection_orders(client, request(pos_side=side))
    method, path = client._signed_request.call_args.args
    body = client._signed_request.call_args.kwargs["json_body"]
    assert method == "POST" and path.endswith("/trail/create")
    text = body.pop("text")
    assert text.startswith("t-") and len(text[2:]) <= 28 and text[2:].isascii()
    assert body == dict(contract="BTC_USDT", amount=amount, activation_price=activation,
                        is_gte=rises, price_type=1, price_offset="2.00%", reduce_only=True)
    assert receipt[0]["_qd_protection"]["identifiers"][0]["value"] == "trail-1"


@pytest.mark.parametrize("margin", ["cross", "isolated"])
@pytest.mark.parametrize("hedge", [False, True])
def test_htx_trailing_uses_verified_mode_and_contract_quantity(margin, hedge):
    from app.services.live_trading.htx import HtxClient
    client = HtxClient.__new__(HtxClient)
    client._base_to_contracts = Mock(return_value=2)
    client._normalize_price = lambda **kw: (Decimal(str(kw["price"])), 1)
    client.detect_swap_hedge_mode = Mock(return_value=hedge)
    client._swap_private_request_raw = Mock(return_value={"status": "ok", "data": {"order_id_str": "123"}})
    result = place_native_protection_orders(client, request(margin_mode=margin))
    path = client._swap_private_request_raw.call_args.args[1]
    body = client._swap_private_request_raw.call_args.kwargs["json_body"]
    assert path.endswith("swap_track_order" if margin == "isolated" else "swap_cross_track_order")
    assert body["offset"] == ("close" if hedge else "both")
    assert body["volume"] == 2 and body["reduce_only"] == 1
    assert body["callback_rate"] == 0.02 and body["active_price"] == 105
    assert result[0]["_qd_protection"]["role"] == "trailing_stop"


def test_htx_unknown_mode_never_sends_tracking_order():
    from app.services.live_trading.htx import HtxClient
    client = HtxClient.__new__(HtxClient)
    client._base_to_contracts = Mock(return_value=2)
    client._normalize_price = lambda **kw: (Decimal("105"), 1)
    client.detect_swap_hedge_mode = Mock(return_value=None)
    client._swap_private_request_raw = Mock()
    with pytest.raises(LiveTradingError, match="position_mode_unknown"):
        place_native_protection_orders(client, request())
    client._swap_private_request_raw.assert_not_called()


@pytest.mark.parametrize("broker", ["ibkr", "tiger"])
def test_stock_trailing_limit_entry_supported_with_explicit_limits(broker):
    body = dict(trailing_stop_pct=0.02, order_type="limit")
    assert validate_manual_protection(body, exchange_id=broker, market_type="USStock")["trailing_stop_pct"] == 0.02
    for incompatible in ({"order_type": "market"}, {"trailing_activation_pct": 0.1}, {"sl_price": 90}):
        with pytest.raises(ValueError):
            validate_manual_protection({**body, **incompatible}, exchange_id=broker, market_type="USStock")


@pytest.mark.parametrize("field", ["quantity", "entry_price", "trailing_stop_pct", "trailing_activation_pct"])
def test_native_nonfinite_values_rejected_before_any_exchange_io(field):
    with pytest.raises(LiveTradingError, match="invalid_native"):
        place_native_protection_orders(Mock(), request(**{field: float("nan")}))


@pytest.mark.parametrize("take,stop,trail", [(120,90,0),(120,0,0.02),(0,0,0.02)])
def test_tiger_attached_order_uses_sdk_signature_and_percent_units(monkeypatch, take, stop, trail):
    from types import SimpleNamespace
    from app.services.openapi_brokers import TigerClient, TigerConfig
    from tests.test_openapi_brokers import FakeTigerTradeClient, fake_tiger_sdk
    trade = FakeTigerTradeClient()
    trade.get_open_orders = Mock(side_effect=TimeoutError("read failed"))
    sdk = fake_tiger_sdk(trade)
    sdk["order_leg"] = lambda leg_type, price=None, **kw: dict(leg_type=leg_type, price=price, **kw)
    def bracket(account, contract, action, quantity, limit_price, order_legs=None, time_in_force="DAY"):
        return SimpleNamespace(account=account, contract=contract, action=action, quantity=quantity,
                               limit_price=limit_price, order_type="LMT", order_legs=order_legs, status="NEW")
    sdk["limit_order_with_legs"] = bracket
    from tests.test_openapi_brokers import TIGER_TEST_PRIVATE_KEY
    client = TigerClient(TigerConfig(tiger_id="t", account_id="a", private_key=TIGER_TEST_PRIVATE_KEY))
    monkeypatch.setattr(client, "_sdk", lambda: sdk)
    result = client.place_limit_order(symbol="AAPL", side="buy", quantity=2, price=100,
                                     tp_price=take, sl_price=stop, trailing_stop_pct=trail)
    placed = [call[1] for call in trade.calls if call[0] == "place_order"]
    assert len(placed) == 1 and result.success
    assert placed[0].outside_rth is False
    assert len(placed[0].order_legs) == bool(take) + bool(stop) + bool(trail)
    if trail:
        assert placed[0].order_legs[-1]["trailing_percent"] == 2
        assert placed[0].order_legs[-1]["price"] is None
    assert result.raw["protection_status"] == "dispatching"


def test_webull_combo_is_atomic_and_does_not_claim_child_acceptance(monkeypatch):
    from app.services.openapi_brokers import WebullClient, WebullConfig
    client = WebullClient(WebullConfig(app_key="k", app_secret="s", account_id="a"))
    send = Mock(return_value={"orders": [{"order_id": "123"}]})
    monkeypatch.setattr(client, "_request", send)
    result = client.place_limit_order(symbol="AAPL", side="buy", quantity=2, price=100,
                                     tp_price=120, sl_price=90)
    send.assert_called_once()
    body = send.call_args.kwargs["body"]
    parent, take, stop = body["new_orders"]
    assert parent["combo_type"] == "MASTER"
    assert parent["side"] == "BUY" and take["side"] == stop["side"] == "SELL"
    assert take["limit_price"] == "120.0" and stop["stop_price"] == "90.0"
    assert "limit_price" not in stop
    assert len({body["client_combo_order_id"], *(o["client_order_id"] for o in body["new_orders"])}) == 4
    assert result.raw["protection_status"] == "dispatching"


def test_webull_fractional_protection_rejected_before_request(monkeypatch):
    from app.services.openapi_brokers import WebullClient, WebullConfig
    client = WebullClient(WebullConfig(app_key="k", app_secret="s", account_id="a"))
    send = Mock()
    monkeypatch.setattr(client, "_request", send)
    with pytest.raises(ValueError, match="invalidParameters"):
        client.place_market_order(symbol="AAPL", side="buy", quantity=0.1, sl_price=90)
    send.assert_not_called()


@pytest.mark.parametrize("venue", ["gate", "htx"])
def test_trailing_unknown_ack_is_not_success(venue):
    from app.services.live_trading.gate import GateUsdtFuturesClient
    from app.services.live_trading.htx import HtxClient
    cls = GateUsdtFuturesClient if venue == "gate" else HtxClient
    client = cls.__new__(cls)
    client._resolve_order_size = Mock(return_value=("-2", None))
    client._base_to_contracts = Mock(return_value=2)
    client._normalize_price = lambda **kw: (Decimal(str(kw["price"])), 1)
    client.detect_swap_hedge_mode = Mock(return_value=False)
    client._signed_request = Mock(return_value={"code": 0, "data": {}})
    client._swap_private_request_raw = Mock(return_value={"status": "ok", "data": {}})
    with pytest.raises(LiveTradingError, match="not_acknowledged"):
        place_native_protection_orders(client, request())


@pytest.mark.parametrize("statuses,expected", [
    ([], "dispatching"), (["new"], "dispatching"),
    (["new", "held"], "attached"), (["new", "pending_new"], "dispatching"),
    (["new", "rejected"], "failed"),
])
def test_alpaca_nested_children_define_protection_status(statuses, expected):
    from types import SimpleNamespace
    from app.services.alpaca_trading.client import AlpacaClient
    order = SimpleNamespace(legs=[SimpleNamespace(id=str(i+1), status=status) for i,status in enumerate(statuses)])
    result = AlpacaClient._protection_snapshot(order, 120, 90)
    assert result["protection_status"] == expected
    assert bool(result["protection_error"]) == (expected != "attached")


@pytest.mark.parametrize("kind", ["market", "limit"])
@pytest.mark.parametrize("read_fails", [False, True])
def test_alpaca_nested_read_failure_preserves_accepted_parent(monkeypatch, kind, read_fails):
    from types import SimpleNamespace
    from app.services.alpaca_trading import client as module
    accepted = SimpleNamespace(id="parent", status="accepted", filled_qty=0, filled_avg_price=0, submitted_at="now", legs=[])
    snapshot = SimpleNamespace(**{**vars(accepted), "legs": [SimpleNamespace(id="stop", status="held")]})
    client = module.AlpacaClient()
    client._ensure_connected = Mock()
    client._trading_client = Mock()
    client._trading_client.get_asset.return_value = SimpleNamespace(tradable=True, fractionable=True)
    client._trading_client.submit_order.return_value = accepted
    client._trading_client.get_order_by_id.side_effect = TimeoutError() if read_fails else lambda *a, **kw: snapshot
    sdk = dict(OrderSide=SimpleNamespace(BUY="buy", SELL="sell"), TimeInForce=SimpleNamespace(DAY="day",GTC="gtc"),
               OrderClass=SimpleNamespace(BRACKET="bracket",OTO="oto"), MarketOrderRequest=SimpleNamespace,
               LimitOrderRequest=SimpleNamespace, TakeProfitRequest=SimpleNamespace, StopLossRequest=SimpleNamespace,
               GetOrderByIdRequest=SimpleNamespace)
    monkeypatch.setattr(module, "_ensure_alpaca", lambda: sdk)
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    method = client.place_market_order if kind == "market" else client.place_limit_order
    result = method("AAPL", "buy", 2, stop_loss_price=90, **({"price":100} if kind=="limit" else {}))
    assert result.success and result.order_id == "parent"
    assert result.raw["protection_status"] == ("dispatching" if read_fails else "attached")
    assert client._trading_client.get_order_by_id.call_args.kwargs["filter"].nested is True
    client._trading_client.submit_order.assert_called_once()


@pytest.mark.parametrize("child_status,expected", [("NEW","attached"),(None,"dispatching"),("PENDING_NEW","dispatching")])
def test_webull_matches_unordered_child_receipts_without_inventing_status(monkeypatch, child_status, expected):
    from app.services.openapi_brokers import WebullClient, WebullConfig
    client = WebullClient(WebullConfig(app_key="k", app_secret="s", account_id="a"))
    def send(method, path, *, body):
        assert method == "POST"
        return {"orders": [dict(client_order_id=leg["client_order_id"],order_id=f"exchange-{i}",status=child_status if i else "NEW") for i,leg in reversed(list(enumerate(body["new_orders"])))]}
    transport = Mock(side_effect=send)
    monkeypatch.setattr(client, "_request", transport)
    result = client.place_limit_order(symbol="AAPL", side="buy", quantity=2, price=100, tp_price=120, sl_price=90)
    assert result.order_id == transport.call_args.kwargs["body"]["new_orders"][0]["client_order_id"]
    assert result.raw["broker_order_id"] == "exchange-0"
    assert result.raw["protection_status"] == expected
    transport.assert_called_once()


@pytest.mark.parametrize("child_id,child_status,expected", [("321","NEW","attached"),("", "NEW","dispatching"),("321",None,"dispatching")])
def test_tiger_empty_child_identity_or_status_never_confirms_protection(monkeypatch, child_id, child_status, expected):
    from types import SimpleNamespace
    from app.services.openapi_brokers import TigerClient, TigerConfig
    from tests.test_openapi_brokers import FakeTigerTradeClient, fake_tiger_sdk
    trade = FakeTigerTradeClient()
    trade.get_open_orders = Mock(return_value=[SimpleNamespace(id=child_id,status=child_status)])
    sdk = fake_tiger_sdk(trade)
    sdk["order_leg"] = lambda *args, **kwargs: object()
    sdk["limit_order_with_legs"] = lambda *args, **kwargs: SimpleNamespace(status="NEW")
    from tests.test_openapi_brokers import TIGER_TEST_PRIVATE_KEY
    client = TigerClient(TigerConfig(tiger_id="t", account_id="a", private_key=TIGER_TEST_PRIVATE_KEY))
    monkeypatch.setattr(client, "_sdk", lambda: sdk)
    result = client.place_limit_order(symbol="AAPL", side="buy", quantity=2, price=100, sl_price=90)
    assert result.success and result.raw["protection_status"] == expected
    assert len([call for call in trade.calls if call[0] == "place_order"]) == 1
