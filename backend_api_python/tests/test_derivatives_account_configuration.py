"""Derivative account configuration safety checks."""

import pytest

from app.services.live_trading.account_configuration import (
    configure_derivatives_account,
    requires_derivatives_account_configuration,
    resolve_derivatives_margin_mode,
)
from app.services.live_trading.base import LiveTradingError
from app.services.live_trading.bybit import BybitClient
from app.services.live_trading.binance import BinanceFuturesClient
from app.services.live_trading.gate import GateUsdtFuturesClient
from app.services.live_trading.okx import OkxClient
from app.services.live_trading.bitget import BitgetMixClient
from app.services.live_trading.bitget_classic import BitgetClassicMixClient


@pytest.mark.parametrize("configured,reduce_only,expected", [(True, False, 0), (False, True, 0), (False, False, 1)])
@pytest.mark.parametrize("kind", ["market", "limit"])
def test_preconfigured_order_does_not_repeat_leverage_setup(configured, reduce_only, expected, kind):
    from app.services.live_trading.adapters import LiveOrderPhaseAdapter
    from app.services.live_trading.contracts import OrderIntent

    client = OkxClient.__new__(OkxClient)
    changes, submits = [], []
    client.set_leverage = lambda **kw: changes.append(kw)
    client.place_market_order = lambda **kw: submits.append(kw)
    client.place_limit_order = lambda **kw: submits.append(kw)
    adapter = LiveOrderPhaseAdapter(client=client, exchange_id="okx", payload={}, exchange_config={},
                                    account_configured=configured)
    intent = OrderIntent(symbol="BTC/USDT", side="buy", quantity=1, price=100,
                         market_type="swap", leverage=5, reduce_only=reduce_only, pos_side="long")
    getattr(adapter, f"place_{kind}_order")(intent)
    assert len(changes) == expected
    assert len(submits) == 1


@pytest.mark.parametrize("client_type", [BitgetMixClient, BitgetClassicMixClient])
def test_bitget_reapplies_leverage_when_returning_to_previous_setting(client_type):
    client = client_type.__new__(client_type)
    client._lev_cache = {}
    client.get_contract = lambda **kwargs: {"maxLeverage": "100"}
    applied = []

    def signed_request(method, path, *, json_body):
        applied.append(int(json_body["leverage"]))
        return {"code": "00000", "data": {"longLeverage": json_body["leverage"]}}

    client._signed_request = signed_request
    for leverage in (5, 10, 5):
        assert client.set_leverage(symbol="BTC/USDT", leverage=leverage)
    assert applied == [5, 10, 5]


def test_okx_rechecks_actual_leverage_after_previous_success():
    client = OkxClient.__new__(OkxClient)
    client._lev_cache = {}
    actual = {"leverage": 1}
    applied = []
    client._read_configured_leverage = lambda **kwargs: actual["leverage"]

    def signed_request(method, path, *, json_body):
        actual["leverage"] = int(json_body["lever"])
        applied.append(actual["leverage"])
        return {"data": [{"lever": json_body["lever"]}]}

    client._signed_request = signed_request
    for leverage in (5, 10, 5):
        assert client.set_leverage(inst_id="BTC-USDT-SWAP", lever=leverage, pos_side="net")
    actual["leverage"] = 20
    assert client.set_leverage(inst_id="BTC-USDT-SWAP", lever=5, pos_side="net")
    assert applied == [5, 10, 5, 5]


def test_okx_reads_current_leverage_without_an_extra_position_roundtrip():
    from unittest.mock import Mock
    client = OkxClient.__new__(OkxClient)
    client.get_leverage_info = Mock(return_value={"data": [
        {"instId": "BTC-USDT-SWAP", "lever": "5", "posSide": "long"},
        {"instId": "BTC-USDT-SWAP", "lever": "3", "posSide": "short"},
    ]})
    client._read_effective_leverage = Mock(return_value=2)
    assert client._read_configured_leverage(inst_id="BTC-USDT-SWAP", pos_side="short") == 3
    client._read_effective_leverage.assert_not_called()
    client.get_leverage_info.side_effect = RuntimeError("unavailable")
    assert client._read_configured_leverage(inst_id="BTC-USDT-SWAP", pos_side="short") == 2
    client._read_effective_leverage.assert_called_once()


def test_okx_spot_account_mode_is_rejected_before_leverage_change():
    client = OkxClient.__new__(OkxClient)
    leverage_calls = []
    client.get_account_config = lambda: {"acctLv": "1", "posMode": "net_mode"}
    client.set_leverage = lambda **kwargs: leverage_calls.append(kwargs) or True

    with pytest.raises(LiveTradingError, match="OKX_SWAP_ACCOUNT_MODE_REQUIRED"):
        configure_derivatives_account(
            client,
            exchange_id="okx",
            symbol="BTC/USDT",
            leverage=5,
            margin_mode="cross",
        )

    assert leverage_calls == []


def test_bybit_unchanged_leverage_is_success():
    client = BybitClient.__new__(BybitClient)
    client.category = "linear"

    def unchanged(*_args, **_kwargs):
        raise LiveTradingError("Bybit error: {'retCode': 110043, 'retMsg': 'leverage not modified'}")

    client._signed_request = unchanged

    assert client.set_leverage(symbol="BTC/USDT", leverage=1) is True


def test_bybit_unchanged_margin_mode_is_success():
    client = BybitClient.__new__(BybitClient)
    client.category = "linear"

    def unchanged(*_args, **_kwargs):
        raise LiveTradingError("Bybit error: {'retCode': 110026, 'retMsg': 'margin mode not modified'}")

    client._signed_request = unchanged

    assert client.set_margin_mode("cross") is True


def test_reduce_only_swap_close_skips_account_configuration():
    from app.services.live_trading.account_configuration import (
        requires_derivatives_account_configuration,
    )

    assert requires_derivatives_account_configuration(
        market_type="swap", reduce_only=True
    ) is False


def test_swap_open_still_requires_account_configuration():
    from app.services.live_trading.account_configuration import (
        requires_derivatives_account_configuration,
    )

    assert requires_derivatives_account_configuration(
        market_type="swap", reduce_only=False
    ) is True


def test_binance_rejects_leverage_above_api_limit_instead_of_clamping():
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client._signed_request = lambda *_args, **_kwargs: pytest.fail("request must not be sent")

    with pytest.raises(LiveTradingError, match="exceeds"):
        client.set_leverage(symbol="BTC/USDT", leverage=126)


def test_binance_rejects_effective_leverage_mismatch():
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client._signed_request = lambda *_args, **_kwargs: {"leverage": 10}

    with pytest.raises(LiveTradingError, match="applied 10x"):
        client.set_leverage(symbol="BTC/USDT", leverage=20)


def test_reduce_only_swap_skips_derivatives_configuration():
    assert requires_derivatives_account_configuration(market_type="swap", reduce_only=True) is False
    assert requires_derivatives_account_configuration(market_type="swap", reduce_only=False) is True
    assert requires_derivatives_account_configuration(market_type="spot", reduce_only=False) is False


def test_strategy_margin_mode_is_resolved_from_nested_trading_config():
    assert resolve_derivatives_margin_mode(
        payload={},
        strategy_config={"trading_config": {"margin_mode": "isolated"}},
        exchange_config={},
    ) == "isolated"


def test_binance_matching_configuration_skips_mutating_requests():
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    client.get_symbol_configuration = lambda **_kwargs: {
        "margin_mode": "cross",
        "leverage": 5,
    }
    client.set_margin_type = lambda **_kwargs: pytest.fail("margin mode must not be changed")
    client.set_leverage = lambda **_kwargs: pytest.fail("leverage must not be changed")

    result = configure_derivatives_account(
        client,
        exchange_id="binance",
        symbol="BTC/USDT",
        leverage=5,
        margin_mode="cross",
    )

    assert result["margin_mode_already_configured"] is True
    assert result["leverage_already_configured"] is True


def test_binance_margin_timeout_continues_after_configuration_readback():
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    snapshots = iter((
        {"margin_mode": "isolated", "leverage": 5},
        {"margin_mode": "cross", "leverage": 5},
    ))
    client.set_margin_type = lambda **_kwargs: (_ for _ in ()).throw(
        LiveTradingError(
            'Binance HTTP 408: {"code":-1007,"msg":"Timeout waiting for response; execution status unknown."}'
        )
    )
    leverage_calls = []
    client.set_leverage = lambda **kwargs: leverage_calls.append(kwargs) or {"leverage": 5}
    client.get_symbol_configuration = lambda **_kwargs: next(snapshots)

    result = configure_derivatives_account(
        client,
        exchange_id="binance",
        symbol="BTC/USDT",
        leverage=5,
        margin_mode="cross",
    )

    assert result["readback_after_margin_error"]["margin_mode"] == "cross"
    assert leverage_calls == [{"symbol": "BTC/USDT", "leverage": 5}]


def test_binance_margin_unknown_error_continues_after_configuration_readback():
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    snapshots = iter((
        {"margin_mode": "isolated", "leverage": 2},
        {"margin_mode": "cross", "leverage": 2},
    ))
    client.get_symbol_configuration = lambda **_kwargs: next(snapshots)
    client.set_margin_type = lambda **_kwargs: (_ for _ in ()).throw(
        LiveTradingError(
            'Binance HTTP 400: {"code":-1000,"msg":"An unknown error occurred while processing the request."}'
        )
    )
    leverage_calls = []
    client.set_leverage = lambda **kwargs: leverage_calls.append(kwargs) or {"leverage": 2}

    result = configure_derivatives_account(
        client,
        exchange_id="binance",
        symbol="DOGE/USDT",
        leverage=2,
        margin_mode="cross",
    )

    assert result["readback_after_margin_error"]["margin_mode"] == "cross"
    assert leverage_calls == [{"symbol": "DOGE/USDT", "leverage": 2}]


def test_binance_margin_timeout_fails_when_readback_differs():
    client = BinanceFuturesClient.__new__(BinanceFuturesClient)
    snapshots = iter((
        {"margin_mode": "isolated", "leverage": 5},
        {"margin_mode": "isolated", "leverage": 5},
    ))
    client.set_margin_type = lambda **_kwargs: (_ for _ in ()).throw(
        LiveTradingError("Binance HTTP 408: code=-1007 execution status unknown")
    )
    client.set_leverage = lambda **_kwargs: pytest.fail("leverage must not be changed")
    client.get_symbol_configuration = lambda **_kwargs: next(snapshots)

    with pytest.raises(LiveTradingError, match="could not be confirmed"):
        configure_derivatives_account(
            client,
            exchange_id="binance",
            symbol="BTC/USDT",
            leverage=5,
            margin_mode="cross",
        )


def test_gate_lists_dual_mode_positions_through_standard_collection_endpoint():
    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    calls = []
    positions = [
        {"contract": "BTC_USDT", "mode": "dual_long", "size": "2"},
        {"contract": "BTC_USDT", "mode": "dual_short", "size": "-1"},
    ]

    def signed(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return positions

    client._signed_request = signed

    assert client.get_positions() == positions
    assert calls == [(
        "GET",
        "/api/v4/futures/usdt/positions",
        {"extra_headers": {"X-Gate-Size-Decimal": "1"}},
    )]


def test_gate_rejects_leverage_above_dynamic_maximum():
    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client.get_contract = lambda **_kwargs: {"leverage_max": "10"}
    client._signed_request = lambda *_args, **_kwargs: pytest.fail("request must not be sent")

    with pytest.raises(LiveTradingError, match="maximum 10x"):
        client.set_leverage(contract="BTC_USDT", leverage=11, margin_mode="cross")


@pytest.mark.parametrize(
    ("position_mode", "expected_path"),
    [
        ("single", "/api/v4/futures/usdt/positions/BTC_USDT/leverage"),
        ("dual", "/api/v4/futures/usdt/dual_comp/positions/BTC_USDT/leverage"),
    ],
)
def test_gate_uses_documented_leverage_endpoint_for_position_mode(
    position_mode, expected_path
):
    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    calls = []
    client.get_position_mode = lambda: position_mode
    client.get_contract = lambda **_kwargs: {"leverage_max": "100"}
    client._signed_request = lambda method, path, **kwargs: (
        calls.append((method, path, kwargs)) or {"cross_leverage_limit": "5"}
    )

    assert client.set_leverage(
        contract="BTC_USDT", leverage=5, margin_mode="cross"
    ) is True
    assert calls == [(
        "POST",
        expected_path,
        {
            "params": {"leverage": "0", "cross_leverage_limit": "5"},
            "json_body": None,
        },
    )]


def test_gate_rejects_effective_leverage_mismatch():
    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client._position_mode_cache = (1e20, "single")
    client._position_mode_cache_ttl_sec = 30.0
    client.get_contract = lambda **_kwargs: {"leverage_max": "100"}
    client._signed_request = lambda *_args, **_kwargs: {"cross_leverage_limit": "10"}

    with pytest.raises(LiveTradingError, match="applied 10x"):
        client.set_leverage(contract="BTC_USDT", leverage=20, margin_mode="cross")


def test_gate_split_position_mode_is_rejected_before_leverage_change():
    client = GateUsdtFuturesClient.__new__(GateUsdtFuturesClient)
    client.get_position_mode = lambda: "dual_plus"
    client.set_leverage = lambda **_kwargs: pytest.fail("leverage must not be changed")

    with pytest.raises(LiveTradingError, match="dual_plus split-position"):
        configure_derivatives_account(
            client,
            exchange_id="gate",
            symbol="BTC/USDT",
            leverage=5,
            margin_mode="cross",
        )


def test_okx_hedge_mode_sets_both_leg_leverages():
    client = OkxClient.__new__(OkxClient)
    calls = []
    client.get_account_config = lambda: {
        "acctLv": "2",
        "posMode": "long_short_mode",
    }
    client.set_leverage = lambda **kwargs: calls.append(kwargs) or True

    result = configure_derivatives_account(
        client,
        exchange_id="okx",
        symbol="BTC/USDT",
        leverage=5,
        margin_mode="cross",
    )

    assert result["position_mode"] == "hedge"
    assert {call["pos_side"] for call in calls} == {"long", "short"}


def _okx_config_client(sweeps):
    client = OkxClient.__new__(OkxClient)
    client.get_account_config = lambda: {"acctLv": "2", "posMode": "net_mode"}
    client.set_leverage = lambda **kwargs: True
    client.cancel_all_algo_orders = lambda **kwargs: sweeps.append(kwargs) or 1
    return client


def test_okx_configuration_does_not_precancel_algo_orders_by_default(monkeypatch):
    monkeypatch.delenv("OKX_CANCEL_ALL_ALGO_ORDERS", raising=False)
    sweeps = []

    configure_derivatives_account(
        _okx_config_client(sweeps),
        exchange_id="okx",
        symbol="BTC/USDT",
        leverage=5,
        margin_mode="cross",
    )

    assert sweeps == []


def test_okx_configuration_precancels_algo_orders_when_opted_in(monkeypatch):
    monkeypatch.setenv("OKX_CANCEL_ALL_ALGO_ORDERS", "true")
    sweeps = []

    configure_derivatives_account(
        _okx_config_client(sweeps),
        exchange_id="okx",
        symbol="BTC/USDT",
        leverage=5,
        margin_mode="cross",
    )

    assert len(sweeps) == 1
    assert sweeps[0]["inst_id"].endswith("SWAP")
