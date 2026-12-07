"""Deterministic backtest evidence and comparisons for external research clients."""
import hashlib
import json
import math

from app.services.strategy_v2.contract import strategy_source_code_hash


METRICS = {
    "totalReturn": "total_return", "maxDrawdown": "max_drawdown",
    "sharpeRatio": "sharpe_ratio", "totalTrades": "total_trades",
    "totalExecutions": "total_executions", "winRate": "win_rate",
}
SORT_METRICS = {"return": "totalReturn", "sharpe": "sharpeRatio", "drawdown": "maxDrawdown"}


def metrics(row):
    result = row.get("result") or {}
    output = {}
    for key, column in METRICS.items():
        value = result.get(key, row.get(column))
        try:
            value = float(value) if value is not None else None
        except (TypeError, ValueError, OverflowError):
            value = None
        output[key] = value if value is not None and math.isfinite(value) else None
    return output


def evidence(row, *, include_source=False):
    result = row.get("result") or {}
    frozen = result.get("sourceSnapshot") or {}
    code = str(frozen.get("code") or "")
    code_hash = str(row.get("code_hash") or "")
    verified = bool(code and code_hash and strategy_source_code_hash(code) == code_hash)
    source = {"sourceId": row.get("source_id"), "codeHash": code_hash,
              "status": "available" if verified else "unavailable"}
    if include_source:
        source["code"] = code if verified else None
    return {
        "runId": row.get("id"), "strategyId": row.get("strategy_id"),
        "strategyName": row.get("strategy_name"), "source": source,
        "params": row.get("params") or {}, "manifest": row.get("manifest") or {},
        "settings": {key: row.get(key) for key in (
            "start_date", "end_date", "initial_capital", "commission", "slippage",
            "leverage", "market", "symbol", "timeframe", "engine_version")},
        "metrics": metrics(row), "dataProvenance": result.get("dataProvenance"),
        "executionAssumptions": result.get("executionAssumptions"),
        "instrumentRulesSnapshot": result.get("instrumentRulesSnapshot"),
        "diagnostics": result.get("diagnostics"), "historyStorage": result.get("historyStorage"),
    }


def _data_identity(row):
    provenance = (row.get("result") or {}).get("dataProvenance") or {}
    if not isinstance(provenance, dict):
        return None
    frames = provenance.get("timeframes") or {provenance.get("frequency", ""): provenance.get("symbols", [])}
    if not isinstance(frames, dict):
        return None
    identities = []
    for frequency, symbols in frames.items():
        if not frequency or not isinstance(symbols, list) or not symbols:
            return None
        for item in symbols:
            if not isinstance(item, dict):
                return None
            digest = item.get("contentHash")
            if not digest or not item.get("instrument"):
                return None
            identities.append((frequency, item.get("instrument"), digest))
    if not identities:
        return None
    return hashlib.sha256(json.dumps(sorted(identities), default=str).encode()).hexdigest()


def compare_runs(rows, *, baseline_id=None, sort_by="return"):
    if sort_by not in SORT_METRICS:
        raise ValueError("sort_by must be return, sharpe or drawdown")
    if not rows:
        raise ValueError("At least one run is required")
    baseline = next((r for r in rows if r["id"] == baseline_id), rows[0])
    base = metrics(baseline)
    baseline_data = _data_identity(baseline)
    settings = ("start_date", "end_date", "initial_capital", "commission", "slippage",
                "leverage", "market", "symbol", "timeframe", "engine_version")
    def setting(row, key):
        value = row.get(key)
        if value is None or value == "":
            return None
        if key in {"initial_capital", "commission", "slippage", "leverage"}:
            try:
                number = float(value)
                return number if math.isfinite(number) else None
            except (TypeError, ValueError, OverflowError):
                return None
        return str(value)
    candidates = []
    for row in rows:
        values = metrics(row)
        different = [key for key in settings if setting(row, key) != setting(baseline, key)]
        unknown = [key for key in settings if setting(row, key) is None or setting(baseline, key) is None]
        assumptions = (row.get("result") or {}).get("executionAssumptions") or {}
        base_assumptions = (baseline.get("result") or {}).get("executionAssumptions") or {}
        if not assumptions or not base_assumptions:
            unknown.append("executionAssumptions")
        for key in sorted(assumptions.keys() | base_assumptions.keys()):
            if key not in assumptions or key not in base_assumptions:
                unknown.append(f"executionAssumptions.{key}")
            if assumptions.get(key) != base_assumptions.get(key):
                different.append(f"executionAssumptions.{key}")
        rules = (row.get("result") or {}).get("instrumentRulesSnapshot")
        base_rules = (baseline.get("result") or {}).get("instrumentRulesSnapshot")
        if rules != base_rules:
            different.append("instrumentRulesSnapshot")
        identity = _data_identity(row)
        data_match = None if not identity or not baseline_data else identity == baseline_data
        candidates.append({
            "runId": row["id"], "sourceId": row.get("source_id"), "codeHash": row.get("code_hash"),
            "strategyName": row.get("strategy_name"), "params": row.get("params") or {},
            "metrics": values,
            "delta": {key: round(values[key] - base[key], 10)
                      if values[key] is not None and base[key] is not None else None for key in METRICS},
            "differentSettings": different, "unknownSettings": unknown, "sameMarketData": data_match,
            "comparable": not different and not unknown and data_match is True,
        })
    metric = SORT_METRICS[sort_by]
    def score(item):
        value = item["metrics"][metric]
        return (value is None, (abs(value) if sort_by == "drawdown" else -value) if value is not None else 0, item["runId"])
    candidates.sort(key=score)
    last_score, rank = None, 0
    for index, item in enumerate(candidates, 1):
        current = score(item)[:2]
        if current != last_score:
            rank = index
        item["rank"] = rank if item["metrics"][metric] is not None else None
        last_score = current
    return {"baselineRunId": baseline["id"], "sortBy": sort_by,
            "deltaUnits": {"totalReturn": "percentage_points", "maxDrawdown": "percentage_points",
                           "winRate": "percentage_points", "sharpeRatio": "ratio",
                           "totalTrades": "count", "totalExecutions": "count"},
            "items": candidates}
