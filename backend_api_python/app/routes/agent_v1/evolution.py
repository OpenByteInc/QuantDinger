"""Strategy Evolution shares the browser engine, billing and source contracts."""
import hashlib
import json
import math

from flask import request

from app.services.script_source import get_script_source_service
from app.services.strategy_evolution import StrategyEvolutionService
from app.services.strategy_evolution.jobs import run_evolution_job
from app.services.strategy_evolution.models import EvolutionConfig
from app.utils.agent_auth import SCOPE_R, SCOPE_B, agent_required, current_user_id
from . import agent_v1_bp
from ._helpers import public_request_error, envelope, error, get_json_or_400
from ._job_submission import queue_research
from .backtests import _validate_request

_service = StrategyEvolutionService()
_FIELDS = {"sourceId", "sourceHash", "startDate", "endDate", "initialCapital", "commission", "slippage",
           "leverageEnabled", "leverage", "parameterSpace", "config", "goal", "locale", "allowAiBilling"}
_CONFIG_FIELDS = {"method", "evaluationMode", "trials", "objective", "weights", "trainRatio", "blindRatio",
                  "embargoBars", "embargoDays", "seed", "autoPrune", "monteCarloPaths", "blockSize",
                  "costMultipliers", "topCandidates"}


def _prepare(body):
    if set(body) - _FIELDS:
        return None, error(400, "Unsupported evolution fields")
    try:
        json.dumps(body, allow_nan=False)
        if "leverageEnabled" in body and not isinstance(body["leverageEnabled"], bool):
            raise ValueError("leverageEnabled must be boolean")
        source_id = int(body.get("sourceId") or 0)
        source = get_script_source_service().get_source(source_id, user_id=current_user_id())
        if not source:
            return None, error(404, "Strategy source not found", http=404)
        code = str(source.get("code") or "")
        source_hash = hashlib.sha256(code.encode()).hexdigest()
        if body.get("sourceHash") and body["sourceHash"] != source_hash:
            return None, error(409, "evolutionAi.sourceChanged", http=409)
        _, err = _validate_request({"code": code, "startDate": body.get("startDate"),
                                    "endDate": body.get("endDate"), "initialCapital": body.get("initialCapital", 10000),
                                    "leverage": body.get("leverage", 1)})
        if err:
            return None, err
        config = body.get("config") or {}
        if not isinstance(config, dict):
            raise ValueError("config must be an object")
        if set(config) - _CONFIG_FIELDS:
            raise ValueError("Unsupported evolution config fields")
        if "objective" in config and config["objective"] not in {"return", "drawdown", "balanced"}:
            raise ValueError("Unsupported evolution objective")
        if "autoPrune" in config and not isinstance(config["autoPrune"], bool):
            raise ValueError("autoPrune must be boolean")
        normalized = EvolutionConfig.from_payload(config)
        if config.get("trials") is not None and int(config["trials"]) != normalized.trials:
            raise ValueError(f"trials must be within the method budget limits; normalized value: {normalized.trials}")
        for key in ("commission", "slippage"):
            if key in body and (not math.isfinite(float(body[key])) or not 0 <= float(body[key]) <= 1):
                raise ValueError(f"{key} must be a finite rate between 0 and 1")
        parameters = _service._parameter_rows(source, body.get("parameterSpace"))
        if not parameters:
            raise ValueError("strategyEvolution.parametersRequired")
        from app.services.backtest_execution import parse_rate
        payload = {**body, "sourceId": source_id, "sourceHash": source_hash, "parameterSpace": parameters,
                   "commission": parse_rate(body.get("commission"), default=0.0005),
                   "slippage": parse_rate(body.get("slippage"), default=0.0005),
                   "config": {**config, "method": normalized.method, "evaluationMode": normalized.evaluation_mode}}
        payload.pop("allowAiBilling", None)
        return payload, None
    except (TypeError, ValueError) as exc:
        return None, error(400, public_request_error(exc))


@agent_v1_bp.route("/research/evolution/parameter-space", methods=["GET"])
@agent_required(SCOPE_R)
def evolution_parameter_space():
    try:
        source_id = int(request.args.get("source_id") or 0)
        return envelope(_service.parameter_space(user_id=current_user_id(), source_id=source_id))
    except (TypeError, ValueError) as exc:
        return error(400, public_request_error(exc))


@agent_v1_bp.route("/research/evolution/estimate", methods=["POST"])
@agent_required(SCOPE_R)
def estimate_evolution():
    body, err = get_json_or_400()
    if err:
        return err
    payload, err = _prepare(body)
    if err:
        return err
    try:
        estimate = _service.estimate(payload)
        estimate.update({"sourceHash": payload["sourceHash"], "aiBilled": payload["config"]["method"] == "ai"})
        return envelope(estimate)
    except ValueError as exc:
        return error(400, public_request_error(exc))


@agent_v1_bp.route("/research/evolution", methods=["POST"])
@agent_required(SCOPE_B)
def submit_evolution():
    body, err = get_json_or_400()
    if err:
        return err
    payload, err = _prepare(body)
    if err:
        return err
    if payload["config"]["method"] == "ai" and body.get("allowAiBilling") is not True:
        return error(400, "AI evolution requires allowAiBilling=true; actual model usage is billed")
    payload["__userId"] = current_user_id()
    return queue_research("strategy_evolution", payload, run_evolution_job)
