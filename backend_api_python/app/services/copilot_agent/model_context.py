"""Explicit model routing for background research, without HTTP globals."""
from contextlib import contextmanager
from contextvars import ContextVar

_selection = ContextVar('copilot_model_selection', default=None)


def selection():
    return _selection.get()


def resolve(model, channel_id=None, reasoning=None):
    from app.services.ai_token_catalog import load_catalog
    from app.services.ai_reasoning import normalize_reasoning
    config = load_catalog()
    channel = next((c for c in config['channels'] if c.get('enabled') and
                    c['id'] == (channel_id or config['selected_channel'])), None)
    model = model or (channel or {}).get('default_model')
    item = next((m for m in (channel or {}).get('models', []) if m['id'] == model
                 and m.get('enabled') and m.get('usage_verified')), None)
    if not item:
        raise ValueError('ai_model_unavailable')
    capability = normalize_reasoning(item.get('reasoning'), channel.get('provider'))
    if reasoning and (not capability or reasoning not in capability['options']):
        raise ValueError('ai_reasoning_unavailable')
    return {'model': model, 'channel': channel, 'catalog': config, 'reasoning': reasoning}


@contextmanager
def model_context(model, channel_id, reasoning=None):
    token = _selection.set(resolve(model, channel_id, reasoning))
    try:
        yield
    finally:
        _selection.reset(token)
