import inspect
from types import SimpleNamespace

import pytest
from flask import g

from app.routes import strategy
from app.services.strategy import StrategyService
from app.services.strategy_v2 import deployment
from app.services.strategy_v2.contract import StrategyV2ContractError
from app.services.strategy_v2.deployment import StrategyDeploymentError, StrategyV2DeploymentService
from app.services.strategy_v2.service import StrategyV2BacktestService
from app.utils.public_errors import public_strategy_error


@pytest.mark.parametrize("method", ["POST", "PUT"])
@pytest.mark.parametrize("reason", [
    "strategyV2.instrumentUnavailableForAccount", "strategyV2.instrumentResolutionAmbiguous",
    "market.assetNotFound", "market.assetAmbiguous",
])
def test_save_reports_failing_member_without_writing_or_exposing_credentials(app, monkeypatch, method, reason):
    source = {"id": 8, "source_id": 9, "name": "Two assets"}
    instruments = [
        {"market": "Crypto", "symbol": symbol, "market_type": "swap"}
        for symbol in ("BTC/USDT", "ETH/USDT")
    ]
    manifest = SimpleNamespace(
        markets=("Crypto",), universe=SimpleNamespace(kind="static"),
        metadata=lambda: {"universe": {"instruments": instruments}},
    )
    monkeypatch.setattr(deployment, "inspect_strategy_v2", lambda code: SimpleNamespace(manifest=manifest))
    service = StrategyService()
    monkeypatch.setattr(strategy, "get_strategy_service", lambda: service)
    monkeypatch.setattr(service, "get_strategy", lambda *a, **kw: {"user_id": 7})
    monkeypatch.setattr(deployment, "get_script_source_service", lambda: SimpleNamespace(
        get_source=lambda *a, **kw: {**source, "id": 9}, get_latest_version=lambda *a, **kw: source,
    ))
    monkeypatch.setattr(deployment, "is_live_trading_enabled", lambda: True)
    monkeypatch.setattr(deployment, "is_trading_venue_enabled", lambda exchange: True)
    monkeypatch.setattr(StrategyV2DeploymentService, "_credential_exchange", lambda *a: "binance")
    monkeypatch.setattr(deployment, "get_db_connection", lambda: pytest.fail("unexpected deployment write"))
    checked = []

    def resolve(**kwargs):
        checked.append(kwargs["symbol"])
        if kwargs["symbol"] == "ETH/USDT":
            raise deployment.AssetResolutionError(reason)
        return {"asset_id": 1, "product_type": "crypto"}

    monkeypatch.setattr(deployment, "resolve_runtime_instrument", resolve)
    payload = {"sourceId": 9, "executionMode": "live", "credentialId": 12345, "initialCapital": 1000}
    with app.test_request_context("/", method=method, json=payload):
        g.user_id = 7
        if method == "POST":
            response, status = inspect.unwrap(strategy.create_strategy)()
        else:
            response, status = inspect.unwrap(strategy.update_strategy)(11)
    assert status == 400
    assert checked == ["BTC/USDT", "ETH/USDT"]
    assert response.get_json() == {"code": 0, "msg": reason, "data": {"deployment": {
        "exchange_id": "binance", "market_type": "swap", "symbol": "ETH/USDT",
    }}}


def test_signal_skips_live_product_and_pool_lookups(monkeypatch):
    monkeypatch.setattr(deployment, "resolve_runtime_instrument", lambda **kw: pytest.fail("product lookup"))
    service = StrategyV2DeploymentService()
    assert service._validate_manifest_products({}, "", "signal", instruments=[{"market": "Crypto"}]) == []
    assert service._resolve_live_instruments(user_id=7, manifest=None, execution_mode="signal") is None


def test_incompatible_execution_account_identifies_the_venue_only(app):
    with pytest.raises(StrategyDeploymentError) as caught:
        StrategyV2DeploymentService._validate_execution_account(("HKStock",), "alpaca", "live")
    with app.app_context():
        response, status = strategy._deployment_error(caught.value, "update")
    assert status == 400
    assert response.get_json() == {"code": 0, "msg": "strategyV2.stockCredentialRequired",
                                   "data": {"deployment": {"exchange_id": "alpaca"}}}


def test_hk_portfolio_preserves_partial_lot_warning_and_rejects_all_missing():
    def validate(symbol, market):
        if symbol != "00700.HK":
            raise ValueError("brokerAccounts.forthright.lotUnavailable")

    client = SimpleNamespace(validate_instrument=validate)
    members = [{"market": "HKStock", "symbol": s} for s in ("00700.HK", "00001.HK", "00002.HK")]
    check = StrategyV2DeploymentService._validate_broker_instruments
    assert check(client, members) == ["00001.HK", "00002.HK"]
    with pytest.raises(StrategyDeploymentError, match="lotUnavailable") as caught:
        check(client, members[1:])
    assert caught.value.context == {"exchange_id": "forthright", "symbol": "00001.HK"}


@pytest.mark.parametrize("code", [
    "strategyV2.universeNotFound", "strategyV2.universeHistoryUnavailable", "strategyV2.universeTooLarge",
])
def test_pool_error_uses_manifest_reference_only(app, monkeypatch, code):
    def fail(**kwargs):
        raise StrategyV2ContractError(code + ":private details")

    monkeypatch.setattr(StrategyV2BacktestService, "resolve_candidates", staticmethod(fail))
    manifest = SimpleNamespace(universe=SimpleNamespace(kind="pool", reference="POOL:hk_hsi"))
    with pytest.raises(StrategyDeploymentError) as caught:
        StrategyV2DeploymentService._resolve_live_instruments(
            user_id=7, manifest=manifest, execution_mode="live", exchange_id="forthright",
        )
    with app.app_context():
        response, status = strategy._deployment_error(caught.value, "create")
    assert status == 400
    assert response.get_json() == {"code": 0, "msg": code, "data": {"deployment": {
        "universe": "POOL:hk_hsi", "exchange_id": "forthright",
    }}}


@pytest.mark.parametrize(("reason", "expected"), [
    ("brokerAccounts.forthright.lotUnavailable", "brokerAccounts.forthright.lotUnavailable"),
    ("Forthright API error 429", "brokerAccounts.forthright.serviceUnavailable"),
    ("provider token=private", "brokerAccounts.snapshotConnectionFailed"),
])
def test_broker_preflight_maps_failure_on_instrument(app, reason, expected):
    def fail(symbol, market):
        raise ValueError(reason)

    with pytest.raises(StrategyDeploymentError) as caught:
        StrategyV2DeploymentService._validate_broker_instruments(
            SimpleNamespace(validate_instrument=fail), [{"symbol": "00700.HK", "market": "HKStock"}],
        )
    with app.app_context():
        response, status = strategy._deployment_error(caught.value, "update")
    assert status == 400
    assert response.get_json() == {"code": 0, "msg": expected, "data": {"deployment": {
        "symbol": "00700.HK", "exchange_id": "forthright",
    }}}


def test_untrusted_errors_never_fall_back_to_ai_generation_or_leak_provider_details(app):
    with app.app_context():
        for exc in (
            RuntimeError("provider token=private"),
            StrategyDeploymentError("brokerAccounts.forthright.lotUnavailable:private",
                                    symbol="<html>", market_type="invalid", exchange_id="secret=value",
                                    universe="POOL:token=private"),
        ):
            response, status = strategy._deployment_error(exc, "create")
            assert status == 400
            assert response.get_json() == {"code": 0, "msg": "strategyV2.saveFailed", "data": None}
            assert public_strategy_error(exc) == "strategyV2.generationInvalid"
        response, _ = strategy._deployment_error(ValueError("strategyV2.liveTradingDisabled"), "create")
        assert response.get_json()["msg"] == "strategyV2.liveTradingDisabled"
