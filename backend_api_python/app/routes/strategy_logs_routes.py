"""Strategy runtime log routes."""
from flask import g, jsonify, request

from app.routes.strategy_blueprint import strategy_blp
from app.routes.strategy_services import get_strategy_service
from app.services.pending_orders.error_classification import classify_strategy_exchange_log
from app.utils.auth import login_required
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.utils.strategy_runtime_logs import parse_market_data_log

try:
    from psycopg2.errors import UndefinedTable as PgUndefinedTable
except Exception:  # pragma: no cover
    PgUndefinedTable = None  # type: ignore


logger = get_logger(__name__)


def normalize_strategy_log_level(level: str, message: str) -> str:
    """Keep expected strategy-policy rejections out of the error bucket."""
    normalized = str(level or "info").strip().lower()
    if normalized == "warn":
        normalized = "warning"
    if "strategyV2.directionModeViolation:" in str(message or ""):
        return "warning"
    return normalized


@strategy_blp.route('/strategies/logs', methods=['GET'])
@login_required
def get_strategy_logs():
    """Get strategy running logs."""
    try:
        user_id = g.user_id
        strategy_id = request.args.get('id')
        limit = max(1, min(request.args.get('limit', 200, type=int), 500))
        after_id = max(0, request.args.get('after_id', 0, type=int))
        if not strategy_id:
            return jsonify({'code': 0, 'msg': 'Strategy ID required'})

        st = get_strategy_service().get_strategy(int(strategy_id), user_id=user_id)
        if not st:
            return jsonify({'code': 0, 'msg': 'Strategy not found'}), 404

        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT id, strategy_id, level, message, timestamp, repeat_count, last_seen_at
                FROM qd_strategy_logs
                WHERE strategy_id = ? AND id > ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (int(strategy_id), after_id, limit)
            )
            rows = cur.fetchall() or []
            cur.close()

        out = []
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            rr = dict(r)
            msg = str(rr.get('message') or '')
            if msg.startswith('tick price=') or msg.startswith('tick price '):
                continue
            rr['level'] = normalize_strategy_log_level(rr.get('level'), msg)
            market_data_error = parse_market_data_log(msg)
            if market_data_error:
                rr['event_type'] = 'market_data_unavailable'
                rr['market_data_error'] = market_data_error
                rr['message'] = str(
                    market_data_error.get('message') or 'No usable market data is available.'
                )
            else:
                exchange_error = classify_strategy_exchange_log(msg)
                if exchange_error:
                    rr['event_type'] = 'exchange_error'
                    rr['exchange_error'] = exchange_error
            ts = rr.get('timestamp')
            if ts is not None:
                from app.utils.timeutil import to_utc_iso
                iso = to_utc_iso(ts)
                rr['timestamp'] = iso if iso is not None else str(ts)
                rr['last_seen_at'] = to_utc_iso(rr.get('last_seen_at')) if rr.get('last_seen_at') else None
            out.append(rr)
        # Already ORDER BY id DESC; newest first for the UI log panel.
        return jsonify({'code': 1, 'msg': 'success', 'data': out,
                        'last_id': max((int(row['id']) for row in rows), default=after_id)})
    except Exception as e:
        if PgUndefinedTable is not None and isinstance(e, PgUndefinedTable):
            return jsonify({'code': 1, 'msg': 'success', 'data': []})
        el = str(e).lower()
        if 'qd_strategy_logs' in el and ('does not exist' in el or 'no such table' in el):
            return jsonify({'code': 1, 'msg': 'success', 'data': []})
        logger.error(f"get_strategy_logs failed: {str(e)}")
        return jsonify({'code': 0, 'msg': str(e)}), 500
