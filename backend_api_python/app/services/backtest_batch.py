"""Bounded explicit parameter batches on one shared market-data snapshot."""
import copy
import hashlib
import json
import math
import pickle

from app.services.backtest_jobs import run_backtest_job
from app.services.backtest_comparison import compare_runs
from app.services.strategy_v2 import StrategyV2BacktestService
from app.services.strategy_v2.contract import strategy_source_code_hash


MAX_BATCH_CANDIDATES = 20


def validate_candidates(candidates, params):
    if not isinstance(candidates, list) or not 1 <= len(candidates) <= MAX_BATCH_CANDIDATES:
        raise ValueError(f"candidates must contain 1 to {MAX_BATCH_CANDIDATES} parameter objects")
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    seen, output = set(), []
    for index, candidate in enumerate([params, *candidates]):
        if not isinstance(candidate, dict) or len(candidate) > 100:
            raise ValueError("Each candidate must be a parameter object with at most 100 keys")
        for key, value in candidate.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                raise ValueError("Invalid parameter name")
            try:
                valid = isinstance(value, (str, int, float, bool)) and (
                    not isinstance(value, (int, float)) or math.isfinite(value))
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError("Parameter values must be finite numbers, booleans or strings")
        if index == 0:
            continue
        merged = {**params, **candidate}
        signature = json.dumps(merged, sort_keys=True, allow_nan=False)
        if signature in seen:
            raise ValueError("Duplicate parameter combinations are not allowed")
        seen.add(signature)
        output.append(merged)
    return output


def _memoize(fn):
    cache = {}
    def call(*args, **kwargs):
        key = hashlib.sha256(pickle.dumps((args, sorted(kwargs.items())), protocol=5)).digest()
        if key not in cache:
            cache[key] = copy.deepcopy(fn(*args, **kwargs))
        return copy.deepcopy(cache[key])
    return call


class BatchBacktestService(StrategyV2BacktestService):
    """A batch-local cache; independent runs cannot mutate the retained input."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        from app.services.fundamental_data import get_fundamental_data_service
        self.resolve_candidates = _memoize(self.resolve_candidates)
        self.fetch_frequency_frames = _memoize(self.fetch_frequency_frames)
        self.backtest_frame_fetcher = _memoize(self.backtest_frame_fetcher)
        # Freeze enrichment once; every candidate uses the same source and scope.
        self.fundamental_enricher = _memoize(self.fundamental_enricher or get_fundamental_data_service().enrich_panel)
        self.universe_service = copy.copy(self.universe_service)
        self.universe_service.resolve_members = _memoize(self.universe_service.resolve_members)
        self.instrument_rules_provider = copy.copy(self.instrument_rules_provider)
        self.instrument_rules_provider.historical_snapshot = _memoize(self.instrument_rules_provider.historical_snapshot)


def run_backtest_batch(payload, on_progress=None, *, service=None):
    candidates = validate_candidates(payload["candidates"], payload.get("params") or {})
    engine = service or BatchBacktestService()
    base = {key: value for key, value in payload.items() if key not in {"candidates", "sortBy", "__billing"}}
    rows = []
    for index, params in enumerate(candidates):
        def progress(event):
            if on_progress:
                on_progress({**event, "candidate": index + 1, "completed": index, "total": len(candidates),
                             "runIds": [row["id"] for row in rows]})
        progress({"phase": "candidate_start"})
        result = run_backtest_job({**base, "params": params}, progress, service=engine)
        if not result.get("runId"):
            raise RuntimeError("Candidate result was not persisted")
        manifest = result.get("manifest") or {}
        universe = manifest.get("universe") or {}
        instruments = universe.get("instruments") or []
        symbol = (f"universe:{universe['reference']}" if universe.get("reference") else
                  instruments[0].get("symbol") if len(instruments) == 1 else f"basket:{len(instruments)}")
        rows.append({"id": result["runId"], "params": params, "result": result,
                     "market": ",".join(manifest.get("markets") or []), "symbol": symbol,
                     "timeframe": (result.get("dataProvenance") or {}).get("frequency"),
                     "code_hash": strategy_source_code_hash(base["code"]),
                     "source_id": payload.get("__source_id"),
                     "strategy_name": payload.get("__strategy_name"),
                     **{key: result.get("executionAssumptions", {}).get(field) for key, field in (
                         ("start_date", "startDate"), ("end_date", "endDate"),
                         ("initial_capital", "initialCapital"), ("commission", "commission"),
                         ("slippage", "slippage"), ("leverage", "leverage"), ("engine_version", "engineVersion"))}})
        if on_progress:
            on_progress({"phase": "candidate_completed", "completed": len(rows), "total": len(candidates),
                         "candidate": index + 1, "runId": result["runId"],
                         "runIds": [row["id"] for row in rows]})
    comparison = compare_runs(rows, sort_by=payload.get("sortBy", "return"))
    by_id = {row["id"]: index + 1 for index, row in enumerate(rows)}
    for item in comparison["items"]:
        item["candidate"] = by_id[item["runId"]]
    return {"kind": "backtest_batch", "summary": {"completed": len(rows), "total": len(candidates),
            "baselineCandidate": 1, "baselineRunId": rows[0]["id"], "sortBy": comparison["sortBy"]},
            "ranking": comparison["items"], "deltaUnits": comparison["deltaUnits"]}
