"""Read-only portfolio snapshots for the calling tenant."""
from __future__ import annotations

from flask import request
from app.services.asset_overview.storage import load, manual_rows
from app.utils.agent_auth import SCOPE_R, agent_required, current_user_id, instrument_allowed, market_allowed
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

from . import agent_v1_bp
from ._helpers import envelope, error

logger = get_logger(__name__)


@agent_v1_bp.route("/portfolio/positions", methods=["GET"])
@agent_required(SCOPE_R)
def positions():
    """Manual portfolio positions for the calling tenant."""
    try:
        uid = current_user_id()
        if request.args.get("view") == "overview":
            if not market_allowed("*") or not instrument_allowed("*"):
                return error(403, "cross-market snapshot requires unrestricted read access", http=403)
            return envelope(load(uid, agent=True))
        return envelope(manual_rows(uid))
    except Exception as exc:
        logger.error(f"agent_v1/portfolio failed: {exc}", exc_info=True)
        return error(500, "portfolio query failed", http=500)


@agent_v1_bp.route("/portfolio/paper-orders", methods=["GET"])
@agent_required(SCOPE_R)
def paper_orders():
    """List recent paper orders the agent has submitted (per tenant)."""
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT order_uid, market, symbol, side, order_type, qty,
                       limit_price, fill_price, fill_value, status, note, created_at
                FROM qd_agent_paper_orders
                WHERE user_id = %s
                ORDER BY id DESC LIMIT 200
                """,
                (current_user_id(),),
            )
            rows = cur.fetchall() or []
            cur.close()
        return envelope(rows)
    except Exception as exc:
        logger.error(f"agent_v1/paper_orders failed: {exc}", exc_info=True)
        return error(500, "paper orders query failed", http=500)
