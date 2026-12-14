"""Runtime feature and usage discovery without provider credentials."""
from flask import request

from app.services.agent_token_service import agent_live_trading_enabled
from app.services.settings.capabilities import is_live_trading_enabled
from app.services.system_snapshot import VIEWS
from app.utils.agent_auth import SCOPE_R, agent_required, current_token, current_user_id, market_allowed, instrument_allowed
from . import agent_v1_bp
from ._helpers import envelope


@agent_v1_bp.route("/capabilities", methods=["GET"])
@agent_required(SCOPE_R)
def capabilities():
    from app.services.billing_service import get_billing_service
    from app.services.strategy_evolution.models import MAX_SEARCH_PARAMETERS
    billing = get_billing_service()
    return envelope({
        "contract_version": "2026-12-07",
        "scopes": str(current_token().get("scopes") or "R").split(","),
        "research": {"factor_modes": ["single", "multiple", "weighted_combination"],
                     "evolution_methods": ["ai", "random", "grid", "tpe"],
                     "evaluation_modes": ["full", "segmented"], "default_evaluation_mode": "full",
                     "max_search_parameters": MAX_SEARCH_PARAMETERS,
                     "strategy_generation_from_factors": False},
        "runtime": {"stop_command_polling": True, "start_via_agent": True,
                    "live_trading_enabled": is_live_trading_enabled() and agent_live_trading_enabled(),
                    "snapshot_views": list(VIEWS) if market_allowed("*") and instrument_allowed("*") else []},
        "backtest": {"explicit_parameter_batch": True, "max_batch_candidates": 20,
                     "frozen_evidence": True, "history_filters": True, "saved_run_comparison": True},
        "billing": {"enabled": billing.is_billing_enabled(),
                    "backtest_credits": billing.get_feature_cost("backtest"),
                    "batch_backtest": "ordinary_backtest_price_per_candidate",
                    "ai_evolution": "actual_model_usage", "non_ai_evolution_credits": 0,
                    "factor_research_credits": 0},
    })


@agent_v1_bp.route("/billing/ai-models", methods=["GET"])
@agent_required(SCOPE_R)
def ai_models():
    from app.services.ai_model_selection import available_models
    from app.services.ai_reasoning import normalize_reasoning
    from app.services.billing_service import get_billing_service
    config, channel = available_models()
    return envelope({"revision": config["revision"], "default_model": channel.get("default_model", ""),
                     "billing_enabled": get_billing_service().is_billing_enabled(),
                     "models": [{"id": m["id"], "rates": m["rates"],
                                 "reasoning": normalize_reasoning(m.get("reasoning"), channel.get("provider"))}
                                for m in channel.get("models", []) if m.get("enabled") and m.get("usage_verified")]})


@agent_v1_bp.route("/billing/ai-usage", methods=["GET"])
@agent_required(SCOPE_R)
def ai_usage():
    from app.services.ai_token_admin import usage_statement
    from ._helpers import clip_int
    return envelope(usage_statement(current_user_id(),
                                    page=clip_int(request.args.get("page"), default=1, lo=1, hi=1_000_000),
                                    page_size=clip_int(request.args.get("page_size"), default=20, lo=1, hi=100)))
