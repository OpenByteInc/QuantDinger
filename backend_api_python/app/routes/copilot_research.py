"""Tenant-scoped master-agent tasks; no live trading capabilities."""
from flask import g, jsonify, request
from app.openapi.blueprint import HumanBlueprint
from app.utils.auth import login_required
from app.utils.public_errors import public_error_message

_ERRORS = frozenset({
    'researchTask.invalid', 'researchTask.notFound', 'researchTask.conflict',
    'researchTask.limit', 'researchTask.workerRequired', 'backtestChat.runUnavailable',
    'ai_model_unavailable', 'ai_reasoning_unavailable',
})
from app.services.copilot_agent import service, store

blp = HumanBlueprint('copilot_research', __name__)


@blp.route('/research-tasks', methods=['POST'])
@blp.doc(security=[{'HumanJWT': []}], parameters=[{
    'in': 'header', 'name': 'Idempotency-Key', 'required': True,
    'schema': {'type': 'string', 'minLength': 8, 'maxLength': 80},
}], requestBody={'required': True, 'content': {'application/json': {'schema': {
    'type': 'object', 'required': ['run_id', 'goal'], 'properties': {
        'run_id': {'type': 'integer', 'minimum': 1},
        'goal': {'type': 'string', 'minLength': 1, 'maxLength': 4000},
        'validate': {'type': 'boolean', 'default': False},
        'budget': {'type': 'number', 'minimum': 0, 'exclusiveMinimum': True, 'maximum': 10000, 'default': 200},
        'model': {'type': 'string', 'maxLength': 200},
        'reasoning_choice': {'type': 'string', 'maxLength': 30},
        'language': {'type': 'string', 'maxLength': 20},
    },
}}}}, responses={202: {'description': 'Persisted research task; scheduler recovers deferred dispatch'}})
@login_required
def start_research():
    """Create an idempotent, bounded research task from an owned saved backtest."""
    try:
        result = service.start(int(g.user_id), request.get_json(silent=True), request.headers.get('Idempotency-Key'))
        return jsonify(code=1, msg='success', data=result), 202
    except ValueError as exc:
        return jsonify(code=0, msg=public_error_message(exc, _ERRORS, 'researchTask.invalid'), data=None), 400


@blp.route('/research-tasks', methods=['GET'])
@login_required
def list_research():
    """List the owner's latest 30 tasks without starting work."""
    return jsonify(code=1, msg='success', data=[service.public(row) for row in store.recent(int(g.user_id))])


@blp.route('/research-tasks/<task_id>', methods=['GET'])
@login_required
def get_research(task_id):
    """Read persisted task progress, reports and experiment artifacts."""
    row = store.get(task_id, int(g.user_id))
    if not row:
        return jsonify(code=0, msg='researchTask.notFound', data=None), 404
    return jsonify(code=1, msg='success', data=service.public(row))


@blp.route('/research-tasks/<task_id>/cancel', methods=['POST'])
@login_required
def cancel_research(task_id):
    """Cancel future steps and cooperatively cancel the owned child experiment."""
    try:
        return jsonify(code=1, msg='success', data=service.cancel(task_id, int(g.user_id)))
    except ValueError as exc:
        return jsonify(code=0, msg=public_error_message(exc, _ERRORS, 'researchTask.notFound'), data=None), 404


@blp.route('/research-tasks/<task_id>/approve', methods=['POST'])
@blp.doc(security=[{'HumanJWT': []}], requestBody={'required': True, 'content': {'application/json': {'schema': {
    'type': 'object', 'required': ['approval_token'], 'properties': {'approval_token': {'type': 'string'}}}}}},
    responses={200: {'description': 'Approve only the persisted proposal; repeated approval is idempotent'}})
@login_required
def approve_research(task_id):
    """Approve the exact offline experiment displayed in the conversation."""
    try:
        payload = request.get_json(silent=True) or {}
        row = store.approve(task_id, int(g.user_id), payload.get('approval_token') if isinstance(payload, dict) else None)
        service.dispatch(task_id, int(g.user_id))
        return jsonify(code=1, msg='success', data=service.public(row))
    except ValueError as exc:
        return jsonify(code=0, msg=public_error_message(exc, _ERRORS, 'researchTask.notFound'), data=None), 404
