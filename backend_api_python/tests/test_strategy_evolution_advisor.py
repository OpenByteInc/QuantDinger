from datetime import datetime
import json

import pytest

from app.services.strategy_evolution import EvolutionConfig, SearchParameter, StrategyEvolutionEngine, StrategyEvolutionService
from app.services.strategy_evolution.advisor import EvolutionAdvisor, validated_candidates
from app.services.strategy_evolution.constraints import discover_parameter_constraints
from app.services.strategy_evolution import service as service_module
from tests.test_strategy_evolution import _evaluator, _parameters


class FakeLLM:
    def __init__(self, response, configured=True):
        self.response = response
        self.configured = configured
        self.requests = []

    def is_configured(self):
        return self.configured

    def get_code_generation_model(self):
        return "test-model"

    def call_llm_api(self, **kwargs):
        self.requests.append(kwargs)
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.mark.parametrize("mode", ["full", "segmented"])
def test_eight_parameter_ai_search_respects_budget_domains_and_constraints(mode):
    parameters = [
        SearchParameter("fast", "integer", 2, 30, 1, default=12),
        SearchParameter("slow", "integer", 10, 80, 1, default=48),
        SearchParameter("multiplier", "number", 0.5, 5, 0.25, default=3),
        SearchParameter("threshold", "number", -1, 1, 0.1, default=0),
        SearchParameter("allocation", "percent", 0.1, 0.9, 0.1, default=0.5),
        SearchParameter("cooldown", "integer", 0, 10, 1, default=2),
        SearchParameter("lookback", "integer", 10, 50, 5, default=20),
        SearchParameter("weight", "number", choices=(0.1, 0.3, 0.8), default=0.3),
    ]
    constraints = discover_parameter_constraints("def f():\n    if fast >= slow:\n        return", {item.name for item in parameters})
    valid = dict(fast=9, slow=42, multiplier=2.25, threshold=0.2, allocation=0.6, cooldown=3, lookback=25, weight=0.8)
    llm = FakeLLM(json.dumps({"candidates": [
        {**valid, "fast": 25, "slow": 10}, {**valid, "multiplier": 2.13},
        {key: value for key, value in valid.items() if key != "weight"}, valid,
    ]}))
    evaluated = []

    def evaluate(params, start, end, commission, slippage):
        assert len(params) == 8
        assert validated_candidates([params], parameters, constraints) == [params]
        evaluated.append(dict(params))
        return _evaluator(params, start, end, commission, slippage)

    result = StrategyEvolutionEngine(evaluate).run(
        parameters=parameters,
        config=EvolutionConfig.from_payload({"evaluationMode": mode, "method": "ai", "trials": 16, "monteCarloPaths": 100}),
        start_date=datetime(2024, 1, 1), end_date=datetime(2025, 12, 31), commission=0.001, slippage=0.001,
        constraints=constraints, advisor=EvolutionAdvisor(user_id=7, code="strategy", evaluation_mode=mode, llm=llm),
    )
    assert len(result["trials"]) == 16
    assert len({repr(sorted(row["params"].items())) for row in result["trials"]}) == 16
    assert valid in evaluated
    assert len(llm.requests) == 2
    for request in llm.requests:
        evidence = json.loads(request["messages"][1]["content"])
        assert len(evidence["domains"]) == 8
        assert evidence["constraints"]
        assert evidence["remainingBudget"] in (16, 8)
    assert all(row["status"] == "ready" for row in result["advice"])


def test_full_period_advisor_uses_backtest_evidence_without_out_of_sample_claims():
    llm = FakeLLM(json.dumps({"rationale": "Compare horizons", "candidates": [{"fast": 9, "slow": 42}]}))
    result = StrategyEvolutionEngine(_evaluator).run(
        parameters=_parameters(), config=EvolutionConfig.from_payload({"method": "ai", "trials": 16, "monteCarloPaths": 100}),
        start_date=datetime(2024, 1, 1), end_date=datetime(2025, 12, 31), commission=0.001, slippage=0.001,
        advisor=EvolutionAdvisor(user_id=7, code="strategy", evaluation_mode="full", llm=llm),
    )
    assert len(llm.requests) == 2
    assert result["evaluationMode"] == "full"
    for request in llm.requests:
        evidence = json.loads(request["messages"][1]["content"])
        assert evidence["evaluationMode"] == "full"
        assert "trainingObservations" not in evidence
        assert evidence["backtestObservations"]
        for row in evidence["backtestObservations"]:
            assert set(row) == {"params", "searchScore", "backtest"}
            assert "return" in row["backtest"]
            assert "oosReturn" not in row["backtest"]
        assert "no independent validation" in request["messages"][0]["content"].lower()


def test_ai_proposals_reject_unknown_fields_bounds_nan_steps_types_and_constraints():
    parameters = _parameters()
    constraints = discover_parameter_constraints("def f():\n    if fast >= slow:\n        return", {"fast", "slow"})
    rows = [
        {"fast": 12, "slow": 48}, {"fast": 12, "slow": 48},
        {"fast": 12, "slow": 48, "code": "unsafe"}, {"fast": 19, "slow": 48},
        {"fast": float("nan"), "slow": 48}, {"fast": True, "slow": 48},
        {"fast": 11, "slow": 48}, {"fast": "12", "slow": 48}, {"fast": 12},
    ]
    assert validated_candidates(rows, parameters, constraints) == [{"fast": 12, "slow": 48}]
    broad = [SearchParameter("fast", "integer", 1, 60, 1), SearchParameter("slow", "integer", 1, 60, 1)]
    assert validated_candidates([{"fast": 50, "slow": 20}], broad, constraints) == []
    choices = [SearchParameter("mode", "enum", choices=(0, 1))]
    assert validated_candidates([{"mode": True}, {"mode": "1"}, {"mode": 1}], choices) == [{"mode": 1}]


@pytest.mark.parametrize("response,key", [("bad json", "evolutionAi.invalid"), ('{"candidates": []}', "evolutionAi.invalid"), (RuntimeError("private API detail"), "evolutionAi.unavailable")])
def test_failed_ai_proposals_have_safe_visible_fallback(response, key):
    llm = FakeLLM(response)
    advisor = EvolutionAdvisor(user_id=7, code="code", llm=llm)
    result = advisor.propose(parameters=_parameters(), constraints=(), observations=[], budget=16)
    assert result == {"status": "unavailable", "messageKey": key, "candidates": []}
    assert len(llm.requests) == 1
    assert llm.requests[0]["timeout_seconds"] == 60
    assert llm.requests[0]["use_fallback"] is False


def test_ai_research_is_bounded_training_only_and_preserves_baseline():
    llm = FakeLLM(json.dumps({"rationale": "Compare horizons", "candidates": [{"fast": 9, "slow": 42}], "risks": "Uncertain"}))
    progress = []
    result = StrategyEvolutionEngine(_evaluator).run(
        parameters=_parameters(), config=EvolutionConfig.from_payload({"evaluationMode": "segmented", "method": "ai", "trials": 16, "monteCarloPaths": 100}),
        start_date=datetime(2024, 1, 1), end_date=datetime(2025, 12, 31), commission=0.001, slippage=0.001,
        advisor=EvolutionAdvisor(user_id=7, code="strategy", locale="zh-CN", goal="Reduce risk", llm=llm), on_progress=progress.append,
    )
    assert len(llm.requests) == 2
    initial = json.loads(llm.requests[0]["messages"][1]["content"])
    assert len(initial["trainingObservations"]) == 1
    for request in llm.requests:
        evidence = json.loads(request["messages"][1]["content"])
        assert evidence["locale"] == "zh-CN"
        for row in evidence["trainingObservations"]:
            assert set(row) == {"params", "trainingScore", "training"}
            assert "oosReturn" not in row["training"]
            assert "blindReturn" not in row["training"]
    assert len(result["trials"]) == 16
    assert len({repr(sorted(row["params"].items())) for row in result["trials"]}) == 16
    assert result["baseline"]["params"] == {"fast": 12, "slow": 48}
    assert result["comparison"]["improved"] is False
    assert result["selection"]["recommended"] is False
    assert result["selection"]["blindUsedForSelection"] is False
    assert result["comparisonCurves"][0]["number"] == 0
    expected_curves = [0] + [row["number"] for row in result["trials"] if not row["pruned"]]
    assert [row["number"] for row in result["comparisonCurves"]] == expected_curves
    assert [row["number"] for row in progress[-1]["comparisonCurves"]] == expected_curves
    assert any(row.get("candidates") for row in progress)
    assert all("trainingReturns" not in row for row in result["trials"])
    assert result["validation"]["pbo"]["basis"] == "fourTrainingReturnBlocks"


def test_quality_score_cannot_promote_a_candidate_with_worse_return_and_drawdown():
    original = {"components": {"oosReturn": -5, "maxDrawdown": 16, "qualityScore": 20}}
    worse = {"components": {"oosReturn": -10, "maxDrawdown": 22, "qualityScore": 30}}
    assert not StrategyEvolutionEngine._improves_baseline(worse, original, "balanced")
    less_risk = {"components": {"oosReturn": -10, "maxDrawdown": 10, "qualityScore": 30}}
    assert StrategyEvolutionEngine._improves_baseline(less_risk, original, "balanced")


def test_comparison_chart_keeps_every_completed_candidate_even_with_identical_behavior():
    def row(number, signature):
        return {"number": number, "params": {}, "validationSignature": signature,
                "validationResults": [{"equityCurve": [{"time": "2024-01-01", "value": 100},
                                                        {"time": "2024-01-02", "value": 110}]}]}
    curves = StrategyEvolutionEngine._comparison_curves(row(0, "original"), [row(1, "original"), row(2, "a"), row(3, "a"), row(4, "b")])
    assert [curve["number"] for curve in curves] == [0, 1, 2, 3, 4]
    assert curves[0]["points"][0]["value"] == 0
    assert curves[0]["points"][-1]["value"] == 10
    candidates = [row(number, "same") for number in range(24, 0, -1)]
    candidates += [{**row(25, "pruned"), "pruned": True}, {"number": 26, "params": {}, "validationResults": []}]
    assert [curve["number"] for curve in StrategyEvolutionEngine._comparison_curves(row(0, "same"), candidates)] == list(range(25))


def test_unconfigured_ai_still_completes_adaptive_search_once():
    llm = FakeLLM(None, configured=False)
    result = StrategyEvolutionEngine(_evaluator).run(
        parameters=_parameters(), config=EvolutionConfig.from_payload({"evaluationMode": "segmented", "method": "ai", "trials": 16, "monteCarloPaths": 100}),
        start_date=datetime(2024, 1, 1), end_date=datetime(2025, 12, 31), commission=0, slippage=0,
        advisor=EvolutionAdvisor(user_id=7, code="strategy", llm=llm),
    )
    assert len(result["trials"]) == 16
    assert len(result["advice"]) == 1
    assert result["advice"][0]["messageKey"] == "evolutionAi.notConfigured"
    assert llm.requests == []


@pytest.mark.parametrize("objective,winner", [("return", True), ("drawdown", False), ("balanced", False)])
def test_selected_objective_changes_actual_winner(objective, winner):
    def evaluate(params, start, end, commission, slippage):
        risk = params.get("risk", False)
        return {"totalReturn": 8 if risk else 5, "sharpeRatio": 0.2 if risk else 3,
                "maxDrawdown": -35 if risk else -2, "winRate": 50, "totalTrades": 12,
                "equityCurve": [{"time": start.isoformat(), "value": 100}, {"time": end.isoformat(), "value": 108 if risk else 105}]}
    result = StrategyEvolutionEngine(evaluate).run(
        parameters=[SearchParameter("risk", "boolean", default=False)],
        config=EvolutionConfig.from_payload({"evaluationMode": "segmented", "method": "grid", "trials": 2, "objective": objective, "monteCarloPaths": 100}),
        start_date=datetime(2024, 1, 1), end_date=datetime(2025, 12, 31), commission=0, slippage=0,
    )
    assert result["bestParams"]["risk"] is winner
    assert result["selection"]["validationObjective"] == objective
    assert result["topCandidates"][0]["rank"] == 1


def test_changed_source_is_rejected_before_market_or_ai_access(monkeypatch):
    class Sources:
        def get_source(self, source_id, *, user_id):
            assert (source_id, user_id) == (31, 7)
            return {"code": "changed"}
    monkeypatch.setattr(service_module, "get_script_source_service", Sources)
    with pytest.raises(ValueError, match="evolutionAi.sourceChanged"):
        StrategyEvolutionService(backtest_service=object()).run(user_id=7, payload={"sourceId": 31, "sourceHash": "old"})
