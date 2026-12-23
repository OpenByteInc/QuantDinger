"""Request-local, administrator-approved model selection for interactive AI."""
import re
from flask import g, has_request_context, jsonify, request

from app.services.ai_token_catalog import load_catalog
from app.services.ai_reasoning import normalize_reasoning


MODEL_PATHS = frozenset({
    '/api/backtest/review',
    '/api/ai/chat/message', '/api/ai/chat/message/stream',
    '/api/ai/agent/intent', '/api/indicator/aiGenerate',
    '/api/strategies/ai-workspace/turn', '/api/strategies/generate', '/api/fast-analysis/analyze',
    '/api/factors/custom/generate', '/api/strategies/review-report',
})


def available_models():
    config = load_catalog()
    channel = next((c for c in config['channels']
                    if c['id'] == config['selected_channel'] and c.get('enabled')), {})
    return config, channel


def requested_model():
    from app.services.copilot_agent.model_context import selection
    if selection():
        return selection()['model']
    return getattr(g, 'ai_selected_model', None) if has_request_context() else None


def init_ai_model_selection(app):
    @app.before_request
    def select_model():
        share_draft = re.fullmatch(r'/api/community/indicators/[0-9]+/share-draft', request.path)
        if request.method != 'POST' or (request.path not in MODEL_PATHS and not share_draft):
            return None
        data = request.get_json(silent=True)
        model = data.get('model') if isinstance(data, dict) else None
        reasoning = data.get('reasoning_choice') if isinstance(data, dict) else None
        if model in (None, ''):
            if reasoning not in (None, ''):
                return jsonify(code=0, msg='ai_reasoning_unavailable', data=None), 400
            return None
        if not isinstance(model, str) or len(model) > 200:
            return jsonify(code=0, msg='ai_model_unavailable', data=None), 400
        config, channel = available_models()
        selected = next((m for m in channel.get('models', [])
                         if m['id'] == model and m.get('enabled') and m.get('usage_verified')), None)
        if not selected:
            return jsonify(code=0, msg='ai_model_unavailable', data=None), 400
        if reasoning not in (None, ''):
            capability = normalize_reasoning(selected.get('reasoning'), channel.get('provider'))
            if not isinstance(reasoning, str) or not capability or reasoning not in capability['options']:
                return jsonify(code=0, msg='ai_reasoning_unavailable', data=None), 400
            g.ai_reasoning_choice = reasoning
        # Share the exact configuration snapshot with billing. Routing remains
        # available when billing is off, without re-enabling metering.
        g.ai_selected_model = model
        g.ai_selected_channel = channel
        g.ai_meter_catalog = config
        return None
