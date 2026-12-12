"""Administrative fundamental preparation endpoints."""
from flask import jsonify, request, g

from app.routes.factors import factors_blp
from app.services.fundamental_sync import start_job, set_schedule, market_status, market_progress
from app.utils.auth import login_required, admin_required


def invoke(fn):
    try:
        if request.method == 'POST':
            payload = request.get_json(silent=True)
            if payload is not None and not isinstance(payload, dict):
                raise ValueError('fundamentalSync.invalidPolicy')
        return jsonify(code=1, msg='success', data=fn())
    except ValueError as exc:
        return jsonify(code=0, msg=str(exc), data=None), 400


@factors_blp.route('/fundamentals/market/<market>', methods=['GET'])
@login_required
@admin_required
def market_fundamentals(market):
    if request.args.get('progress_only') == 'true':
        return invoke(lambda: dict(job=market_progress(market)))
    fields = request.args.get('fields')
    def load():
        from app.services.market.names import request_localized_names
        result = market_status(g.user_id, market, fields.split(',') if fields else None,
            request.args.get('as_of'), request.args.get('mode'), request.args.get('page', 1),
            request.args.get('page_size', 20), request.args.get('only_missing') == 'true')
        result['coverage']['items'] = request_localized_names(result['coverage']['items'])
        return result
    return invoke(load)


@factors_blp.route('/fundamentals/market/<market>/sync', methods=['POST'])
@login_required
@admin_required
def sync_market_fundamentals(market):
    payload = request.get_json(silent=True) or {}
    return invoke(lambda: start_job(g.user_id, mode=payload.get('mode', 'history'),
        fields=payload.get('fields'), retry_job=payload.get('retry_job'),
        incremental=payload.get('incremental', True), market=market, auto_update=payload.get('auto_update', False), include_new=payload.get('include_new',True)))


@factors_blp.route('/fundamentals/market/<market>/schedule', methods=['POST'])
@login_required
@admin_required
def schedule_market_fundamentals(market):
    payload = request.get_json(silent=True) or {}
    return invoke(lambda: set_schedule(g.user_id, None, payload.get('enabled'),
        payload.get('mode', 'history'), payload.get('fields'), market=market, include_new=payload.get('include_new',False)))


@factors_blp.route('/fundamentals/market/<market>/cancel', methods=['POST'])
@login_required
@admin_required
def cancel_market_fundamentals(market):
    from app.services.fundamental_sync import cancel_market
    return invoke(lambda: cancel_market(market))
