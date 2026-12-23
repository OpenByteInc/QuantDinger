"""Owned saved research results, shared by the browser and Agent Gateway."""
from flask import request

from app.services.strategy_v2 import FactorResearchRepository, StrategyBacktestRepository
from app.utils.agent_auth import SCOPE_R, agent_required, current_user_id
from . import agent_v1_bp
from ._helpers import public_request_error, clip_int, envelope, error


def result_page(row):
    """Read one named result field without returning every curve and trade."""
    if not row:
        return error(404, "Research result not found", http=404)
    result = row.get("result") or {}
    section = request.args.get("section", "summary")
    if section == "summary":
        data = {key: value for key, value in row.items() if key not in {"result", "user_id", "code"}}
        data["result"] = {key: value for key, value in result.items() if not isinstance(value, (list, dict))}
        for key in ("summary", "metrics"):
            if isinstance(result.get(key), dict):
                data["result"][key] = result[key]
        data["sections"] = [key for key, value in result.items() if isinstance(value, (list, dict))]
        return envelope(data)
    if section not in result or section.startswith("_"):
        return error(400, "Unknown result section")
    value = result[section]
    if isinstance(value, list):
        limit = clip_int(request.args.get("limit"), default=50, lo=1, hi=200)
        offset = clip_int(request.args.get("offset"), default=0, lo=0, hi=10_000_000)
        items = value[offset:offset + limit]
        return envelope({"items": items, "total": len(value), "offset": offset,
                         "next_offset": offset + len(items) if offset + len(items) < len(value) else None})
    return envelope(value)


def history(repository):
    limit = clip_int(request.args.get("limit"), default=20, lo=1, hi=100)
    offset = clip_int(request.args.get("offset"), default=0, lo=0, hi=10_000_000)
    rows = repository.list_runs(user_id=current_user_id(), limit=limit + 1, offset=offset)
    return envelope({"items": rows[:limit], "next_offset": offset + limit if len(rows) > limit else None})


@agent_v1_bp.route("/research/factor-runs", methods=["GET"])
@agent_required(SCOPE_R)
def list_factor_runs():
    return history(FactorResearchRepository())


@agent_v1_bp.route("/research/factor-runs/<int:run_id>", methods=["GET"])
@agent_required(SCOPE_R)
def get_factor_run(run_id: int):
    return result_page(FactorResearchRepository().get_run(user_id=current_user_id(), run_id=run_id))


@agent_v1_bp.route("/backtest/runs", methods=["GET"])
@agent_required(SCOPE_R)
def list_backtest_runs():
    from datetime import date
    filters = {}
    try:
        for key in ("source_id", "strategy_id"):
            if request.args.get(key):
                value = int(request.args[key])
                if value <= 0:
                    raise ValueError(f"{key} must be positive")
                filters[key] = value
        for key in ("symbol", "market", "timeframe"):
            if request.args.get(key):
                filters[key] = request.args[key].strip()
        for key in ("start_date", "end_date", "created_from", "created_to"):
            if request.args.get(key):
                filters[key] = date.fromisoformat(request.args[key]).isoformat()
        for start, end in (("start_date", "end_date"), ("created_from", "created_to")):
            if start in filters and end in filters and filters[start] > filters[end]:
                raise ValueError(f"{end} must not precede {start}")
    except ValueError as exc:
        return error(400, public_request_error(exc))
    limit = clip_int(request.args.get("limit"), default=20, lo=1, hi=100)
    offset = clip_int(request.args.get("offset"), default=0, lo=0, hi=10_000_000)
    rows = StrategyBacktestRepository().list_runs(user_id=current_user_id(), limit=limit + 1, offset=offset, **filters)
    return envelope({"items": rows[:limit], "next_offset": offset + limit if len(rows) > limit else None})


@agent_v1_bp.route("/backtest/runs/<int:run_id>", methods=["GET"])
@agent_required(SCOPE_R)
def get_backtest_run(run_id: int):
    return result_page(StrategyBacktestRepository().get_run(user_id=current_user_id(), run_id=run_id))


@agent_v1_bp.route("/backtest/runs/<int:run_id>/evidence", methods=["GET"])
@agent_required(SCOPE_R)
def get_backtest_evidence(run_id: int):
    from app.services.backtest_comparison import evidence
    include_source = request.args.get("include_source", "false").lower()
    if include_source not in {"true", "false"}:
        return error(400, "include_source must be true or false")
    row = StrategyBacktestRepository().get_run(user_id=current_user_id(), run_id=run_id)
    if not row:
        return error(404, "Backtest not found", http=404)
    return envelope(evidence(row, include_source=include_source == "true"))


@agent_v1_bp.route("/backtest/compare", methods=["GET"])
@agent_required(SCOPE_R)
def compare_backtest_runs():
    from app.services.backtest_comparison import compare_runs, SORT_METRICS
    try:
        ids = [int(value) for value in request.args.get("run_ids", "").split(",")]
        if not 2 <= len(ids) <= 20 or len(set(ids)) != len(ids) or min(ids) <= 0:
            raise ValueError("run_ids must contain 2 to 20 distinct positive IDs")
        baseline = int(request.args.get("baseline_id") or ids[0])
        sort_by = request.args.get("sort_by", "return")
        if baseline not in ids or sort_by not in SORT_METRICS:
            raise ValueError("Invalid baseline_id or sort_by")
    except ValueError as exc:
        return error(400, public_request_error(exc))
    repository = StrategyBacktestRepository()
    rows = [repository.get_run(user_id=current_user_id(), run_id=run_id) for run_id in ids]
    if any(row is None for row in rows):
        return error(404, "Backtest not found", http=404)
    return envelope(compare_runs(rows, baseline_id=baseline, sort_by=sort_by))
