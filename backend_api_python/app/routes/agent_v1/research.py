"""Research workspace endpoints: universes, factors, and watchlists."""
from __future__ import annotations

from datetime import datetime
import math
import re
from flask import request

from app.services.factors import (
    FactorError,
    TalibFactorError,
    get_factor_metadata,
    is_talib_available,
    list_factor_catalog,
)
from app.services.market.watchlist import (
    add_watchlist_item,
    list_watchlist,
    remove_watchlist_item,
)
from app.services.market.assets import AssetResolutionError, get_market_asset, search_market_assets
from app.services.universe import UniverseError, UniverseService
from app.services.strategy_v2 import StrategyV2BacktestService
from app.services.custom_factors import (
    CustomFactorError, list_custom_factors, get_custom_factor,
    analyze_custom_factor, save_custom_factor, archive_custom_factor,
)
from app.utils.agent_auth import (
    SCOPE_B,
    SCOPE_R,
    SCOPE_W,
    agent_required,
    current_user_id,
    instrument_allowed,
    market_allowed,
)

from . import agent_v1_bp
from ._helpers import public_request_error, clip_int, envelope, error, get_json_or_400

_universes = UniverseService()
_factor_benchmark = StrategyV2BacktestService(universe_service=_universes)


def _factor_metadata(factor_id):
    match = re.fullmatch(r"(momentum|volatility)_(\d+)", factor_id)
    if match and 1 <= int(match[2]) <= 10000:
        base = "momentum" if match[1] == "momentum" else "realized_volatility"
        metadata = dict(get_factor_metadata(base))
        return {**metadata, "factor_id": factor_id, "default_params": {},
                "default_warmup_bars": int(match[2]) + 1}
    if factor_id in {"reversal", "reversal_5"}:
        return {"factor_id": factor_id, "factor_type": "technical", "category": "momentum",
                "required_fields": ["close"], "default_params": {}, "default_warmup_bars": 6}
    return get_factor_metadata(factor_id)


def _run_factor_benchmark(payload: dict, on_progress=None):
    from app.services.factor_research_jobs import run_factor_benchmark_job

    return run_factor_benchmark_job(payload, on_progress, service=_factor_benchmark)


@agent_v1_bp.route("/research/universes", methods=["GET"])
@agent_required(SCOPE_R)
def list_research_universes():
    return envelope(_universes.list_universes(current_user_id()))


@agent_v1_bp.route("/research/universes/<int:universe_id>", methods=["GET"])
@agent_required(SCOPE_R)
def get_research_universe(universe_id: int):
    try:
        item = _universes.get_universe(current_user_id(), universe_id)
    except UniverseError as exc:
        return error(exc.status_code, exc.code, http=exc.status_code)
    return envelope(item)


@agent_v1_bp.route("/research/universes/<int:universe_id>/members", methods=["GET"])
@agent_required(SCOPE_R)
def list_research_universe_members(universe_id: int):
    try:
        rows = _universes.resolve_members(
            current_user_id(),
            universe_id,
            as_of=request.args.get("as_of"),
        )
    except UniverseError as exc:
        return error(exc.status_code, exc.code, http=exc.status_code)
    limit = clip_int(request.args.get("limit"), default=200, lo=1, hi=500)
    cursor = clip_int(request.args.get("cursor"), default=0, lo=0, hi=1_000_000)
    items = rows[cursor:cursor + limit]
    next_cursor = cursor + len(items) if cursor + len(items) < len(rows) else None
    return envelope({"items": items, "next_cursor": next_cursor, "total": len(rows)})


@agent_v1_bp.route("/research/factors", methods=["GET"])
@agent_required(SCOPE_R)
def list_research_factors():
    rows = list_factor_catalog(
        category=(request.args.get("category") or "").strip(),
        factor_type=(request.args.get("factor_type") or "").strip(),
        include_feature_families=True,
    )
    custom = list_custom_factors(current_user_id())
    for field in ("category", "factor_type"):
        if request.args.get(field):
            custom = [item for item in custom if item.get(field) == request.args[field]]
    return envelope({"items": rows + custom, "talib_available": bool(is_talib_available())})


@agent_v1_bp.route("/research/factors/<factor_id>", methods=["GET"])
@agent_required(SCOPE_R)
def get_research_factor(factor_id: str):
    try:
        if factor_id.lower().startswith("custom:"):
            return envelope(get_custom_factor(current_user_id(), factor_id))
        return envelope(_factor_metadata(factor_id))
    except (CustomFactorError, FactorError, TalibFactorError) as exc:
        return error(404, exc.code, http=404)


@agent_v1_bp.route("/research/factor-benchmarks", methods=["POST"])
@agent_required(SCOPE_B)
def create_factor_benchmark():
    return _submit_factor_research(minimum_factors=2)


@agent_v1_bp.route("/research/factor-studies", methods=["POST"])
@agent_required(SCOPE_B)
def create_factor_study():
    return _submit_factor_research(minimum_factors=1)


def _submit_factor_research(*, minimum_factors):
    body, err = get_json_or_400()
    if err:
        return err
    allowed_fields = {
        "universeId", "frequency", "startDate", "endDate", "factors",
        "groups", "holdingPeriod", "commission", "slippage",
        "neutralizeIndustry", "trainFraction", "falseDiscoveryRate",
        "minimumOosObservations", "minimumAbsOosIc", "minimumCoverage",
        "evaluationMode", "combine",
    }
    unsupported = sorted(set(body) - allowed_fields)
    if unsupported:
        return error(400, f"Unsupported factor benchmark fields: {', '.join(unsupported)}")
    try:
        universe_id = int(body.get("universeId") or 0)
        start = datetime.strptime(str(body.get("startDate") or ""), "%Y-%m-%d")
        end = datetime.strptime(str(body.get("endDate") or ""), "%Y-%m-%d")
        if universe_id <= 0 or end < start:
            raise ValueError
    except (TypeError, ValueError):
        return error(400, "universeId and YYYY-MM-DD startDate/endDate are required")
    factors = body.get("factors")
    if not isinstance(factors, list) or not minimum_factors <= len(factors) <= 40:
        return error(400, f"factors must contain {minimum_factors} to 40 factor definitions")
    try:
        seen = set()
        for item in factors:
            if not isinstance(item, dict) or set(item) - {"factorId", "factorParams", "direction", "weight"}:
                raise ValueError("Invalid factor definition")
            factor_id = str(item.get("factorId") or "").strip().lower()
            if not factor_id or factor_id in seen:
                raise ValueError("Factor IDs must be nonempty and unique")
            seen.add(factor_id)
            if item.get("direction", 1) not in (-1, 1) or not isinstance(item.get("factorParams", {}), dict):
                raise ValueError("Invalid factor parameters or direction")
            weight = float(item.get("weight", 1))
            if not math.isfinite(weight) or weight <= 0:
                raise ValueError("Factor weights must be finite and positive")
            if factor_id.startswith("custom:"):
                get_custom_factor(current_user_id(), factor_id)
            else:
                _factor_metadata(factor_id)
        for key in ("commission", "slippage", "minimumAbsOosIc", "minimumCoverage", "trainFraction", "falseDiscoveryRate"):
            if key in body and (not math.isfinite(float(body[key])) or not 0 <= float(body[key]) <= 1):
                raise ValueError(f"{key} must be between 0 and 1")
        for key, low, high in (("groups", 2, 10), ("holdingPeriod", 1, 10000), ("minimumOosObservations", 1, 100000)):
            if key in body and (isinstance(body[key], bool) or int(body[key]) != float(body[key]) or not low <= int(body[key]) <= high):
                raise ValueError(f"Invalid {key}")
        mode = body.get("evaluationMode", "full" if minimum_factors == 1 else "segmented")
        if mode not in {"full", "segmented"}:
            raise ValueError("evaluationMode must be full or segmented")
        for key in ("combine", "neutralizeIndustry"):
            if key in body and not isinstance(body[key], bool):
                raise ValueError(f"{key} must be boolean")
        if len(factors) == 1 and (body.get("combine") or mode != "full"):
            raise ValueError("Single-factor studies use full evaluation without combination")
    except (TypeError, ValueError, CustomFactorError, FactorError, TalibFactorError) as exc:
        return error(400, getattr(exc, "code", public_request_error(exc)))
    try:
        universe = _universes.get_universe(current_user_id(), universe_id)
        members = _universes.candidate_members(
            current_user_id(),
            universe_id,
            start=datetime.strptime(str(body["startDate"]), "%Y-%m-%d").date(),
            end=datetime.strptime(str(body["endDate"]), "%Y-%m-%d").date(),
        )
    except UniverseError as exc:
        return error(exc.status_code, exc.code, http=exc.status_code)
    market = str(universe.get("market") or "")
    if market and market.lower() != "mixed" and not market_allowed(market):
        return error(403, f"Market not allowed: {market}", http=403)
    for member in members:
        member_market = str(member.get("market") or market)
        symbol = str(member.get("symbol") or "")
        if member_market and not market_allowed(member_market):
            return error(403, f"Market not allowed: {member_market}", http=403)
        if symbol and not instrument_allowed(symbol):
            return error(403, f"Instrument not allowed: {symbol}", http=403)

    payload = dict(body)
    payload["__user_id"] = current_user_id()
    payload["evaluationMode"] = mode
    from ._job_submission import queue_research
    if len(factors) == 1:
        from app.services.factor_research_jobs import run_factor_research_job
        payload.update(payload.pop("factors")[0])
        return queue_research("factor_research", payload, run_factor_research_job)
    return queue_research("factor_benchmark", payload, _run_factor_benchmark)


@agent_v1_bp.route("/research/custom-factors/validate", methods=["POST"])
@agent_required(SCOPE_R)
def validate_factor_expression():
    body, err = get_json_or_400()
    if err:
        return err
    try:
        analysis = analyze_custom_factor(str(body.get("expression") or ""), body.get("defaultParams") or {})
        return envelope({"requiredFields": list(analysis.required_fields), "dependencies": list(analysis.dependencies),
                         "warmupBars": analysis.warmup_bars})
    except CustomFactorError as exc:
        return error(400, exc.code)


@agent_v1_bp.route("/research/custom-factors", methods=["POST"])
@agent_required(SCOPE_W)
def save_factor_expression():
    body, err = get_json_or_400()
    if err:
        return err
    try:
        return envelope(save_custom_factor(current_user_id(), body), status=201)
    except CustomFactorError as exc:
        return error(400, exc.code)


@agent_v1_bp.route("/research/custom-factors/<int:factor_id>", methods=["DELETE"])
@agent_required(SCOPE_W)
def archive_factor_expression(factor_id: int):
    try:
        archive_custom_factor(current_user_id(), factor_id)
        return envelope({"id": factor_id, "archived": True})
    except CustomFactorError as exc:
        return error(400, exc.code)


@agent_v1_bp.route("/research/watchlist", methods=["GET"])
@agent_required(SCOPE_R)
def get_research_watchlist():
    rows = list_watchlist(current_user_id())
    limit = clip_int(request.args.get("limit"), default=100, lo=1, hi=500)
    cursor = clip_int(request.args.get("cursor"), default=0, lo=0, hi=1_000_000)
    items = rows[cursor:cursor + limit]
    next_cursor = cursor + len(items) if cursor + len(items) < len(rows) else None
    return envelope({"items": items, "next_cursor": next_cursor, "total": len(rows)})


@agent_v1_bp.route("/research/assets", methods=["GET"])
@agent_required(SCOPE_R)
def search_research_assets():
    market = str(request.args.get("market") or "").strip()
    keyword = str(request.args.get("keyword") or "").strip()
    if not market or not keyword:
        return error(400, "market and keyword are required")
    limit = clip_int(request.args.get("limit"), default=20, lo=1, hi=100)
    if market and not market_allowed(market):
        return error(403, f"Market not allowed: {market}", http=403)
    rows = search_market_assets(market=market, keyword=keyword, limit=limit)
    return envelope({"items": [row for row in rows if market_allowed(row['market']) and instrument_allowed(row['symbol'])]})


def _watchlist_asset(body: dict, *, removing: bool = False):
    raw_id = body.get("asset_id", body.get("assetId"))
    try:
        if raw_id is not None and (isinstance(raw_id, bool) or not str(raw_id).isdigit() or int(raw_id) <= 0):
            return None, error(400, "market.assetIdRequired")
        asset_id = int(raw_id or 0)
        if removing and asset_id:
            asset = next((row for row in list_watchlist(current_user_id()) if int(row.get('asset_id') or 0) == asset_id), None)
        else:
            asset = None
        if asset is None:
            asset = get_market_asset(asset_id=asset_id, market=str(body.get('market') or ''), symbol=str(body.get('symbol') or ''))
    except (ValueError, AssetResolutionError) as exc:
        return None, error(400, public_request_error(exc))
    if not asset:
        return None, error(400, "market.assetNotFound")
    if not market_allowed(asset['market']) or not instrument_allowed(asset['symbol']):
        return None, error(403, "Asset not allowed for this token", http=403)
    return asset, None


@agent_v1_bp.route("/research/watchlist", methods=["POST"])
@agent_required(SCOPE_W)
def add_research_watchlist():
    body, err = get_json_or_400()
    if err:
        return err
    asset, err = _watchlist_asset(body)
    if err:
        return err
    asset_id = asset['asset_id']
    ok, message = add_watchlist_item(
        current_user_id(),
        asset_id=asset_id,
    )
    if not ok:
        return error(400, message)
    return envelope({"asset_id": asset_id}, message="added")


@agent_v1_bp.route("/research/watchlist", methods=["DELETE"])
@agent_required(SCOPE_W)
def delete_research_watchlist():
    body, err = get_json_or_400()
    if err:
        return err
    asset, err = _watchlist_asset(body, removing=True)
    if err:
        return err
    asset_id = asset['asset_id']
    remove_watchlist_item(current_user_id(), asset_id=asset_id)
    return envelope({"asset_id": asset_id}, message="removed")
