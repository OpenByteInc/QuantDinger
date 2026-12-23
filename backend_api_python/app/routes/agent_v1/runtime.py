"""Runtime overview and strategy control endpoints for Agent Gateway."""
from __future__ import annotations

import re

from flask import request

from app.routes.agent_v1 import agent_v1_bp
from app.routes.agent_v1._helpers import clip_int, envelope, error, get_json_or_400
from app.routes.agent_v1._strategy_access import manifest_error
from app.services.agent_token_service import agent_live_trading_enabled
from app.services.settings.capabilities import is_live_trading_enabled
from app.services.strategy import StrategyService
from app.services.strategy_start import dispatch_strategy_start
from app.services.system_snapshot import ACTIVE_STRATEGY, STRATEGY_ROWS, read_snapshot, validate
from app.utils.agent_auth import (
    SCOPE_R, SCOPE_T, agent_required, current_user_id, instrument_allowed, market_allowed, paper_only,
)
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.utils.redaction import redact_secrets

logger = get_logger(__name__)
_strategy_service = StrategyService()


@agent_v1_bp.route("/runtime/overview", methods=["GET"])
@agent_required(SCOPE_R)
def runtime_overview():
    """Compact tenant runtime overview for external agents."""
    user_id = current_user_id()
    if request.args:
        if not market_allowed("*") or not instrument_allowed("*"):
            return error(403, "cross-market snapshot requires unrestricted read access", http=403)
        args = request.args.to_dict()
        try:
            if any(len(request.args.getlist(key)) != 1 for key in args):
                raise ValueError
            for key in ("strategy_id", "page"):
                if key in args:
                    args[key] = int(args[key])
            validate(args)
        except ValueError:
            return error(400, "invalid snapshot arguments", http=400)
        try:
            return envelope(read_snapshot(user_id, args))
        except Exception:
            logger.exception("Agent system snapshot failed")
            return error(500, "system snapshot unavailable", http=500)
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT id, strategy_name, strategy_type,
                       execution_mode, status, market_category, symbol,
                       timeframe, initial_capital, market_type, updated_at
                FROM qd_strategies_trading
                WHERE user_id = %s
                ORDER BY updated_at DESC, id DESC
                """,
                (user_id,),
            )
            strategies = cur.fetchall() or []

            cur.execute(
                """
                SELECT COUNT(*) AS count,
                       COALESCE(SUM(COALESCE(unrealized_pnl, 0)), 0) AS unrealized_pnl
                FROM qd_strategy_positions
                WHERE user_id = %s AND position_state = 'open' AND size <> 0
                """,
                (user_id,),
            )
            position_summary = cur.fetchone() or {}

            cur.execute(
                f"""
                SELECT COUNT(*) AS count
                FROM {STRATEGY_ROWS}
                WHERE user_id = %s AND status IN ({",".join(["%s"] * len(ACTIVE_STRATEGY))})
                """,
                (user_id, *ACTIVE_STRATEGY),
            )
            pending_summary = cur.fetchone() or {}

            cur.execute(
                """
                SELECT COUNT(*) AS count
                FROM qd_agent_paper_orders
                WHERE user_id = %s
                """,
                (user_id,),
            )
            paper_summary = cur.fetchone() or {}
            cur.close()
    except Exception as exc:
        logger.error(f"agent_v1/runtime overview failed: {exc}", exc_info=True)
        return error(500, "runtime overview failed", http=500)

    running = [s for s in strategies if str(s.get("status") or "").lower() == "running"]
    counts = {
        "strategies_total": len(strategies),
        "running_total": len(running),
        "running_live": sum(1 for s in running if str(s.get("execution_mode") or "").lower() == "live"),
        "running_signal_mode": sum(1 for s in running if str(s.get("execution_mode") or "").lower() == "signal"),
        "positions": int(position_summary.get("count") or 0),
        "pending_orders": int(pending_summary.get("count") or 0),
        "agent_paper_orders": int(paper_summary.get("count") or 0),
    }

    items = []
    for row in running[:50]:
        items.append({
            "id": row.get("id"),
            "name": row.get("strategy_name"),
            "type": row.get("strategy_type"),
            "execution_mode": row.get("execution_mode"),
            "market": row.get("market_category"),
            "symbol": row.get("symbol"),
            "timeframe": row.get("timeframe"),
            "market_type": row.get("market_type"),
            "initial_capital": row.get("initial_capital"),
            "updated_at": row.get("updated_at"),
        })

    return envelope({
        "counts": counts,
        "unrealized_pnl": float(position_summary.get("unrealized_pnl") or 0),
        "running_strategies": items,
    })


@agent_v1_bp.route("/strategies/<int:strategy_id>/start", methods=["POST"])
@agent_required(SCOPE_T)
def start_strategy(strategy_id: int):
    """Start the saved deployment without overriding its account or execution mode."""
    from app import get_trading_executor

    body, err = get_json_or_400()
    if err:
        return err
    mode = body.get("mode")
    if mode not in ("signal", "live") or set(body) - {"mode", "confirm_live_trading"}:
        return error(400, "Specify the saved mode (signal or live) and no deployment overrides")
    user_id = current_user_id()
    row = _strategy_service.get_strategy(strategy_id, user_id=user_id)
    if not row:
        return error(404, "Strategy not found", http=404)
    if mode != row.get("execution_mode") or row.get("status") != "stopped":
        return error(409, "Check deployment mode and stopped status before starting", http=409)
    if mode == "live":
        if paper_only() or body.get("confirm_live_trading") is not True:
            return error(403, "A live token and confirm_live_trading=true are required", http=403)
        if not is_live_trading_enabled() or not agent_live_trading_enabled():
            return error(403, "Agent live trading is disabled", http=403)
        if row.get("market_category") == "Futures":
            return error(400, "strategyV2.liveMarketUnsupported")
    manifest = (row.get("trading_config") or {}).get("strategy_manifest")
    if row.get("strategy_type") != "StrategyV2" or not isinstance(manifest, dict) or not manifest.get("markets"):
        return error(409, "Save a Strategy V2 deployment before starting", http=409)
    denied = manifest_error(manifest)
    if denied:
        return denied
    result = dispatch_strategy_start(
        strategy_id, user_id, service=_strategy_service, executor_factory=get_trading_executor,
        expected_deployment=row,
    )
    if result.status_code >= 400:
        return error(result.status_code, result.message, details=result.details, http=result.status_code)
    receipt = {"strategy_id": strategy_id, "status": result.status, "execution_mode": mode}
    if result.command_id:
        receipt["command_id"] = result.command_id
    return envelope(receipt, message=result.message, status=result.status_code)


def _log_message(value):
    message = redact_secrets(str(value or "")[:2048])
    message = re.sub(r"(?i)https?://\S+|qd_agent_[a-z0-9_-]+", "<redacted>", message)
    if re.search(r"(?i)api[_-]?key|secret|passphrase|password|bearer|signature|token|authorization|private[_-]?key", message):
        return "<redacted>"
    return message


@agent_v1_bp.route("/strategies/<int:strategy_id>/logs", methods=["GET"])
@agent_required(SCOPE_R)
def strategy_logs(strategy_id: int):
    user_id = current_user_id()
    row = _strategy_service.get_strategy(strategy_id, user_id=user_id)
    if not row:
        return error(404, "Strategy not found", http=404)
    manifest = (row.get("trading_config") or {}).get("strategy_manifest")
    if manifest:
        denied = manifest_error(manifest)
        if denied:
            return denied
    elif not market_allowed("*") or not instrument_allowed("*"):
        return error(403, "Unscoped logs require unrestricted read access", http=403)
    limit = clip_int(request.args.get("limit"), default=50, lo=1, hi=500)
    after = clip_int(request.args.get("after_id"), default=0, lo=0, hi=2**63 - 1)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT l.id, l.level, l.timestamp, left(l.message, 2048) AS message
            FROM qd_strategy_logs l JOIN qd_strategies_trading s ON s.id = l.strategy_id
            WHERE s.user_id = %s AND l.strategy_id = %s AND l.id > %s
            ORDER BY l.id DESC LIMIT %s
            """, (user_id, strategy_id, after, limit),
        )
        rows = cur.fetchall()
        cur.close()
    return envelope([{**item, "message": _log_message(item.get("message"))} for item in rows])


@agent_v1_bp.route("/strategies/<int:strategy_id>/stop", methods=["POST"])
@agent_required(SCOPE_T)
def stop_strategy(strategy_id: int):
    """Submit a stop command; pending dispatch is not a confirmed stop."""
    user_id = current_user_id()
    strategy = _strategy_service.get_strategy(strategy_id, user_id=user_id)
    if not strategy:
        return error(404, "Strategy not found", http=404)

    if str(strategy.get("strategy_type") or "") == "PromptBasedStrategy":
        return error(400, "PromptBasedStrategy is not supported in local runtime")

    try:
        from app import get_trading_executor

        result = get_trading_executor().stop_strategy_with_policy(strategy_id, close_positions=False)
    except Exception:
        logger.exception("Agent strategy stop dispatch failed for %s", strategy_id)
        return error(503, "Strategy stop dispatch failed", retriable=True, http=503)
    if not result.get("success"):
        return error(409, "Strategy stop failed", details=result, http=409)
    status = str(result.get("status") or "")
    if status not in {"stopped", "stopping"}:
        return error(502, "Unexpected stop command status", http=502)
    if status == "stopped":
        _strategy_service.update_strategy_status(strategy_id, "stopped", user_id=user_id)
    return envelope({"strategy_id": strategy_id, **result, "executor_stopped": status == "stopped"},
                    message=status, status=202 if status == "stopping" else 200)


@agent_v1_bp.route("/strategies/<int:strategy_id>/commands/<int:command_id>", methods=["GET"])
@agent_required(SCOPE_R)
def get_strategy_command(strategy_id: int, command_id: int):
    if not _strategy_service.get_strategy(strategy_id, user_id=current_user_id()):
        return error(404, "Strategy not found", http=404)
    from app import get_trading_executor

    result = get_trading_executor().get_command_status(strategy_id, command_id)
    if result is None:
        return error(404, "Command not found", http=404)
    return envelope({"strategy_id": strategy_id, **result})
