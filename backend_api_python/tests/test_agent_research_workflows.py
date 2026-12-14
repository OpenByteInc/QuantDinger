"""Agent research parity, budget, ownership and runtime acknowledgement regressions."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.routes.agent_v1 import research, evolution, runtime, research_results, backtests, markets
from app.routes.agent_v1 import _job_submission
from app.services import factor_research_jobs
from app.utils import agent_auth


HEADERS = {"Authorization": "Bearer qd_agent_RESEARCH_TEST", "Idempotency-Key": "research-test"}
BODY = {"universeId": 9, "startDate": "2025-01-01", "endDate": "2025-12-31", "factors": [{"factorId": "momentum_20"}]}


@pytest.fixture(autouse=True)
def authorized(monkeypatch):
    token = {"id": 55, "user_id": 7, "owner_role": "user", "status": "active", "scopes": "R,W,B,T",
             "markets": "*", "instruments": "*", "paper_only": True, "rate_limit_per_min": 1000}
    agent_auth._schema_ready = True
    agent_auth._rate_state.clear()
    monkeypatch.setattr(agent_auth, "_lookup_token", lambda _: token)
    monkeypatch.setattr(agent_auth, "_touch_token_last_used", lambda *_: None)
    monkeypatch.setattr(agent_auth, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(agent_auth, "_reserve_idempotency", lambda *a, **k: ("new", {}))
    monkeypatch.setattr(agent_auth, "_complete_idempotency", lambda *a, **k: None)
    @contextmanager
    def no_replay(_):
        yield None
    monkeypatch.setattr(_job_submission, "with_idempotency", no_replay)
    monkeypatch.setattr(_job_submission, "count_active_jobs", lambda **k: 0)
    monkeypatch.setattr(research._universes, "get_universe", lambda *a: {"market": "Mixed"})
    monkeypatch.setattr(research._universes, "candidate_members", lambda *a, **k: [{"market": "USStock", "symbol": "AAPL"}])
    return token


@pytest.mark.parametrize("factors,combine,kind", [
    ([{"factorId": "momentum_20", "factorParams": {"period": 10}, "direction": -1}], False, "factor_research"),
    ([{"factorId": "momentum_20"}, {"factorId": "volatility_20", "weight": 2}], False, "factor_benchmark"),
    ([{"factorId": "momentum_20"}, {"factorId": "volatility_20", "weight": 2}], True, "factor_benchmark"),
])
def test_factor_modes_use_durable_shared_jobs(client, monkeypatch, factors, combine, kind):
    submit = Mock(return_value={"job_id": "study", "status": "queued"})
    monkeypatch.setattr(_job_submission, "submit_job", submit)
    response = client.post("/api/agent/v1/research/factor-studies", headers=HEADERS,
                           json={**BODY, "factors": factors, "combine": combine, "commission": 0, "slippage": 0})
    assert response.status_code == 202
    kwargs = submit.call_args.kwargs
    assert kwargs["kind"] == kind
    assert kwargs["user_id"] == 7 and kwargs["agent_token_id"] == 55
    assert kwargs["request_payload"]["evaluationMode"] == "full"
    assert kwargs["request_payload"]["commission"] == 0
    if kind == "factor_research":
        assert kwargs["request_payload"]["direction"] == -1
    else:
        assert kwargs["request_payload"]["factors"][1]["weight"] == 2


@pytest.mark.parametrize("changes", [
    {"endDate": "2024-01-01"}, {"commission": -1}, {"slippage": "nan"},
    {"combine": "false"}, {"groups": 1}, {"factors": [{"factorId": "momentum_20", "weight": 0}]},
    {"factors": [{"factorId": "momentum_20"}] * 2}, {"__user_id": 88},
])
def test_factor_validation_rejects_before_submission(client, monkeypatch, changes):
    submit = Mock(side_effect=AssertionError("must not queue"))
    monkeypatch.setattr(_job_submission, "submit_job", submit)
    response = client.post("/api/agent/v1/research/factor-studies", headers=HEADERS, json={**BODY, **changes})
    assert response.status_code == 400


def test_factor_scopes_allowlists_and_job_caps(client, monkeypatch, authorized):
    authorized["scopes"] = "R"
    assert client.post("/api/agent/v1/research/factor-studies", headers=HEADERS, json=BODY).status_code == 403
    authorized["scopes"] = "R,B"
    authorized["instruments"] = "MSFT"
    assert client.post("/api/agent/v1/research/factor-studies", headers=HEADERS, json=BODY).status_code == 403
    authorized["instruments"] = "*"
    monkeypatch.setattr(_job_submission, "count_active_jobs", lambda **k: 100)
    assert client.post("/api/agent/v1/research/factor-studies", headers=HEADERS, json=BODY).status_code == 429


def test_factor_runner_preserves_zero_persists_and_forwards_cancellation():
    service, repo = Mock(), Mock()
    service.benchmark_universe_factors.return_value = {"rankings": [{"factorId": "momentum_20"}],
                                                       "factorResults": [{"factorId": "momentum_20", "rankIc": .15}]}
    repo.persist_run.return_value = 91
    progress = Mock()
    result = factor_research_jobs.run_factor_benchmark_job(
        {**BODY, "__user_id": 7, "commission": 0, "slippage": 0, "minimumAbsOosIc": 0,
         "combine": True, "evaluationMode": "full"}, progress, service=service, repository=repo)
    kwargs = service.benchmark_universe_factors.call_args.kwargs
    assert kwargs["commission"] == kwargs["slippage"] == kwargs["minimum_abs_oos_ic"] == 0
    assert kwargs["on_progress"] is progress and kwargs["combine"] is True
    assert repo.persist_run.call_args.kwargs["user_id"] == 7
    assert result["rankings"][0]["runId"] == 91 and result["benchmarkId"]
    service.reset_mock()
    def cancelled(_):
        raise RuntimeError("cancelled")
    with pytest.raises(RuntimeError, match="cancelled"):
        factor_research_jobs.run_factor_benchmark_job({**BODY, "__user_id": 7}, cancelled, service=service, repository=repo)
    service.benchmark_universe_factors.assert_not_called()


def test_evolution_requires_ai_authorization_and_source_hash(client, monkeypatch):
    from app.services import script_source
    source_service = SimpleNamespace(get_source=lambda *a, **k: {"id": 1, "code": "frozen"})
    monkeypatch.setattr(evolution, "get_script_source_service", lambda: source_service)
    monkeypatch.setattr(evolution, "_validate_request", lambda body: (None, None))
    monkeypatch.setattr(evolution._service, "_parameter_rows", lambda *a: [{"name": "period", "min": 2, "max": 20, "step": 1}])
    submit = Mock(return_value={"job_id": "evo", "status": "queued"})
    monkeypatch.setattr(_job_submission, "submit_job", submit)
    body = {"sourceId": 1, "startDate": "2025-01-01", "endDate": "2025-12-31", "config": {"method": "AI", "trials": 16}}
    assert client.post("/api/agent/v1/research/evolution", headers=HEADERS, json=body).status_code == 400
    for invalid in ({"method": "ai", "trials": 16, "objective": "unknown"},
                    {"method": "random", "trials": 1, "autoPrune": "false"},
                    {"method": "random", "trials": 1, "unknown": True}):
        assert client.post("/api/agent/v1/research/evolution", headers=HEADERS,
                           json={**body, "config": invalid}).status_code == 400
    body["allowAiBilling"] = True
    response = client.post("/api/agent/v1/research/evolution", headers=HEADERS, json=body)
    assert response.status_code == 202
    payload = submit.call_args.kwargs["request_payload"]
    assert payload["config"]["method"] == "ai" and len(payload["sourceHash"]) == 64
    assert payload["commission"] == .0005
    body["sourceHash"] = "old"
    assert client.post("/api/agent/v1/research/evolution", headers=HEADERS, json=body).status_code == 409


def test_source_backtest_requires_matching_owned_version(app, monkeypatch):
    from app.services import script_source
    source_service = Mock()
    source_service.get_source.return_value = {"id": 2, "code": "current", "name": "Source"}
    source_service.get_version.return_value = {"source_id": 3, "code": "foreign"}
    monkeypatch.setattr(script_source, "get_script_source_service", lambda: source_service)
    with app.test_request_context():
        from flask import g
        g.agent_user_id = 7
        assert backtests._resolve_source({"sourceId": 2, "versionId": 4})[1][1] == 404
        source_service.get_version.return_value = {"source_id": 2, "code": "historical", "name": "Version"}
        body = {"sourceId": 2, "versionId": 4}
        source, err = backtests._resolve_source(body)
        assert err is None and body == {"code": "historical"} and source["id"] == 2
        assert source_service.get_version.call_args.args == (4, 7)


@pytest.mark.parametrize("result,http,stopped", [
    ({"success": True, "status": "stopping", "command_id": 18}, 202, False),
    ({"success": True, "status": "stopped", "command_id": 18}, 200, True),
    ({"success": False, "status": "running"}, 409, False),
])
def test_stop_requires_executor_acknowledgement(client, monkeypatch, result, http, stopped):
    import app
    service, executor = Mock(), Mock()
    service.get_strategy.return_value = {"id": 2}
    executor.stop_strategy_with_policy.return_value = result
    monkeypatch.setattr(runtime, "_strategy_service", service)
    monkeypatch.setattr(app, "get_trading_executor", lambda: executor)
    response = client.post("/api/agent/v1/strategies/2/stop", headers=HEADERS)
    assert response.status_code == http
    assert service.update_strategy_status.called is stopped
    if http < 300:
        assert response.get_json()["data"]["executor_stopped"] is stopped


def test_saved_results_are_owned_and_paginated(client, monkeypatch):
    repo = Mock()
    repo.get_run.return_value = {"id": 3, "result": {"trades": list(range(123)), "totalReturn": .4}}
    monkeypatch.setattr(research_results, "StrategyBacktestRepository", lambda: repo)
    response = client.get("/api/agent/v1/backtest/runs/3?section=trades&offset=100&limit=10", headers=HEADERS)
    assert response.get_json()["data"] == {"items": list(range(100, 110)), "total": 123, "offset": 100, "next_offset": 110}
    assert repo.get_run.call_args.kwargs == {"user_id": 7, "run_id": 3}
    repo.get_run.return_value = None
    assert client.get("/api/agent/v1/backtest/runs/3", headers=HEADERS).status_code == 404


def test_venue_identity_reaches_market_service(client, monkeypatch):
    service = Mock()
    service.get_kline.return_value = []
    monkeypatch.setattr(markets, "_kline_service", service)
    response = client.get("/api/agent/v1/klines?market=Crypto&symbol=BTC/USDT&exchange_id=okx&market_type=swap", headers=HEADERS)
    assert response.status_code == 200
    assert service.get_kline.call_args.kwargs["exchange_id"] == "okx"
    assert service.get_kline.call_args.kwargs["market_type"] == "swap"


def test_discovery_reports_safe_billing_and_actual_scopes(client, monkeypatch):
    from app.services import billing_service, ai_model_selection, ai_token_admin
    billing = SimpleNamespace(is_billing_enabled=lambda: True, get_feature_cost=lambda _: 4)
    monkeypatch.setattr(billing_service, "get_billing_service", lambda: billing)
    response = client.get("/api/agent/v1/capabilities", headers=HEADERS)
    data = response.get_json()["data"]
    assert data["billing"]["non_ai_evolution_credits"] == 0
    assert data["billing"]["backtest_credits"] == 4
    assert data["runtime"]["start_via_agent"] is True
    assert data["research"]["default_evaluation_mode"] == "full"
    monkeypatch.setattr(ai_model_selection, "available_models", lambda: (
        {"revision": 2}, {"default_model": "approved", "api_key": "fixture-secret",
         "models": [{"id": "approved", "enabled": True, "usage_verified": True, "rates": {}},
                    {"id": "disabled", "enabled": False, "rates": {}}]}))
    response = client.get("/api/agent/v1/billing/ai-models", headers=HEADERS)
    assert response.status_code == 200
    assert [m["id"] for m in response.get_json()["data"]["models"]] == ["approved"]
    assert "fixture-secret" not in response.get_data(as_text=True)
    usage = Mock(return_value={"items": []})
    monkeypatch.setattr(ai_token_admin, "usage_statement", usage)
    assert client.get("/api/agent/v1/billing/ai-usage?page=2&page_size=999", headers=HEADERS).status_code == 200
    usage.assert_called_once_with(7, page=2, page_size=100)


def test_fundamentals_and_asset_capabilities_enforce_scope(client, monkeypatch, authorized):
    from app.services import fundamental_data
    from app.services.market import assets
    from datetime import date
    service = Mock()
    service.latest_for_analysis.return_value = None
    monkeypatch.setattr(fundamental_data, "get_fundamental_data_service", lambda: service)
    response = client.get("/api/agent/v1/fundamentals?market=HKStock&symbol=0700.HK&as_of=2025-01-01", headers=HEADERS)
    assert response.status_code == 200 and response.get_json()["data"]["available"] is False
    service.latest_for_analysis.assert_called_once_with(market="HKStock", symbol="0700.HK", as_of=date(2025, 1, 1))
    assert client.get("/api/agent/v1/fundamentals?market=HKStock&symbol=0700.HK&as_of=bad", headers=HEADERS).status_code == 400
    monkeypatch.setattr(assets, "get_market_asset", lambda **_: {"market": "USStock", "symbol": "AAPL"})
    capability = Mock(return_value={"asset_id": 10})
    monkeypatch.setattr(assets, "get_asset_capabilities", capability)
    assert client.get("/api/agent/v1/assets/10/capabilities?exchange_id=alpaca", headers=HEADERS).status_code == 200
    capability.assert_called_once_with(10, exchange_id="alpaca")
    authorized["markets"] = "Crypto"
    assert client.get("/api/agent/v1/assets/10/capabilities", headers=HEADERS).status_code == 403
    assert client.get("/api/agent/v1/fundamentals?market=HKStock&symbol=0700.HK", headers=HEADERS).status_code == 403


def test_snapshot_route_checks_scope_and_uses_token_owner(client, authorized, monkeypatch):
    service = Mock(return_value={"view": "orders"})
    monkeypatch.setattr(runtime, "read_snapshot", service)
    path = "/api/agent/v1/runtime/overview"
    query = "?view=orders&source=strategy&strategy_id=3&page=2"
    authorized["scopes"] = "R"
    assert client.get(path + query, headers=HEADERS).status_code == 200
    service.assert_called_once_with(7, dict(view="orders", source="strategy", strategy_id=3, page=2))
    single = "?view=assets&scope=paper&market=Crypto&symbol=BTC%2FUSDT"
    assert client.get(path + single, headers=HEADERS).status_code == 200
    service.assert_called_with(7, dict(view="assets", scope="paper", market="Crypto", symbol="BTC/USDT"))
    service.reset_mock()
    for invalid in ("?view=assets&user_id=8", "?view=orders&view=system", "?view=runtime&page=bad",
                    "?view=assets&market=Crypto", "?view=orders&symbol=ABC", "?view=assets&symbol=*"):
        assert client.get(path + invalid, headers=HEADERS).status_code == 400
    authorized["markets"] = "Crypto"
    assert client.get(path + single, headers=HEADERS).status_code == 403
    assert client.get("/api/agent/v1/portfolio/positions?view=overview", headers=HEADERS).status_code == 403
    assert client.get(path + query, headers=HEADERS).status_code == 403
    authorized.update(markets="*", instruments="ABC")
    assert client.get(path + query, headers=HEADERS).status_code == 403
    authorized.update(instruments="*", scopes="W")
    assert client.get(path + query, headers=HEADERS).status_code == 403
    service.assert_not_called()


def test_stop_command_polling_checks_strategy_ownership(client, monkeypatch):
    import app
    service, executor = Mock(), Mock()
    monkeypatch.setattr(runtime, "_strategy_service", service)
    monkeypatch.setattr(app, "get_trading_executor", lambda: executor)
    service.get_strategy.return_value = None
    assert client.get("/api/agent/v1/strategies/2/commands/18", headers=HEADERS).status_code == 404
    executor.get_command_status.assert_not_called()
    service.get_strategy.return_value = {"id": 2}
    executor.get_command_status.return_value = {"command_status": "succeeded", "status": "stopped"}
    response = client.get("/api/agent/v1/strategies/2/commands/18", headers=HEADERS)
    assert response.get_json()["data"]["status"] == "stopped"
    executor.get_command_status.assert_called_once_with(2, 18)


def test_custom_factor_validation_and_writes_use_owner(client, monkeypatch, authorized):
    from app.services.custom_factors import analyze_custom_factor
    analysis = analyze_custom_factor("close")
    assert analysis.required_fields
    response = client.post("/api/agent/v1/research/custom-factors/validate", headers=HEADERS, json={"expression": "close"})
    assert response.status_code == 200
    assert "close" in response.get_json()["data"]["requiredFields"]
    assert client.post("/api/agent/v1/research/custom-factors/validate", headers=HEADERS, json={"expression": "__import__('os')"}).status_code == 400
    save = Mock(return_value={"id": 91, "factor_id": "custom:91"})
    archive = Mock()
    monkeypatch.setattr(research, "save_custom_factor", save)
    monkeypatch.setattr(research, "archive_custom_factor", archive)
    body = {"name": "Fixture", "expression": "close"}
    assert client.post("/api/agent/v1/research/custom-factors", headers=HEADERS, json=body).status_code == 201
    save.assert_called_once_with(7, body)
    assert client.delete("/api/agent/v1/research/custom-factors/91", headers=HEADERS).status_code == 200
    archive.assert_called_once_with(7, 91)
    authorized["scopes"] = "R"
    assert client.delete("/api/agent/v1/research/custom-factors/91", headers=HEADERS).status_code == 403
