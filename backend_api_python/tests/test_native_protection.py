from decimal import Decimal

import pytest

from app.services.live_trading.base import LiveTradingError
from app.services.live_trading.native_protection import (
    NativeProtectionRequest,
    place_native_protection_orders,
    protection_prices_from_payload,
)


def _request(**overrides):
    values = {
        "symbol": "BTC/USDT",
        "pos_side": "long",
        "quantity": 0.01,
        "entry_price": 100.0,
        "stop_loss_price": 90.0,
        "take_profit_price": 120.0,
        "margin_mode": "cross",
        "client_order_id": "qdprot1",
    }
    values.update(overrides)
    return NativeProtectionRequest(**values)


def test_partial_fill_protection_client_ids_are_stable_and_distinct():
    from app.services.pending_order_worker import PendingOrderWorker

    first = PendingOrderWorker._protection_client_order_id(17, 0.01)
    retry = PendingOrderWorker._protection_client_order_id(17, 0.01)
    second = PendingOrderWorker._protection_client_order_id(17, 0.02)
    assert first == retry
    assert first != second
    assert len(first) <= 32


def test_resolves_strategy_protection_percentages():
    stop, take, trailing, activation = protection_prices_from_payload(
        {
            "protection": {
                "stop_loss_pct": 0.1,
                "take_profit_pct": 0.2,
                "trailing_stop_pct": 0.03,
                "trailing_activation_pct": 0.04,
            }
        },
        entry_price=100,
        pos_side="long",
    )
    assert stop == pytest.approx(90)
    assert take == pytest.approx(120)
    assert trailing == pytest.approx(0.03)
    assert activation == pytest.approx(0.04)


@pytest.mark.parametrize("side,stop,take", [("long", 97, 108), ("short", 103, 92)])
def test_nested_absolute_prices_take_precedence_over_percentages(side, stop, take):
    result = protection_prices_from_payload(
        {"protection": {
            "stop_loss_price": stop, "take_profit_price": take,
            "stop_loss_pct": 0.1, "take_profit_pct": 0.2,
        }}, entry_price=100, pos_side=side,
    )
    assert result[:2] == (stop, take)


@pytest.mark.parametrize("override", [0, 0.25])
def test_partial_native_rule_is_omitted_without_removing_full_stop(override):
    result = protection_prices_from_payload(
        {"protection": {
            "stop_loss_pct": 0.1, "take_profit_pct": 0.2,
            "exit_fraction": 0.5, "stop_loss_exit_fraction": 1,
            "take_profit_exit_fraction": override,
        }}, entry_price=100, pos_side="long",
    )
    assert result == (90, 0, 0, 0)


@pytest.mark.parametrize("extra", [
    {"trailing_stop_points": 2},
    {"trailing_activation_points": 4},
    {"trailing_exit_fraction": 0.5},
])
def test_native_trailing_does_not_approximate_runtime_only_rules(extra):
    result = protection_prices_from_payload(
        {"protection": {
            "stop_loss_pct": 0.1, "trailing_stop_pct": 0.03,
            "trailing_activation_pct": 0.04, **extra,
        }}, entry_price=100, pos_side="long",
    )
    assert result == (90, 0, 0, 0)


def test_broker_projection_preserves_full_stop_but_not_partial_take_profit():
    from app.services.pending_orders.broker_support import broker_protection_prices

    result = broker_protection_prices(
        {"protection": {
            "stop_loss_price": 95, "take_profit_price": 110,
            "take_profit_exit_fraction": 0.5,
        }}, signal_type="open_long", entry_price=100,
    )
    assert result == (95, 0)


@pytest.mark.parametrize("fraction,expected_stop", [
    ("0.999999999999999999", 0), ("NaN", 0), ("Infinity", 0),
    ("invalid", 0), (-0.1, 0), (1.1, 0), (0, 0), ("1.000", 90), (1.0, 90),
])
def test_native_full_exit_requires_exact_valid_fraction(fraction, expected_stop):
    result = protection_prices_from_payload(
        {"protection": {"stop_loss_pct": 0.1, "exit_fraction": fraction}},
        entry_price=100, pos_side="long",
    )
    assert result[0] == pytest.approx(expected_stop)


def test_binance_uses_current_algo_order_endpoint():
    from app.services.live_trading.binance import BinanceFuturesClient

    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.broker_id = BinanceFuturesClient._BROKER_ID
    client.get_dual_side_position = lambda: False
    calls = []
    client._signed_request = lambda method, path, params: calls.append((method, path, params)) or {"algoId": 1}

    result = place_native_protection_orders(client, _request())

    assert len(result) == 2
    assert {call[2]["type"] for call in calls} == {"STOP_MARKET", "TAKE_PROFIT_MARKET"}
    assert all(call[1] == "/fapi/v1/algoOrder" for call in calls)
    assert all(call[2]["reduceOnly"] == "true" for call in calls)
    assert all(
        call[2]["clientAlgoId"].startswith(f"x-{BinanceFuturesClient._BROKER_ID}")
        for call in calls
    )
    assert len({call[2]["clientAlgoId"] for call in calls}) == 2
    assert {item["_qd_protection"]["role"] for item in result} == {
        "stop_loss",
        "take_profit",
    }
    assert all(item["_qd_protection"]["identifiers"] for item in result)


def test_binance_trailing_protection_keeps_partner_attribution():
    from app.services.live_trading.binance import BinanceFuturesClient

    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.broker_id = BinanceFuturesClient._BROKER_ID
    client.get_dual_side_position = lambda: False
    calls = []
    client._signed_request = (
        lambda method, path, params: calls.append((method, path, params)) or {"algoId": 1}
    )

    result = place_native_protection_orders(
        client,
        _request(
            stop_loss_price=0,
            take_profit_price=0,
            trailing_stop_pct=0.02,
            trailing_activation_pct=0.01,
        ),
    )

    assert len(result) == 1
    assert calls[0][2]["type"] == "TRAILING_STOP_MARKET"
    assert calls[0][2]["clientAlgoId"].startswith(
        f"x-{BinanceFuturesClient._BROKER_ID}"
    )


def test_binance_normalizes_native_protection_to_exchange_filters():
    from app.services.live_trading.binance import BinanceFuturesClient

    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.broker_id = BinanceFuturesClient._BROKER_ID
    client.get_dual_side_position = lambda: False
    client.get_symbol_filters = lambda **_kwargs: {
        "PRICE_FILTER": {"tickSize": "0.1", "minPrice": "0.1"},
        "LOT_SIZE": {"stepSize": "0.001", "minQty": "0.001"},
        "MARKET_LOT_SIZE": {"stepSize": "0.001", "minQty": "0.001"},
        "_meta": {"pricePrecision": 1, "quantityPrecision": 3},
    }
    calls = []
    client._signed_request = (
        lambda method, path, params: calls.append((method, path, params))
        or {"algoId": len(calls)}
    )

    result = place_native_protection_orders(
        client,
        _request(
            quantity=0.001234,
            entry_price=76049.9,
            stop_loss_price=74148.6525,
            take_profit_price=77951.14749999999,
            trailing_stop_pct=0.02,
            trailing_activation_pct=0.05,
        ),
    )

    assert len(result) == 3
    assert all(call[2]["quantity"] == "0.001" for call in calls)
    by_type = {call[2]["type"]: call[2] for call in calls}
    assert by_type["STOP_MARKET"]["triggerPrice"] == "74148.6"
    assert by_type["TAKE_PROFIT_MARKET"]["triggerPrice"] == "77951.1"
    assert by_type["TRAILING_STOP_MARKET"]["activatePrice"] == "79852.3"


def test_binance_rejects_native_protection_quantity_below_exchange_minimum():
    from app.services.live_trading.binance import BinanceFuturesClient

    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.broker_id = BinanceFuturesClient._BROKER_ID
    client.get_dual_side_position = lambda: False
    client.get_symbol_filters = lambda **_kwargs: {
        "PRICE_FILTER": {"tickSize": "0.1", "minPrice": "0.1"},
        "LOT_SIZE": {"stepSize": "0.001", "minQty": "0.001"},
        "MARKET_LOT_SIZE": {"stepSize": "0.001", "minQty": "0.001"},
    }
    calls = []
    client._signed_request = lambda *_args, **_kwargs: calls.append(True)

    with pytest.raises(
        LiveTradingError,
        match="binance_native_protection_quantity_below_minimum",
    ):
        place_native_protection_orders(client, _request(quantity=0.0009))

    assert calls == []


def test_okx_hedge_protection_uses_position_side_without_net_only_reduce_flag():
    from app.services.live_trading.okx import OkxClient

    client = OkxClient.__new__(OkxClient)
    client.broker_code = "broker"
    client._normalize_order_size = lambda **_kwargs: (Decimal("2"), 0)
    client._resolve_pos_side = lambda **_kwargs: "long"
    calls = []
    client._signed_request = lambda method, path, json_body=None, params=None: calls.append(json_body) or {"data": [{"algoId": "1"}]}

    result = place_native_protection_orders(client, _request())

    assert len(result) == 2
    assert all("reduceOnly" not in body for body in calls)
    assert calls[0]["tag"] == "broker"
    assert any("slTriggerPx" in body for body in calls)
    assert any("tpTriggerPx" in body for body in calls)
    assert len({body["algoClOrdId"] for body in calls}) == 2
    assert all(body["algoClOrdId"].isascii() and body["algoClOrdId"].isalnum() for body in calls)
    assert {item["_qd_protection"]["role"] for item in result} == {
        "stop_loss",
        "take_profit",
    }


@pytest.mark.parametrize("entry_id", ["qdentry123", "q" * 32, "q" * 100, "entry-/\u4fdd\u62a4"])
@pytest.mark.parametrize("echo_id", [True, False])
def test_okx_protection_ids_are_valid_stable_and_distinct(entry_id, echo_id):
    from app.services.live_trading.okx import OkxClient

    client = OkxClient.__new__(OkxClient)
    client.broker_code = ""
    client._normalize_order_size = lambda **_kwargs: (Decimal("2"), 0)
    client._normalize_price = lambda **kwargs: (Decimal(str(kwargs["price"])), 2)
    client._resolve_pos_side = lambda **_kwargs: "net"
    calls = []

    def submit(method, path, json_body):
        assert (method, path) == ("POST", "/api/v5/trade/order-algo")
        calls.append(json_body)
        data = {"algoId": "exchangealgo"}
        if echo_id:
            data["algoClOrdId"] = "exchangereturned"
        return {"data": [data]}

    client._signed_request = submit

    def place(identity):
        calls.clear()
        receipt = place_native_protection_orders(
            client, _request(client_order_id=identity, trailing_stop_pct=0.02),
        )
        for item, body in zip(receipt, calls):
            identifiers = [{"type": "algo_id", "value": "exchangealgo"}]
            client_id = "exchangereturned" if echo_id else body.get("algoClOrdId")
            if client_id:
                identifiers.append({"type": "algo_client_id", "value": client_id})
            assert item["_qd_protection"]["identifiers"] == identifiers
        return [body.get("algoClOrdId") for body in calls]

    first = place(entry_id)
    assert len(first) == len(set(first)) == 3
    assert all(value.isascii() and value.isalnum() and len(value) <= 32 for value in first)
    assert place(entry_id) == first
    assert set(place(entry_id + "next")).isdisjoint(first)
    assert set(place("entry-one")).isdisjoint(place("entryone"))
    assert place("") == [None, None, None]


def test_okx_net_protection_sets_reduce_only():
    from app.services.live_trading.okx import OkxClient

    client = OkxClient.__new__(OkxClient)
    client.broker_code = ""
    client._normalize_order_size = lambda **_kwargs: (Decimal("2"), 0)
    client._resolve_pos_side = lambda **_kwargs: "net"
    calls = []
    client._signed_request = (
        lambda method, path, json_body=None, params=None: calls.append(json_body)
        or {"data": [{"algoId": "1"}]}
    )

    place_native_protection_orders(client, _request())

    assert calls
    assert all(body["reduceOnly"] == "true" for body in calls)


def test_okx_snaps_trigger_and_activation_prices_to_tick():
    from app.services.live_trading.okx import OkxClient

    client = OkxClient.__new__(OkxClient)
    client.broker_code = ""
    client._normalize_order_size = lambda **_kwargs: (Decimal("2"), 0)
    client._resolve_pos_side = lambda **_kwargs: "net"
    client.get_instrument = lambda **_kwargs: {"tickSz": "0.1"}
    calls = []
    client._signed_request = (
        lambda method, path, json_body=None, params=None: calls.append(json_body)
        or {"data": [{"algoId": "1"}]}
    )

    place_native_protection_orders(
        client,
        _request(
            entry_price=76049.9,
            stop_loss_price=74148.6525,
            take_profit_price=77951.14749999999,
            trailing_stop_pct=0.05,
            trailing_activation_pct=0.05,
        ),
    )

    assert calls[0]["slTriggerPx"] == "74148.6"
    assert calls[1]["tpTriggerPx"] == "77951.1"
    assert calls[2]["activePx"] == "79852.3"


def test_okx_rejects_native_protection_quantity_below_exchange_minimum():
    from app.services.live_trading.okx import OkxClient

    client = OkxClient.__new__(OkxClient)
    client.broker_code = ""
    client._normalize_order_size = lambda **_kwargs: (Decimal("0"), 3)
    client._resolve_pos_side = lambda **_kwargs: "net"

    with pytest.raises(
        LiveTradingError,
        match="okx_native_protection_quantity_below_minimum",
    ):
        place_native_protection_orders(client, _request(quantity=0.0001))


def test_bitget_keeps_channel_header_path_and_position_side():
    from app.services.live_trading.bitget import BitgetMixClient

    client = BitgetMixClient.__new__(BitgetMixClient)
    client._normalize_size = lambda **_kwargs: (Decimal("0.01"), 2)
    calls = []
    client._signed_request = lambda method, path, json_body=None, params=None: calls.append((path, json_body)) or {"code": "00000"}

    place_native_protection_orders(client, _request())

    assert len(calls) == 1
    path, body = calls[0]
    assert path == "/api/v3/trade/place-strategy-order"
    assert body["posSide"] == "long"
    assert body["reduceOnly"] == "yes"
    assert body["stopLoss"] == "90"
    assert body["takeProfit"] == "120"


def test_bitget_snaps_trigger_and_activation_prices_to_contract_tick():
    from app.services.live_trading.bitget import BitgetMixClient

    client = BitgetMixClient.__new__(BitgetMixClient)
    client._normalize_size = lambda **_kwargs: (Decimal("0.01"), 2)
    client.get_contract = lambda **_kwargs: {"pricePrecision": "1", "priceMultiplier": "0.1"}
    calls = []
    client._signed_request = (
        lambda method, path, json_body=None, params=None: calls.append(json_body)
        or {"code": "00000"}
    )

    place_native_protection_orders(
        client,
        _request(
            entry_price=76049.9,
            stop_loss_price=74148.6525,
            take_profit_price=79852.395,
            trailing_stop_pct=0.05,
            trailing_activation_pct=0.05,
        ),
    )

    assert calls[0]["stopLoss"] == "74148.6"
    assert calls[0]["takeProfit"] == "79852.3"
    assert calls[1]["trailingStopParams"]["activationPrice"] == "79852.3"


def test_bitget_rejects_native_protection_quantity_below_exchange_minimum():
    from app.services.live_trading.bitget import BitgetMixClient

    client = BitgetMixClient.__new__(BitgetMixClient)
    client._normalize_size = lambda **_kwargs: (Decimal("0"), 3)

    with pytest.raises(
        LiveTradingError,
        match="bitget_native_protection_quantity_below_minimum",
    ):
        place_native_protection_orders(client, _request(quantity=0.0001))


@pytest.mark.parametrize("mode,position,expected", [
    ("hedge_mode", "long", "long"), ("hedge_mode", "short", "short"),
    ("one_way_mode", "long", "buy"), ("one_way_mode", "short", "sell"),
])
def test_bitget_classic_protection_uses_position_direction(mode, position, expected, monkeypatch):
    from app.services.live_trading.bitget_compat import BitgetCompatibleMixClient

    client = BitgetCompatibleMixClient(api_key="mode-test", secret_key="test",
                                       passphrase="test", account_mode="classic")
    route = client._classic_client
    monkeypatch.setattr(route, "_shared_pos_mode_cache", {})
    route._normalize_size = lambda **_: (Decimal("0.01"), 2)
    route.get_contract = lambda **_: {"pricePlace": "1", "priceEndStep": "5"}
    calls = []

    def signed(method, path, **kwargs):
        calls.append((method, path, kwargs))
        if method == "GET":
            assert path == "/api/v2/mix/account/account"
            return {"code": "00000", "data": {"posMode": mode}}
        assert path == "/api/v2/mix/order/place-tpsl-order"
        return {"code": "00000", "data": {"orderId": str(len(calls))}}

    route._signed_request = signed
    request = _request(pos_side=position, trailing_stop_pct=0.02,
                       stop_loss_price=90 if position == "long" else 110,
                       take_profit_price=120 if position == "long" else 80)
    place_native_protection_orders(client, request)
    assert [method for method, _, _ in calls] == ["GET", "POST", "POST", "POST"]
    legs = [args["json_body"] for _, _, args in calls[1:]]
    assert [leg["planType"] for leg in legs] == ["loss_plan", "profit_plan", "moving_plan"]
    assert all(leg["holdSide"] == expected and leg["size"] == "0.01" for leg in legs)
    assert "executePrice" not in legs[-1]


def test_bitget_classic_account_uses_v2_native_protection_orders():
    from app.services.live_trading.bitget_compat import BitgetCompatibleMixClient

    client = BitgetCompatibleMixClient(
        api_key="classic-native-protection",
        secret_key="secret",
        passphrase="passphrase",
        account_mode="classic",
    )
    routed = client._classic_client
    routed.get_account_pos_mode = lambda **_: "hedge_mode"
    routed._normalize_size = lambda **_kwargs: (Decimal("0.01"), 2)
    routed.get_contract = lambda **_kwargs: {"pricePlace": "1", "priceEndStep": "5"}
    calls = []
    routed._signed_request = (
        lambda method, path, json_body=None, params=None: calls.append((path, json_body))
        or {"code": "00000"}
    )

    place_native_protection_orders(client, _request())

    assert len(calls) == 2
    assert all(path == "/api/v2/mix/order/place-tpsl-order" for path, _body in calls)
    assert {body["planType"] for _path, body in calls} == {"loss_plan", "profit_plan"}
    assert all(body["holdSide"] == "long" for _path, body in calls)


def test_bitget_classic_snaps_trigger_prices_to_price_end_step():
    from app.services.live_trading.bitget_compat import BitgetCompatibleMixClient

    client = BitgetCompatibleMixClient(
        api_key="classic-native-protection",
        secret_key="secret",
        passphrase="passphrase",
        account_mode="classic",
    )
    routed = client._classic_client
    routed.get_account_pos_mode = lambda **_: "hedge_mode"
    routed._normalize_size = lambda **_kwargs: (Decimal("0.01"), 2)
    routed.get_contract = lambda **_kwargs: {"pricePlace": "1", "priceEndStep": "5"}
    calls = []
    routed._signed_request = (
        lambda method, path, json_body=None, params=None: calls.append(json_body)
        or {"code": "00000"}
    )

    place_native_protection_orders(
        client,
        _request(
            entry_price=76049.9,
            stop_loss_price=74148.6525,
            take_profit_price=79852.395,
            trailing_stop_pct=0.05,
            trailing_activation_pct=0.05,
        ),
    )

    assert [body["triggerPrice"] for body in calls] == ["74148.5", "79852", "79852"]


def test_bitget_classic_rejects_native_protection_quantity_below_exchange_minimum():
    from app.services.live_trading.bitget_compat import BitgetCompatibleMixClient

    client = BitgetCompatibleMixClient(
        api_key="classic-native-protection",
        secret_key="secret",
        passphrase="passphrase",
        account_mode="classic",
    )
    client._classic_client._normalize_size = lambda **_kwargs: (Decimal("0"), 2)

    with pytest.raises(
        LiveTradingError,
        match="bitget_native_protection_quantity_below_minimum",
    ):
        place_native_protection_orders(client, _request(quantity=0.0001))


def test_bybit_conditional_orders_are_reduce_only():
    from app.services.live_trading.bybit import BybitClient

    client = BybitClient.__new__(BybitClient)
    client._normalize_qty = lambda **_kwargs: (Decimal("0.01"), 2)
    client._resolve_position_idx = lambda *_args, **_kwargs: 1
    calls = []
    client._signed_request = lambda method, path, json_body=None, params=None: calls.append(json_body) or {"retCode": 0}

    place_native_protection_orders(client, _request())

    assert len(calls) == 2
    assert all(body["reduceOnly"] is True for body in calls)
    assert all(body["closeOnTrigger"] is True for body in calls)
    assert {body["triggerDirection"] for body in calls} == {1, 2}


def test_bybit_preserves_fixed_stop_and_keeps_percentage_trailing_runtime_owned():
    from app.services.live_trading.bybit import BybitClient

    client = BybitClient.__new__(BybitClient)
    client.category = "linear"
    client.get_instrument_info = lambda **_kwargs: {"priceFilter": {"tickSize": "0.1"}}
    client._normalize_qty = lambda **_kwargs: (Decimal("0.01"), 2)
    client._resolve_position_idx = lambda *_args, **_kwargs: 2
    calls = []
    client._signed_request = (
        lambda method, path, json_body=None, params=None: calls.append(json_body)
        or {"retCode": 0}
    )

    responses = place_native_protection_orders(
        client,
        _request(
            pos_side="short",
            entry_price=76049.9,
            stop_loss_price=77951.14749999999,
            take_profit_price=0,
            trailing_stop_pct=0.05,
            trailing_activation_pct=0.05,
        ),
    )

    assert calls[0]["triggerPrice"] == "77951.1"
    assert len(calls) == 1
    assert responses[-1] == {"managed_by": "strategy_runtime", "type": "trailing_stop"}


def test_bybit_rejects_native_protection_quantity_below_exchange_minimum():
    from app.services.live_trading.bybit import BybitClient

    client = BybitClient.__new__(BybitClient)
    client._normalize_qty = lambda **_kwargs: (Decimal("0"), 3)

    with pytest.raises(
        LiveTradingError,
        match="bybit_native_protection_quantity_below_minimum",
    ):
        place_native_protection_orders(client, _request(quantity=0.0001))


def test_gate_price_orders_use_reduce_only_signed_contract_size():
    from app.services.live_trading.gate import GateUsdtFuturesClient

    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client._resolve_order_size = lambda **_kwargs: ("-2", None)
    calls = []
    client._signed_request = lambda method, path, **kwargs: calls.append((path, kwargs)) or {"id": 1}

    result = place_native_protection_orders(client, _request())

    assert len(calls) == 2
    assert all(kwargs["json_body"]["initial"]["reduce_only"] is True for _, kwargs in calls)
    assert all(kwargs["json_body"]["initial"]["size"] == -2 for _, kwargs in calls)
    assert len({kwargs["json_body"]["initial"]["text"] for _, kwargs in calls}) == 2
    assert {item["_qd_protection"]["role"] for item in result} == {
        "stop_loss",
        "take_profit",
    }


def test_gate_decimal_price_orders_use_string_amount():
    from app.services.live_trading.gate import GateUsdtFuturesClient

    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client._resolve_order_size = lambda **_kwargs: (
        "-0.2",
        {"X-Gate-Size-Decimal": "1"},
    )
    calls = []
    client._signed_request = lambda method, path, **kwargs: calls.append((path, kwargs)) or {"id": 1}

    place_native_protection_orders(client, _request())

    assert len(calls) == 2
    assert all(kwargs["json_body"]["initial"]["amount"] == "-0.2" for _, kwargs in calls)
    assert all("size" not in kwargs["json_body"]["initial"] for _, kwargs in calls)


def test_gate_snaps_trigger_prices_to_contract_tick():
    from app.services.live_trading.gate import GateUsdtFuturesClient

    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client._resolve_order_size = lambda **_kwargs: ("2", None)
    client.get_contract = lambda **_kwargs: {"order_price_round": "0.1"}
    calls = []
    client._signed_request = (
        lambda method, path, **kwargs: calls.append(kwargs["json_body"])
        or {"id": 1}
    )

    place_native_protection_orders(
        client,
        _request(
            entry_price=76049.9,
            stop_loss_price=74148.6525,
            take_profit_price=77951.14749999999,
        ),
    )

    assert [body["trigger"]["price"] for body in calls] == ["74148.6", "77951.1"]


def test_gate_rejects_native_protection_quantity_below_exchange_minimum():
    from app.services.live_trading.gate import GateUsdtFuturesClient

    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client._resolve_order_size = lambda **_kwargs: ("0", None)

    with pytest.raises(
        LiveTradingError,
        match="gate_native_protection_quantity_below_minimum",
    ):
        place_native_protection_orders(client, _request(quantity=0.0001))


@pytest.mark.parametrize(
    ("pos_side", "size_str", "entry_price", "sl_price", "tp_price", "expected_rules"),
    [
        ("long", "-2", 0.0, 90.0, 120.0, {"sl": 2, "tp": 1}),
        ("short", "2", 0.0, 110.0, 80.0, {"sl": 1, "tp": 2}),
        ("long", "-2", 100.0, 105.0, 120.0, {"sl": 2, "tp": 1}),
        ("short", "2", 100.0, 95.0, 80.0, {"sl": 1, "tp": 2}),
    ],
)
def test_gate_trigger_rule_follows_side_and_role_not_entry_price(
    pos_side, size_str, entry_price, sl_price, tp_price, expected_rules
):
    from app.services.live_trading.gate import GateUsdtFuturesClient
    from app.services.quick_trade.position_activity import gate_protection_orders

    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client._resolve_order_size = lambda **_kwargs: (size_str, None)
    client.get_contract = lambda **_kwargs: {"order_price_round": "0.1"}
    sent = []

    def fake_signed_request(method, path, **kwargs):
        if method == "POST":
            sent.append(kwargs["json_body"])
            return {"id": len(sent)}
        return [
            {
                "id": index + 1,
                "initial": body["initial"],
                "trigger": body["trigger"],
            }
            for index, body in enumerate(sent)
        ]

    client._signed_request = fake_signed_request

    place_native_protection_orders(
        client,
        _request(
            pos_side=pos_side,
            entry_price=entry_price,
            stop_loss_price=sl_price,
            take_profit_price=tp_price,
        ),
    )

    roles_by_price = {sl_price: "sl", tp_price: "tp"}
    rules_by_suffix = {
        roles_by_price[float(body["trigger"]["price"])]: body["trigger"]["rule"]
        for body in sent
    }
    assert rules_by_suffix == expected_rules

    listed = gate_protection_orders(client, "BTC/USDT")
    kinds_by_price = {round(item["price"], 6): item["kind"] for item in listed["orders"]}
    assert kinds_by_price == {sl_price: "sl", tp_price: "tp"}


def test_htx_uses_margin_mode_specific_position_tpsl_endpoint():
    from app.services.live_trading.htx import HtxClient

    client = HtxClient.__new__(HtxClient)
    client._base_to_contracts = lambda **_kwargs: 3
    calls = []
    client._swap_private_request_raw = lambda method, path, **kwargs: calls.append((path, kwargs["json_body"])) or {"status": "ok"}

    result = place_native_protection_orders(client, _request(margin_mode="isolated"))

    assert len(result) == 1
    assert calls[0][0] == "/linear-swap-api/v1/swap_tpsl_order"
    assert calls[0][1]["volume"] == 3
    assert calls[0][1]["direction"] == "sell"


def test_htx_snaps_native_protection_prices_to_contract_tick():
    from app.services.live_trading.htx import HtxClient

    client = HtxClient.__new__(HtxClient)
    client.market_type = "swap"
    client._base_to_contracts = lambda **_kwargs: 3
    client.get_contract_info = lambda **_kwargs: {"price_tick": "0.1"}
    calls = []
    client._swap_private_request_raw = (
        lambda method, path, **kwargs: calls.append(kwargs["json_body"])
        or {"status": "ok"}
    )

    place_native_protection_orders(
        client,
        _request(
            entry_price=76049.9,
            stop_loss_price=74148.6525,
            take_profit_price=77951.14749999999,
        ),
    )

    assert calls[0]["sl_trigger_price"] == 74148.6
    assert calls[0]["tp_trigger_price"] == 77951.1


def test_htx_rejects_native_protection_quantity_below_exchange_minimum():
    from app.services.live_trading.htx import HtxClient

    client = HtxClient.__new__(HtxClient)
    client._base_to_contracts = lambda **_kwargs: 0

    with pytest.raises(
        LiveTradingError,
        match="htx_native_protection_quantity_below_minimum",
    ):
        place_native_protection_orders(client, _request(quantity=0.0001))


@pytest.mark.parametrize("venue,expected_count", [
    ("binance", 3), ("binance_no_broker", 3), ("bitget", 2),
    ("bitget_classic", 3), ("bybit", 2), ("gate", 3),
])
@pytest.mark.parametrize("entry_id", ["q" * 32, "q" * 100, "entry-/\u4fdd\u62a4"])
def test_cross_venue_protection_ids_survive_full_entry_identity(venue, expected_count, entry_id):
    import re
    from app.services.live_trading.binance import BinanceFuturesClient
    from app.services.live_trading.bitget import BitgetMixClient
    from app.services.live_trading.bitget_compat import BitgetCompatibleMixClient
    from app.services.live_trading.bybit import BybitClient
    from app.services.live_trading.gate import GateUsdtFuturesClient

    classes = {"binance": BinanceFuturesClient, "binance_no_broker": BinanceFuturesClient,
               "bitget": BitgetMixClient, "bybit": BybitClient, "gate": GateUsdtFuturesClient}
    if venue == "bitget_classic":
        client = BitgetCompatibleMixClient(api_key="test", secret_key="test", passphrase="test",
                                          account_mode="classic")
        routed = client._classic_client
        routed.get_account_pos_mode = lambda **_: "hedge_mode"
    else:
        client = classes[venue].__new__(classes[venue])
        routed = client
    routed._normalize_price = lambda **kw: (Decimal(str(kw["price"])), 2)
    routed._normalize_size = lambda **kw: (Decimal("0.01"), 2)
    routed._normalize_qty = lambda **kw: (Decimal("0.01"), 2)
    routed._normalize_quantity = lambda **kw: (Decimal("0.01"), 2)
    routed._resolve_order_size = lambda **kw: ("-2", None)
    routed._resolve_position_idx = lambda *args, **kw: 0
    routed.get_dual_side_position = lambda: False
    routed.broker_id = BinanceFuturesClient._BROKER_ID if venue == "binance" else ""
    if venue.startswith("binance"):
        routed._normalize_price = lambda **kw: Decimal(str(kw["price"]))
    calls = []

    def submit(method, path, **kwargs):
        assert method == "POST"
        body = kwargs.get("json_body") or kwargs.get("params")
        calls.append(body)
        return {"code": 0, "data": {"id": "trail"}, "algoId": "algo"}

    routed._signed_request = submit

    def place(identity):
        calls.clear()
        receipts = place_native_protection_orders(
            client, _request(client_order_id=identity, trailing_stop_pct=0.02),
        )
        ids = []
        for body, receipt in zip(calls, receipts):
            payload = body.get("initial", body)
            value = next((payload[key] for key in ("clientAlgoId", "clientOid", "orderLinkId", "text")
                          if key in payload), None)
            ids.append(value)
            bound = [item["value"] for item in receipt["_qd_protection"]["identifiers"]]
            if value:
                assert value in bound
        return ids

    ids = place(entry_id)
    assert len(ids) == expected_count and len(set(ids)) == expected_count
    for value in ids:
        if venue.startswith("binance"):
            assert re.fullmatch(r"[A-Za-z0-9-]{1,36}", value)
            if venue == "binance":
                assert value.startswith(f"x-{BinanceFuturesClient._BROKER_ID}")
        elif venue == "gate":
            assert re.fullmatch(r"t-[A-Za-z0-9]{1,28}", value)
        else:
            assert re.fullmatch(r"[A-Za-z0-9]{1,32}", value)
    assert place(entry_id) == ids
    assert set(place(entry_id + "next")).isdisjoint(ids)
    assert set(place("entry-one")).isdisjoint(place("entryone"))
    assert place("") == [None] * expected_count
