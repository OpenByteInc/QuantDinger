"""Runtime overview and strategy control endpoints for Agent Gateway."""
from __future__ import annotations

from app.routes.agent_v1 import agent_v1_bp
from app.routes.agent_v1._helpers import envelope, error
from app.services.strategy import StrategyService
from app.utils.agent_auth import SCOPE_R, SCOPE_T, agent_required, current_user_id
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)
_strategy_service = StrategyService()


@agent_v1_bp.route("/runtime/overview", methods=["GET"])
@agent_required(SCOPE_R)
def runtime_overview():
    """Compact tenant runtime overview for external agents."""
    user_id = current_user_id()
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
                WHERE user_id = %s
                """,
                (user_id,),
            )
            position_summary = cur.fetchone() or {}

            cur.execute(
                """
                SELECT COUNT(*) AS count
                FROM pending_orders
                WHERE user_id = %s
                  AND status IN ('pending', 'processing', 'submitted', 'syncing')
                """,
                (user_id,),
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
        return error(500, "runtime overview failed", details=str(exc), http=500)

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
