"""Read endpoints and stale UI snapshots must not mutate trading state."""

import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask, g

from app.routes import quick_trade
from app.services.quick_trade import account_warmup
from app.services.quick_trade.order_safety import verify_full_market_close
from app.utils import request_guard


@pytest.mark.parametrize("venue", ["binance", "okx", "bybit", "bitget", "gate", "htx"])
def test_balance_refresh_never_configures_leverage_or_margin(monkeypatch, venue):
    configure = Mock(side_effect=AssertionError("GET must not change settings"))
    monkeypatch.setattr(account_warmup, "configure_derivatives_account", configure)
    monkeypatch.setattr(account_warmup, "warm_websocket_order_client", Mock())
    client = SimpleNamespace(prepare_ws_order_entry=Mock(), get_balance=Mock(return_value={
        "data": [{"details": [{"ccy": "USDT", "availBal": "100", "cashBal": "200", "availEq": "100", "eq": "200"}]}],
    }))
    warmup = Mock()
    monkeypatch.setattr(quick_trade, "schedule_order_warmup", warmup)
    hint = Mock(return_value="quickTrade.errorHints.symbolUnavailable")
    monkeypatch.setattr(quick_trade, "entry_hint", hint)
    config = {"exchange_id": venue}
    monkeypatch.setattr(quick_trade, "build_exchange_config", lambda *a, **k: config)
    monkeypatch.setattr(quick_trade, "_build_product_aware_config", lambda *a, **k: (config, {}))
    monkeypatch.setattr(quick_trade, "create_exchange_client", lambda *a, **k: client)
    monkeypatch.setattr(quick_trade, "fetch_balance_raw", lambda *a, **k: {"available": 100, "total": 200})
    app = Flask(__name__)
    for leverage, mode in [(50, "cross"), (100, "isolated"), (50, "cross")]:
        with app.test_request_context(f"/?credential_id=9&symbol=BTC/USDT&market_type=swap&refresh=1&leverage={leverage}&margin_mode={mode}"):
            g.user_id = 101
            response = inspect.unwrap(quick_trade.get_balance)()
            assert response.json["data"]["available"] == 100
            assert response.json["data"]["entry_error_hint"] == hint.return_value
            assert not response.json["data"].get("error")
    assert hint.call_count == 3
    hint.assert_called_with(client, config, "BTC/USDT", "swap")
    configure.assert_not_called()
    assert warmup.call_count == 3
    client.prepare_ws_order_entry.assert_not_called()
    if venue == "okx":
        assert client.get_balance.call_count == 3


def test_order_configuration_rechecks_after_switching_back(monkeypatch):
    configure = Mock(return_value={})
    monkeypatch.setattr(account_warmup, "configure_derivatives_account", configure)
    client = object()
    for leverage in [50, 100, 50]:
        account_warmup.configure_quick_trade_derivatives(
            client, user_id=101, credential_id=9, exchange_id="binance",
            symbol="BTC/USDT", leverage=leverage, margin_mode="cross",
        )
    assert [call.kwargs["leverage"] for call in configure.call_args_list] == [50, 100, 50]
    configure.side_effect = RuntimeError("configuration failed")
    with pytest.raises(RuntimeError, match="configuration failed"):
        account_warmup.configure_quick_trade_derivatives(
            client, user_id=101, credential_id=9, exchange_id="binance",
            symbol="BTC/USDT", leverage=50, margin_mode="cross",
        )


@pytest.mark.parametrize("snapshot", [[], [{"symbol": "BTC/USDT", "size": 1, "side": "long"}], RuntimeError("rate limited")])
def test_stale_short_close_does_not_submit_without_fresh_matching_position(monkeypatch, snapshot):
    from app.services.live_trading import execution

    monkeypatch.setattr(quick_trade, "_build_product_aware_config", lambda *a, **k: ({"exchange_id": "binance"}, {}))
    monkeypatch.setattr(quick_trade, "create_exchange_client", lambda *a, **k: object())
    fetch = Mock(side_effect=snapshot) if isinstance(snapshot, Exception) else Mock(return_value=snapshot)
    monkeypatch.setattr(quick_trade, "_fetch_exchange_positions_raw", fetch)
    submit = Mock(side_effect=AssertionError("must not submit stale quantity"))
    monkeypatch.setattr(execution, "place_order_from_signal", submit)
    with Flask(__name__).test_request_context():
        g.user_id = 101
        response, status = inspect.unwrap(quick_trade.close_position)({
            "credential_id": 9, "symbol": "BTC/USDT", "market_type": "swap",
            "size": .0121, "position_side": "short", "close_scope": "full",
        })
    assert response.json["code"] == 0
    assert status >= 400
    fetch.assert_called_once()
    submit.assert_not_called()


@pytest.mark.parametrize("filled,status,expected", [(1, "filled", 0), (.4, "cancelled", .6), (.4, "partially_filled", 0)])
def test_close_retry_never_exceeds_unfilled_authorized_quantity(filled, status, expected):
    result = verify_full_market_close(
        client=object(), exchange_config={}, symbol="BTC/USDT", market_type="swap",
        position_side="short", requested=1, filled=filled, status=status,
        fetch_positions=lambda *a, **k: [{"symbol": "BTCUSDT", "side": "short", "size": 2}],
        parse_positions=lambda raw: raw,
    )
    assert result["retry_close_size"] == pytest.approx(expected)
    assert result["close_complete"] is False


@pytest.mark.parametrize("allow_stale", [True, False])
def test_request_guard_does_not_disguise_failed_position_refresh(monkeypatch, allow_stale):
    cached_positions = [{"size": .0121}]
    cache = Mock()
    cache.get.side_effect = lambda key: cached_positions if key.startswith("guard:stale:") else None
    monkeypatch.setattr(request_guard, "_cache", cache)
    compute = Mock(side_effect=RuntimeError("rate limited"))
    if allow_stale:
        assert request_guard.guarded_cached("position-safety", compute, ttl_sec=2) == cached_positions
    else:
        with pytest.raises(RuntimeError, match="rate limited"):
            request_guard.guarded_cached("position-safety", compute, ttl_sec=2, allow_stale=False)


def test_position_route_surfaces_rate_limit_instead_of_successful_stale_snapshot(monkeypatch):
    monkeypatch.setattr(quick_trade, "_build_product_aware_config", lambda *a, **k: ({"exchange_id": "binance"}, {}))
    monkeypatch.setattr(quick_trade, "create_exchange_client", lambda *a, **k: object())
    monkeypatch.setattr(quick_trade, "_fetch_exchange_positions_raw", Mock(side_effect=RuntimeError("rate limited")))
    cache = Mock()
    cache.get.side_effect = lambda key: [{"size": .0121}] if key.startswith("guard:stale:") else None
    monkeypatch.setattr(request_guard, "_cache", cache)
    with Flask(__name__).test_request_context("/?credential_id=9&symbol=BTC/USDT&market_type=swap"):
        g.user_id = 101
        response, status = inspect.unwrap(quick_trade.get_position)()
    assert response.json["code"] == 0
    assert status >= 400


@pytest.mark.parametrize("contracts,side", [(-20, "short"), (20, "long")])
def test_okx_quick_trade_converts_contracts_to_base_before_close(monkeypatch, contracts, side):
    from app.services.live_trading.okx import OkxClient

    client = object.__new__(OkxClient)
    monkeypatch.setattr(client, "get_positions", lambda **kw: {"data": [{
        "instId": "BTC-USDT-SWAP", "posSide": "net", "pos": str(contracts), "mgnMode": "isolated",
    }]})
    monkeypatch.setattr(client, "get_instrument", lambda **kw: {"ctVal": ".01", "ctMult": "1", "ctValCcy": "BTC"})
    raw = quick_trade._fetch_exchange_positions_raw(client, {}, symbol="BTC/USDT", market_type="swap")
    position = quick_trade._parse_positions(raw, strict=True)[0]
    assert position["size"] == pytest.approx(.2)
    assert position["side"] == side
    assert position["margin_mode"] == "isolated"
    monkeypatch.setattr(client, "get_instrument", lambda **kw: {})
    with pytest.raises(Exception, match="fillContractMetadataUnavailable"):
        quick_trade._fetch_exchange_positions_raw(client, {}, symbol="BTC/USDT", market_type="swap")


@pytest.mark.parametrize("direction,side", [("sell", "short"), ("buy", "long")])
def test_htx_quick_trade_preserves_converted_base_quantity(monkeypatch, direction, side):
    from app.services.live_trading.htx import HtxClient

    client = object.__new__(HtxClient)
    monkeypatch.setattr(client, "get_positions", lambda **kw: {"data": [{
        "contract_code": "BTC-USDT", "volume": 20, "direction": direction,
    }]})
    monkeypatch.setattr(client, "get_contract_info", lambda **kw: {"contract_size": .001})
    raw = quick_trade._fetch_exchange_positions_raw(client, {}, symbol="BTC/USDT", market_type="swap")
    position = quick_trade._parse_positions(raw, strict=True)[0]
    assert position["size"] == pytest.approx(.02)
    assert position["side"] == side


def test_strict_position_parse_never_reports_flat_after_a_parsing_failure():
    raw = [{"symbol": "BTCUSDT", "size": 1, "entry_price": "invalid"}]
    with pytest.raises(ValueError):
        quick_trade._parse_positions(raw, strict=True)


@pytest.mark.parametrize("quantity", ["invalid", "NaN", "Infinity", float("nan"), True])
def test_strict_position_parse_rejects_invalid_quantities(quantity):
    with pytest.raises((ValueError, TypeError)):
        quick_trade._parse_positions([{"symbol": "BTCUSDT", "size": quantity}], strict=True)
