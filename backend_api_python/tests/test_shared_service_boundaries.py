from app.services import indicator_validation, indicator_workspace, strategy
from app.routes import strategy_services
from app.services import backtest_research
from app.services.strategy_evolution import jobs


def test_indicator_workspace_uses_domain_validation(monkeypatch):
    params = {"period": 10}
    expected = {"valid": True}
    calls = []

    def validate(code, values):
        calls.append((code, values))
        return expected

    monkeypatch.setattr(indicator_validation, "validate_indicator_code", validate)
    assert indicator_workspace.validate_indicator_code("source", params) is expected
    assert calls == [("source", params)]


def test_strategy_routes_and_services_share_one_accessor(monkeypatch):
    expected = object()
    monkeypatch.setattr(strategy, "_service", expected)
    assert strategy_services.get_strategy_service() is expected


def test_research_runner_preserves_payload_and_progress(monkeypatch):
    payload = {"researchKey": "owned-experiment", "__userId": 7}
    progress = object()
    expected = {"complete": True}
    calls = []

    def run(value, callback):
        calls.append((value, callback))
        return expected

    monkeypatch.setattr(backtest_research, "run_experiment", run)
    assert jobs.run_evolution_job(payload, progress) is expected
    assert calls == [(payload, progress)]


def test_legacy_import_paths_keep_the_domain_objects():
    from app.routes import quick_trade
    from app.services.quick_trade.order_safety import matching_position_size
    from app.services.strategy_v2 import contract, frequencies
    from app.services import trading_executor
    from app.services.strategy_runtime import timeframes
    from app.services.openapi_brokers import base, clients, tiger, webull

    assert quick_trade._matching_position_size is matching_position_size
    assert contract.FREQUENCY_SECONDS is frequencies.FREQUENCY_SECONDS
    assert trading_executor.completed_bar_token is timeframes.completed_bar_token
    for name in clients.__all__:
        canonical = next(module for module in (base, tiger, webull) if hasattr(module, name))
        assert getattr(clients, name) is getattr(canonical, name)
