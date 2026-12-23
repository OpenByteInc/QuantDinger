"""Authenticated backtest conversations and confirmed offline experiments."""
from flask import g, jsonify, request
from app.routes.backtest_center import backtest_center_blp
from app.services.backtest_review import BacktestReviewService
from app.utils.auth import login_required
from app.utils.logger import get_logger
from app.utils.public_errors import public_error_message

logger = get_logger(__name__)
_ERRORS = frozenset({
    'backtestChat.invalidRequest', 'backtestChat.runUnavailable', 'backtestChat.historyUnavailable',
    'backtestChat.sameRun', 'backtestChat.contextTooLarge', 'backtestChat.experimentUnavailable',
    'reviewChat.limit',
})


def identifiers(data):
    values = []
    for key in ('run_id', 'comparison_run_id', 'parent_report_id', 'report_id'):
        raw = data.get(key, 0)
        if isinstance(raw, bool) or not str(raw).isdigit():
            raise ValueError('backtestChat.invalidRequest')
        value = int(raw)
        if value < 0 or value > 2147483647:
            raise ValueError('backtestChat.invalidRequest')
        values.append(value)
    if not values[0]:
        raise ValueError('backtestChat.runUnavailable')
    return values


@backtest_center_blp.route('/review', methods=['POST'])
@login_required
def review_backtest():
    """Analyze saved backtests; ignores client code, results and conversation history."""
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('backtestChat.invalidRequest')
        run_id, comparison, parent, _ = identifiers(data)
        message = data.get('message')
        if not isinstance(message, str) or not message.strip() or len(message) > 6000:
            raise ValueError('backtestChat.invalidRequest')
        report = BacktestReviewService().review(user_id=int(g.user_id), run_id=run_id,
            comparison_run_id=comparison, parent_report_id=parent, message=message.strip(),
            language=str(data.get('language') or 'en-US'), research_job_id=str(data.get('research_job_id') or '')[:64])
        return jsonify(code=1, msg='success', data=report)
    except ValueError as exc:
        return jsonify(code=0, msg=public_error_message(exc, _ERRORS, 'backtestChat.failed'), data=None), 400
    except Exception:
        logger.exception('Backtest review failed')
        return jsonify(code=0, msg='backtestChat.failed', data=None), 500


@backtest_center_blp.route('/review/history', methods=['GET'])
@login_required
def backtest_review_history():
    """List or retrieve analysis for the authenticated owner and exact run pair."""
    try:
        run_id, comparison, _, report_id = identifiers(request.args)
        result = BacktestReviewService().history(int(g.user_id), run_id, comparison, report_id)
        return jsonify(code=1, msg='success', data=result)
    except ValueError as exc:
        return jsonify(code=0, msg=public_error_message(exc, _ERRORS, 'backtestChat.historyUnavailable'), data=None), 400
    except Exception:
        logger.exception('Backtest review history failed')
        return jsonify(code=0, msg='backtestChat.historyUnavailable', data=None), 500


@backtest_center_blp.route('/review/experiment', methods=['GET', 'POST'])
@login_required
def start_backtest_experiment():
    """Confirm one server-validated proposal; never accepts client code or parameters."""
    try:
        data = dict(request.args) if request.method == 'GET' else request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('backtestChat.invalidRequest')
        run_id, comparison, _, report_id = identifiers(data)
        experiment_id = data.get('experiment_id')
        if not report_id or not isinstance(experiment_id, str) or len(experiment_id) != 16:
            raise ValueError('backtestChat.invalidRequest')
        from app.services.backtest_research import submit_experiment, find_experiment
        action = find_experiment if request.method == 'GET' else submit_experiment
        result = action(int(g.user_id), run_id, comparison, report_id, experiment_id)
        return jsonify(code=1, msg='success', data=result), 200 if request.method == 'GET' else 202
    except ValueError as exc:
        return jsonify(code=0, msg=public_error_message(exc, _ERRORS, 'backtestChat.experimentFailed'), data=None), 400
    except Exception:
        logger.exception('Backtest experiment submission failed')
        return jsonify(code=0, msg='backtestChat.experimentFailed', data=None), 500
