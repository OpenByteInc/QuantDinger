"""Share immutable backtest fields with jobs without exposing the run's private metadata."""

import json

_REFERENCE = "__qd_run_fields_v1"
_FIELDS = frozenset({
    "equityCurve", "benchmarkCurve", "closedTrades", "executions", "holdingSnapshots",
    "rebalanceRecords", "orderLedger", "reviewCandles", "dataProvenance", "metrics",
})


def _load(cur, user_id, run_id):
    if type(run_id) is not int or not 0 < run_id <= 2147483647:
        return {}
    cur.execute("""SELECT result_json FROM qd_backtest_runs
                   WHERE user_id = %s AND id = %s AND result_compacted""", (user_id, run_id))
    raw = (cur.fetchone() or {}).get("result_json")
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def reference_result(cur, user_id, result):
    if not isinstance(result, dict) or _REFERENCE in result or not result.get("runId"):
        return result
    saved = _load(cur, user_id, result["runId"])
    matches = sorted(k for k in _FIELDS.intersection(saved, result)
                     if result[k] and saved[k] == result[k])
    if not matches:
        return result
    return {**{k: v for k, v in result.items() if k not in matches}, _REFERENCE: matches}


def hydrate_job(cur, row):
    if not row or row.get("kind") != "backtest":
        return row
    result = row.get("result")
    if not isinstance(result, dict) or _REFERENCE not in result:
        return row
    fields = result[_REFERENCE]
    saved = _load(cur, row["user_id"], result.get("runId"))
    if not isinstance(fields, list) or not set(fields).issubset(_FIELDS.intersection(saved)):
        raise LookupError("backtest.resultUnavailable")
    row["result"] = {**{k: v for k, v in result.items() if k != _REFERENCE}, **{k: saved[k] for k in fields}}
    return row
