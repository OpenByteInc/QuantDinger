"""Shared persisted factor research runners for web and Agent jobs."""
from typing import Any
from copy import deepcopy
from datetime import datetime
from uuid import uuid4

from app.utils.flags import parse_flag
from app.services.backtest_execution import default_commission_if_missing, default_slippage_if_missing, parse_rate
from app.services.strategy_v2 import StrategyV2BacktestService, FactorResearchRepository


def _positive_int(value):
    try:
        return int(value) if int(value) > 0 else None
    except (TypeError, ValueError):
        return None


def run_factor_research_job(payload: dict[str, Any], on_progress=None, *, service=None, repository=None) -> dict[str, Any]:
    service = service or StrategyV2BacktestService()
    repository = repository or FactorResearchRepository()
    user_id = int(payload["__user_id"])
    start_raw = str(payload.get("startDate") or "").strip()
    end_raw = str(payload.get("endDate") or "").strip()
    factor_id = str(payload.get("factorId") or "momentum_20")
    factor_params = payload.get("factorParams") if isinstance(payload.get("factorParams"), dict) else {}
    groups = max(2, min(10, int(payload.get("groups") or 5)))
    holding_period = max(1, int(payload.get("holdingPeriod") or 5))
    commission = parse_rate(payload.get("commission"), default=default_commission_if_missing(None))
    slippage = parse_rate(payload.get("slippage"), default=default_slippage_if_missing(None))
    neutralize_industry = parse_flag(payload.get("neutralizeIndustry"))
    universe_id = _positive_int(payload.get("universeId"))
    source_id = _positive_int(payload.get("sourceId"))
    source_name = str(payload.get("sourceName") or "")
    code = str(payload.get("code") or "")
    if on_progress:
        on_progress({"phase": "factor_research"})
    if universe_id:
        result = service.research_universe_factor(
            user_id=user_id,
            universe_id=universe_id,
            frequency=str(payload.get("frequency") or "1d"),
            start_date=datetime.strptime(start_raw, "%Y-%m-%d"),
            end_date=datetime.strptime(end_raw, "%Y-%m-%d").replace(hour=23, minute=59, second=59),
            factor_id=factor_id,
            factor_params=factor_params,
            direction=-1 if payload.get("direction") == -1 else 1,
            groups=groups,
            holding_period=holding_period,
            commission=commission,
            slippage=slippage,
            neutralize_industry=neutralize_industry,
            on_progress=on_progress,
        )
    else:
        result = service.research_factor(
            user_id=user_id,
            code=code,
            start_date=datetime.strptime(start_raw, "%Y-%m-%d"),
            end_date=datetime.strptime(end_raw, "%Y-%m-%d").replace(hour=23, minute=59, second=59),
            factor_id=factor_id,
            factor_params=factor_params,
            groups=groups,
            holding_period=holding_period,
            commission=commission,
            slippage=slippage,
            neutralize_industry=neutralize_industry,
        )
    if on_progress:
        on_progress({"phase": "saving", "percent": 96})
    manifest = dict(result.get("manifest") or {})
    universe = dict(result.get("universe") or {})
    run_id = repository.persist_run(
        user_id=user_id,
        source_id=source_id,
        source_name=source_name,
        universe_id=universe_id,
        universe_name=str(universe.get("name") or universe.get("code") or ""),
        research_mode="universe" if universe_id else "strategy",
        market=",".join(manifest.get("markets") or []),
        timeframe=str(manifest.get("drivingFrequency") or manifest.get("primaryFrequency") or ""),
        start_date=start_raw,
        end_date=end_raw,
        factor_id=factor_id,
        groups=int(result.get("effectiveGroups") or groups),
        holding_period=holding_period,
        commission=commission,
        slippage=slippage,
        neutralize_industry=neutralize_industry,
        manifest=manifest,
        result=result,
        code=code,
    )
    return {**result, "runId": run_id}


def run_factor_benchmark_job(payload: dict[str, Any], on_progress=None, *, service=None, repository=None) -> dict[str, Any]:
    service = service or StrategyV2BacktestService()
    repository = repository or FactorResearchRepository()
    user_id = int(payload["__user_id"])
    start_raw = str(payload.get("startDate") or "").strip()
    end_raw = str(payload.get("endDate") or "").strip()
    universe_id = int(payload["universeId"])
    factors = list(payload.get("factors") or [])
    groups = max(2, min(10, int(payload.get("groups") or 5)))
    holding_period = max(1, int(payload.get("holdingPeriod") or 5))
    commission = parse_rate(payload.get("commission"), default=default_commission_if_missing(None))
    slippage = parse_rate(payload.get("slippage"), default=default_slippage_if_missing(None))
    neutralize_industry = parse_flag(payload.get("neutralizeIndustry"))
    if on_progress:
        on_progress({"phase": "factor_benchmark"})
    result = service.benchmark_universe_factors(
        user_id=user_id,
        universe_id=universe_id,
        frequency=str(payload.get("frequency") or "1d"),
        start_date=datetime.strptime(start_raw, "%Y-%m-%d"),
        end_date=datetime.strptime(end_raw, "%Y-%m-%d").replace(hour=23, minute=59, second=59),
        factors=factors,
        groups=groups,
        holding_period=holding_period,
        commission=commission,
        slippage=slippage,
        neutralize_industry=neutralize_industry,
        train_fraction=float(payload.get("trainFraction") or 0.6),
        false_discovery_rate=float(payload.get("falseDiscoveryRate") or 0.1),
        minimum_oos_observations=int(payload.get("minimumOosObservations") or 12),
        minimum_abs_oos_ic=float(payload.get("minimumAbsOosIc", 0.02)),
        minimum_coverage=float(payload.get("minimumCoverage", 0.5)),
        evaluation_mode=str(payload.get("evaluationMode") or "segmented"),
        combine=payload.get("combine") is True,
        on_progress=on_progress,
    )
    if on_progress:
        on_progress({"phase": "saving", "percent": 96})
    benchmark_id = uuid4().hex
    result["benchmarkId"] = benchmark_id
    benchmark_snapshot = deepcopy(result)
    benchmark_snapshot.pop("factorResults", None)
    manifest = dict(result.get("manifest") or {})
    universe = dict(result.get("universe") or {})
    ranking_by_factor = {
        str(item.get("factorId") or ""): item
        for item in result.get("rankings") or []
    }
    run_ids: dict[str, int | None] = {}
    for factor_result in result.get("factorResults") or []:
        factor_id = str(factor_result.get("factorId") or "")
        ranking = ranking_by_factor.get(factor_id, {})
        factor_result.update({
            "benchmarkId": benchmark_id,
            "benchmarkSnapshot": benchmark_snapshot,
            "benchmarkRank": ranking.get("rank"),
            "benchmarkClassification": ranking.get("classification"),
            "benchmarkScore": ranking.get("score"),
            "benchmarkPValue": ranking.get("pValue"),
            "benchmarkQValue": ranking.get("qValue"),
            "manifest": manifest,
            "universeId": universe_id,
            "universe": universe,
            "frequency": result.get("frequency"),
            "symbolsRequested": result.get("symbolsRequested"),
            "symbolsUsed": result.get("symbolsUsed"),
            "symbolsSkipped": result.get("symbolsSkipped"),
        })
        run_id = repository.persist_run(
            user_id=user_id,
            source_id=None,
            source_name="",
            universe_id=universe_id,
            universe_name=str(universe.get("name") or universe.get("code") or ""),
            research_mode="benchmark",
            market=",".join(manifest.get("markets") or []),
            timeframe=str(result.get("frequency") or ""),
            start_date=start_raw,
            end_date=end_raw,
            factor_id=factor_id,
            groups=int(factor_result.get("effectiveGroups") or groups),
            holding_period=holding_period,
            commission=commission,
            slippage=slippage,
            neutralize_industry=neutralize_industry,
            manifest=manifest,
            result=factor_result,
            code="",
        )
        run_ids[factor_id] = run_id
    for ranking in result.get("rankings") or []:
        ranking["runId"] = run_ids.get(str(ranking.get("factorId") or ""))
    result.pop("factorResults", None)
    return result
