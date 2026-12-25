"""Unit tests for HTX swap API V5 helpers and client."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.services.live_trading import htx_v5
from app.services.live_trading.base import LiveTradingError
from app.services.live_trading.htx import HtxClient


def test_v5_ok_accepts_status_and_code():
    assert htx_v5.v5_ok({"status": "ok", "data": {}})
    assert htx_v5.v5_ok({"code": 200, "data": {}})
    assert not htx_v5.v5_ok({"code": 400, "message": "fail"})


def test_normalize_balance_from_v5_data_list():
    raw = {
        "code": 200,
        "data": [
            {"currency": "USDT", "available": "42", "equity": "42"},
        ],
    }
    out = htx_v5.normalize_balance(raw)
    assert len(out["data"]) == 1
    assert out["data"][0]["margin_available"] == 42.0


def test_normalize_balance_from_v5_details():
    raw = {
        "code": 200,
        "data": {
            "equity": "1000",
            "available_margin": "800",
            "details": [
                {
                    "currency": "USDT",
                    "equity": "1000",
                    "available": "750",
                    "withdraw_available": "750",
                }
            ],
        },
    }
    out = htx_v5.normalize_balance(raw)
    assert out["status"] == "ok"
    assert len(out["data"]) == 1
    row = out["data"][0]
    assert row["margin_asset"] == "USDT"
    assert row["margin_available"] == 750.0
    assert row["margin_balance"] == 1000.0


def test_normalize_positions_list():
    raw = {
        "code": 200,
        "data": [
            {"contract_code": "BTC-USDT", "volume": 10, "direction": "buy"},
        ],
    }
    out = htx_v5.normalize_positions(raw)
    assert len(out["data"]) == 1
    assert out["data"][0]["contract_code"] == "BTC-USDT"
    assert out["data"][0]["volume"] == 10


def test_normalize_order_place():
    raw = {"status": "ok", "data": {"order_id": "12345", "order_id_str": "12345"}}
    out = htx_v5.normalize_order_place(raw)
    assert out["data"]["order_id_str"] == "12345"


def test_swap_balance_uses_v5_only():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    v5_raw = {
        "code": 200,
        "data": {
            "details": [{"currency": "USDT", "available": "100", "equity": "100"}],
        },
    }
    with patch.object(c, "_swap_v5_request", return_value=v5_raw) as mock_v5:
        out = c.get_balance()
    mock_v5.assert_called_once_with("GET", "/v5/account/balance")
    assert out["data"][0]["margin_available"] == 100.0


def test_map_v1_order_price_type_to_v5_type():
    assert htx_v5.map_v1_order_price_type_to_v5_type("opponent") == "market"
    assert htx_v5.map_v1_order_price_type_to_v5_type("limit", has_limit_price=True) == "limit"
    assert htx_v5.map_v1_order_price_type_to_v5_type("ioc") == "ioc"


def test_parse_position_mode_hedged():
    assert htx_v5.parse_position_mode_hedged({"position_mode": "dual_side"}) is True
    assert htx_v5.parse_position_mode_hedged({"position_mode": "single_side"}) is False


def test_build_v1_cross_order_body_market():
    body = htx_v5.build_v1_cross_order_body(
        contract_code="DOGE-USDT",
        volume=2,
        side="buy",
        lever_rate=5,
        order_price_type="opponent",
        hedge_mode=False,
    )
    assert body.get("direction") == "buy"
    assert body.get("order_price_type") == "opponent"
    assert body.get("offset") == "both"
    assert "position_mode" not in body
    assert "side" not in body


def test_build_swap_order_body_one_way_uses_position_side_both():
    body = htx_v5.build_swap_order_body(
        contract_code="DOGE-USDT",
        volume=1,
        side="buy",
        order_price_type="opponent",
        position_side="both",
    )
    assert body.get("position_side") == "both"
    assert "offset" not in body
    assert "trade_type" not in body
    assert "lever_rate" not in body
    assert "position_mode" not in body
    assert "reduce_only" not in body


def test_build_swap_order_body_one_way_close_uses_reduce_only():
    body = htx_v5.build_swap_order_body(
        contract_code="DOGE-USDT",
        volume=1,
        side="sell",
        order_price_type="opponent",
        reduce_only=True,
        position_side="both",
    )
    assert body.get("reduce_only") == 1
    assert body.get("position_side") == "both"


def test_build_swap_order_body_hedge_uses_position_side_long():
    body = htx_v5.build_swap_order_body(
        contract_code="DOGE-USDT",
        volume=1,
        side="buy",
        order_price_type="opponent",
        position_side="long",
    )
    assert body.get("position_side") == "long"
    assert "offset" not in body
    assert "trade_type" not in body
    assert "lever_rate" not in body


def test_resolve_v5_position_side():
    # dual_side, infer from side/reduce_only
    assert htx_v5.resolve_v5_position_side(
        side="buy", reduce_only=False, hedge_mode=True
    ) == "long"
    assert htx_v5.resolve_v5_position_side(
        side="sell", reduce_only=False, hedge_mode=True
    ) == "short"
    assert htx_v5.resolve_v5_position_side(
        side="sell", reduce_only=True, hedge_mode=True
    ) == "long"
    assert htx_v5.resolve_v5_position_side(
        side="buy", reduce_only=True, hedge_mode=True
    ) == "short"
    # explicit pos_side wins
    assert htx_v5.resolve_v5_position_side(
        side="buy", reduce_only=False, hedge_mode=True, pos_side="short"
    ) == "short"
    # one-way always both
    assert htx_v5.resolve_v5_position_side(
        side="buy", reduce_only=False, hedge_mode=False
    ) == "both"


def test_swap_order_body_variants_uses_position_side():
    variants = htx_v5.swap_order_body_variants(
        contract_code="DOGE-USDT",
        volume=1,
        side="buy",
        order_price_type="opponent",
        preferred_hedge=True,
    )
    assert all("offset" not in v and "trade_type" not in v for v in variants)
    assert any(v.get("position_side") == "long" for v in variants)
    assert any(v.get("position_side") == "both" for v in variants)
    assert all(v.get("type") == "market" for v in variants)
    hedge_only = htx_v5.swap_order_body_variants(
        contract_code="DOGE-USDT",
        volume=1,
        side="sell",
        order_price_type="opponent",
        reduce_only=True,
        hedge_only=True,
    )
    assert hedge_only[0].get("position_side") == "long"
    assert hedge_only[0].get("reduce_only") == 1


def test_is_multi_asset_v1_unavailable():
    assert htx_v5.is_multi_asset_v1_unavailable(
        "The Multi-Assets Collateral mode is temporarily unavailable."
    )


def test_place_swap_order_v1():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    body = htx_v5.build_v1_cross_order_body(
        contract_code="BTC-USDT",
        volume=1,
        side="buy",
        lever_rate=5,
        order_price_type="opponent",
    )
    v1_resp = {"status": "ok", "data": {"order_id_str": "888"}}
    with patch.object(c, "_swap_private_request_raw", return_value=v1_resp) as mock_v1:
        res = c._place_swap_order_v1(body)
    assert res.exchange_order_id == "888"
    sent = mock_v1.call_args.kwargs.get("json_body") or mock_v1.call_args[1].get("json_body")
    assert sent.get("direction") == "buy"
    assert sent.get("order_price_type") == "opponent"


def test_place_swap_order_v5_only():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    body = htx_v5.build_swap_order_body(
        contract_code="BTC-USDT",
        volume=1,
        side="buy",
        order_price_type="opponent",
        position_side="long",
    )
    assert body.get("side") == "buy"
    assert body.get("type") == "market"
    assert body.get("position_side") == "long"
    assert "direction" not in body
    assert "order_price_type" not in body
    assert "offset" not in body
    assert "lever_rate" not in body
    v5_resp = {"status": "ok", "data": {"order_id_str": "999"}}
    with patch.object(c, "_swap_v5_request", return_value=v5_resp) as mock_v5:
        res = c._place_swap_order(body)
    assert res.exchange_order_id == "999"
    sent = mock_v5.call_args.kwargs.get("json_body") or mock_v5.call_args[1].get("json_body")
    assert sent.get("side") == "buy"
    assert sent.get("type") == "market"


def test_htx_swap_market_order_uses_mode_fallback():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    with patch.object(c, "get_swap_hedge_mode", return_value=False):
        with patch.object(c, "_base_to_contracts", return_value=2):
            with patch.object(c, "_place_swap_order_with_mode_fallback") as mock_place:
                mock_place.return_value = type("R", (), {"exchange_order_id": "1"})()
                c.place_market_order(symbol="DOGE/USDT", side="buy", qty=100.0)
    mock_place.assert_called_once()


def test_htx_swap_limit_order_snaps_price_to_contract_tick():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    result = type("R", (), {"exchange_order_id": "1"})()
    with (
        patch.object(
            c,
            "get_contract_info",
            return_value={"price_tick": "0.1", "contract_size": "0.001"},
        ),
        patch.object(c, "_base_to_contracts", return_value=2),
        patch.object(c, "get_swap_hedge_mode", return_value=False),
        patch.object(
            c,
            "_place_swap_order_with_mode_fallback",
            return_value=result,
        ) as mock_place,
    ):
        c.place_limit_order(
            symbol="BTC/USDT",
            side="buy",
            size=0.01,
            price=77951.14749999999,
        )

    assert mock_place.call_args.kwargs["body"]["price"] == 77951.1


def test_htx_position_mode_probe_failure_stays_unknown():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    with patch.object(c, "_swap_v5_request", side_effect=RuntimeError("v5 unavailable")):
        with patch.object(
            c,
            "_swap_private_request_raw",
            side_effect=RuntimeError("v1 unavailable"),
        ):
            assert c.detect_swap_hedge_mode(symbol="DOGE/USDT") is None
            assert c.get_swap_hedge_mode(symbol="DOGE/USDT") is False


@pytest.mark.parametrize(
    "error",
    [
        "HTX swap HTTP 503: service unavailable",
        "HTX swap HTTP 429: too many requests",
        "HTX swap error: service is restarting",
    ],
)
def test_htx_v1_transient_submit_error_does_not_use_internal_fallback(error):
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    body = {
        "contract_code": "BTC-USDT",
        "volume": 1,
        "side": "buy",
        "lever_rate": 1,
        "order_price_type": "opponent",
        "client_order_id": 123,
    }
    with (
        patch.object(c, "_fetch_v5_asset_mode", return_value=0),
        patch.object(c, "get_swap_hedge_mode", return_value=False),
        patch.object(
            c,
            "_place_swap_order_v1",
            side_effect=LiveTradingError(error),
        ) as mock_v1,
        patch.object(c, "_place_swap_order") as mock_v5,
        pytest.raises(LiveTradingError, match="HTX"),
    ):
        c._place_swap_order_with_mode_fallback(
            symbol="BTC/USDT",
            contract_code="BTC-USDT",
            body=body,
            pos_side="long",
        )

    mock_v1.assert_called_once()
    mock_v5.assert_not_called()


def test_is_single_asset_mode_unavailable():
    assert htx_v5.is_single_asset_mode_unavailable(
        "The Single-Asset Collateral mode is temporarily unavailable."
    )
    assert not htx_v5.is_single_asset_mode_unavailable("insufficient margin")


@pytest.mark.parametrize("symbol", ["", "BTC/USDT"])
@pytest.mark.parametrize("reason", ["service unavailable", "The Single-Asset Collateral mode is temporarily unavailable."])
def test_failed_swap_position_read_never_sends_a_trade_or_switches_collateral(symbol, reason):
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    with (
        patch.object(c, "_swap_private_request_raw", return_value={"code": 400, "message": reason}) as send,
        patch.object(c, "_try_upgrade_to_multi_asset_mode", return_value=True) as upgrade,
        pytest.raises(LiveTradingError),
    ):
        c.get_positions(symbol=symbol)
    send.assert_called_once_with(
        "GET", "/v5/trade/position/opens", params={"contract_code": "BTC-USDT"} if symbol else None, json_body=None,
    )
    upgrade.assert_not_called()


@pytest.mark.parametrize("data", [None, {}, [{"order_id": "1"}], [{"contract_code": "BTC-USDT", "volume": "NaN"}]])
def test_swap_unknown_positions_are_not_flat(data):
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    with patch.object(c, "_swap_private_request_raw", return_value={"code": 200, "data": data}) as send:
        with pytest.raises(LiveTradingError):
            c.get_positions()
        send.assert_called_once()
    assert htx_v5.normalize_positions({"code": 200, "data": []})["data"] == []


def test_v5_balance_never_switches_collateral():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    fail_raw = {"code": 400, "message": "The Single-Asset Collateral mode is temporarily unavailable."}
    with (
        patch.object(c, "_swap_private_request_raw", return_value=fail_raw) as send,
        patch.object(c, "_try_upgrade_to_multi_asset_mode", return_value=True) as upgrade,
        pytest.raises(LiveTradingError),
    ):
        c.get_balance()
    send.assert_called_once()
    upgrade.assert_not_called()


def test_v5_order_retries_after_opted_in_mode_switch():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    fail_raw = {"code": 400, "message": "The Single-Asset Collateral mode is temporarily unavailable."}
    ok_raw = {"code": 200, "data": {"order_id": "123"}}
    with patch.object(c, "_swap_private_request_raw", side_effect=[fail_raw, ok_raw]) as send:
        with patch.object(c, "_try_upgrade_to_multi_asset_mode", return_value=True) as upgrade:
            result = c._place_swap_order({"contract_code": "BTC-USDT", "volume": 2, "side": "buy", "type": "market"})
    assert result.exchange_order_id == "123"
    upgrade.assert_called_once()
    assert send.call_count == 2 and send.call_args_list[0] == send.call_args_list[1]


def test_v5_close_wire_types_preserve_reduce_only_and_exact_id():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    body = htx_v5.build_swap_order_body(
        contract_code="BTC-USDT", volume=2, side="sell", price=1e-7, order_price_type="limit",
        client_order_id=123456789123456789, reduce_only=True, position_side="long",
    )
    with patch.object(c, "_swap_private_request_raw", return_value={"code": 200, "data": {"order_id": "123"}}) as send:
        c._place_swap_order(body)
    sent = send.call_args.kwargs["json_body"]
    assert (sent["volume"], sent["price"], sent["client_order_id"]) == ("2", "0.0000001", "123456789123456789")
    assert (sent["side"], sent["position_side"], sent["reduce_only"]) == ("sell", "long", 1)
    assert body["volume"] == 2


def test_v5_order_query_failure_never_uses_unfiltered_match_history():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    with patch.object(c, "_swap_v5_request", side_effect=LiveTradingError("not found")) as send:
        with pytest.raises(LiveTradingError):
            c.get_order(symbol="BTC/USDT", client_order_id="123")
        with pytest.raises(LiveTradingError, match="require order_id"):
            c.get_order_match_results(symbol="BTC/USDT", client_order_id="123")
        send.assert_called_once_with(
            "GET", "/v5/trade/order", params={"contract_code": "BTC-USDT", "client_order_id": "123"},
        )


def test_v5_rejects_another_orders_status_or_fills():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    response = {"code": 200, "data": [{"id": "123", "order_id": "456", "trade_volume": 3}]}
    with patch.object(c, "_swap_v5_request", return_value=response):
        for read in (c.get_order, c.get_order_match_results):
            with pytest.raises(LiveTradingError, match="order_id mismatch"):
                read(symbol="BTC/USDT", order_id="123")


def test_v5_conflicting_position_mode_rejections_do_not_loop():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    errors = [LiveTradingError("hedge mode currently"), LiveTradingError("one-way mode currently")]
    with (
        patch.object(c, "_fetch_v5_asset_mode", return_value=1),
        patch.object(c, "get_swap_hedge_mode", return_value=False),
        patch.object(c, "_place_swap_order", side_effect=errors) as send,
        pytest.raises(LiveTradingError, match="one-way mode currently"),
    ):
        c._place_swap_order_with_mode_fallback(
            symbol="BTC/USDT", contract_code="BTC-USDT",
            body={"volume": 1, "side": "sell", "reduce_only": 1}, pos_side="long",
        )
    assert [call.args[0]["position_side"] for call in send.call_args_list] == ["both", "long"]
    assert all(call.args[0]["reduce_only"] == 1 for call in send.call_args_list)


def test_cancel_order_swap_v5():
    c = HtxClient(api_key="k", secret_key="s", market_type="swap")
    with patch.object(c, "_swap_v5_request", return_value={"code": 200}) as mock_v5:
        c.cancel_order(symbol="BTC/USDT", order_id="123")
    mock_v5.assert_called_once()
    assert mock_v5.call_args[0][1] == "/v5/trade/cancel_order"
