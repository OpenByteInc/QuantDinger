"""Admin-owned channel catalogue. Credentials remain encrypted at rest."""
import copy
import json
import os
import re
from urllib.parse import urlsplit

from app.utils.db import get_db_connection
from app.services.local_models import is_ollama_base
from app.services.ai_token_pricing import MeteringError, RATE_KEYS, CACHE_KEYS, decimal_value

DEFAULT_CONFIG = {'selected_channel': '', 'channels': [],
                  'run_budget': '50', 'max_attempts': 8,
                  'credits_per_usd': '0', 'markup': '1', 'payment_fee_percent': '0'}
PROVIDERS = {'openrouter', 'openai', 'google', 'deepseek', 'grok', 'atlascloud', 'custom', 'ollama', 'minimax', 'litellm'}


def load_catalog():
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT revision, config FROM qd_ai_meter_config WHERE id = 1')
        row = cur.fetchone()
    if not row:
        raise MeteringError('meter_schema_not_ready')
    data = row['config']
    if isinstance(data, str):
        data = json.loads(data)
    return {**{k: copy.deepcopy(data.get(k, v)) for k, v in DEFAULT_CONFIG.items()}, 'revision': row['revision']}


def public_catalog(config):
    result = copy.deepcopy(config)
    for channel in result['channels']:
        channel.pop('api_key', None)
        channel['has_key'] = bool(channel.pop('encrypted_key', '')) or bool(os.getenv(channel.get('key_env') or '', '').strip())
    return result


def keyless_local_channel(channel):
    return channel.get('provider') == 'ollama' or (
        channel.get('provider') == 'custom' and is_ollama_base(channel.get('base_url') or '')
        and urlsplit(channel['base_url']).hostname not in {'localhost', '127.0.0.1', '::1'}
    )


def validate_channel_connection(channel):
    provider = channel.get('provider')
    if provider not in PROVIDERS:
        raise MeteringError('invalid_provider')
    base_url = channel.get('base_url', '')
    if not isinstance(base_url, str):
        raise MeteringError('invalid_channel_url')
    native_litellm = provider == 'litellm' and not base_url
    if not native_litellm and (base_url != base_url.strip() or any(ord(c) < 32 for c in base_url)):
        raise MeteringError('invalid_channel_url')
    url = urlsplit(base_url)
    if not native_litellm and (url.scheme not in {'https', 'http'} or not url.hostname or url.username or url.password or url.query or url.fragment):
        raise MeteringError('invalid_channel_url')
    if provider == 'ollama' and not is_ollama_base(base_url):
        raise MeteringError('invalid_ollama_url')
    if url.scheme == 'http' and url.hostname not in {'localhost', '127.0.0.1', '::1'}:
        if provider not in {'ollama', 'custom'} or not is_ollama_base(base_url):
            raise MeteringError('https_required')
    if keyless_local_channel(channel) and (channel.get('api_key') or channel.get('key_env')):
        raise MeteringError('local_api_key_not_allowed')
    return base_url.rstrip('/')


def validate_catalog(data):
    if not isinstance(data, dict):
        raise MeteringError('invalid_catalog')
    if 'mode' in data or 'pilot_users' in data:
        raise MeteringError('obsolete_meter_mode')
    if not 1 <= int(data.get('max_attempts', 8)) <= 30:
        raise MeteringError('invalid_attempt_limit')
    if not 0 < decimal_value(data.get('run_budget', '50')) <= 10000:
        raise MeteringError('invalid_run_budget')
    for key in ('credits_per_usd', 'markup', 'payment_fee_percent'):
        decimal_value(data.get(key, DEFAULT_CONFIG[key]))
    if decimal_value(data.get('markup', '1')) < 1 or decimal_value(data.get('payment_fee_percent', '0')) >= 100:
        raise MeteringError('invalid_pricing_assumption')
    channels = data.get('channels', [])
    if not isinstance(channels, list) or len(channels) > 30:
        raise MeteringError('invalid_channels')
    ids, endpoints = set(), set()
    for channel in channels:
        if not isinstance(channel, dict):
            raise MeteringError('invalid_channel')
        cid = channel.get('id', '')
        if not re.fullmatch(r'[a-zA-Z0-9_-]{1,60}', cid) or cid in ids:
            raise MeteringError('invalid_channel_id')
        ids.add(cid)
        base = validate_channel_connection(channel)
        if base in endpoints:
            raise MeteringError('duplicate_channel_endpoint')
        endpoints.add(base)
        channel['base_url'] = base
        if channel.get('key_env') and not re.fullmatch(r'[A-Z][A-Z0-9_]*_API_KEY', channel['key_env']):
            raise MeteringError('invalid_key_reference')
        models = channel.get('models', [])
        if not isinstance(models, list) or len(models) > 500:
            raise MeteringError('invalid_models')
        names = set()
        for model in models:
            if not isinstance(model, dict):
                raise MeteringError('invalid_model')
            name = model.get('id', '')
            if not isinstance(name, str) or not 1 <= len(name) <= 200 or name in names:
                raise MeteringError('invalid_model')
            names.add(name)
            model.pop('cache_not_applicable', None)
            if not isinstance(model.get('rates'), dict):
                raise MeteringError('invalid_model_rate', {'channel': cid, 'model': name, 'field': 'input'})
            for key in RATE_KEYS:
                value = model.get('rates', {}).get(key)
                missing = value is None or (isinstance(value, str) and not value.strip())
                if key in CACHE_KEYS and missing:
                    model['rates'][key] = None
                    continue
                if model.get('enabled') or not missing:
                    try:
                        decimal_value(value)
                    except MeteringError:
                        raise MeteringError('missing_model_rate' if missing else 'invalid_model_rate',
                                            {'channel': cid, 'model': name, 'field': key}) from None
            for key in ('max_input', 'max_output'):
                if not model.get('enabled') and model.get(key) in (None, ''):
                    continue
                if type(model.get(key)) is not int or not 1 <= model[key] <= 2_000_000:
                    raise MeteringError('invalid_model_limit')
            if model.get('enabled') and not model.get('usage_verified'):
                raise MeteringError('model_usage_not_verified')
        default = channel.get('default_model')
        if default and default not in names:
            raise MeteringError('default_model_not_in_catalog')
    selected = next((c for c in channels if c['id'] == data.get('selected_channel')), None)
    if data.get('selected_channel'):
        if not selected or not selected.get('enabled'):
            raise MeteringError('select_enabled_channel')
        default = next((m for m in selected['models'] if m['id'] == selected.get('default_model')), None)
        if not default or not default.get('enabled') or not default.get('usage_verified'):
            raise MeteringError('select_verified_model')


def save_catalog(payload):
    from app.utils.credential_crypto import encrypt_credential_blob
    if 'mode' in payload or 'pilot_users' in payload:
        raise MeteringError('obsolete_meter_mode')
    data = {k: copy.deepcopy(payload.get(k, v)) for k, v in DEFAULT_CONFIG.items()}
    validate_catalog(data)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT revision, config FROM qd_ai_meter_config WHERE id = 1 FOR UPDATE')
        row = cur.fetchone()
        if not row or row['revision'] != payload.get('revision'):
            raise MeteringError('catalog_revision_conflict')
        old = row['config']
        if isinstance(old, str):
            old = json.loads(old)
        previous = {c['id']: c for c in old.get('channels', [])}
        for channel in data['channels']:
            channel.pop('encrypted_key', None)
            channel.pop('has_key', None)
            key = channel.pop('api_key', '')
            if key:
                channel['encrypted_key'] = encrypt_credential_blob(str(key))
            elif channel['id'] in previous and not keyless_local_channel(channel):
                channel['encrypted_key'] = previous[channel['id']].get('encrypted_key', '')
        cur.execute('UPDATE qd_ai_meter_config SET config = ?::jsonb, revision = revision + 1, updated_at = NOW() WHERE id = 1 RETURNING revision',
                    (json.dumps(data),))
        data['revision'] = cur.fetchone()['revision']
        db.commit()
    return public_catalog(data)


def channel_key(channel):
    if keyless_local_channel(channel):
        return ''
    from app.utils.credential_crypto import decrypt_credential_blob
    if channel.get('encrypted_key'):
        return decrypt_credential_blob(channel['encrypted_key'])
    return os.getenv(channel.get('key_env', ''), '')


def runtime_catalog():
    import os
    if os.getenv('BILLING_ENABLED', 'false').lower() not in {'true', '1', 'yes'}:
        return None
    from app.services.copilot_agent.model_context import selection
    if selection():
        return selection()['catalog']
    from flask import g, has_request_context
    if has_request_context():
        if not hasattr(g, 'ai_meter_catalog'):
            g.ai_meter_catalog = load_catalog()
        return g.ai_meter_catalog
    return load_catalog()


def selected_channel():
    from app.services.copilot_agent.model_context import selection
    if selection():
        return selection()['channel']
    from flask import g, has_request_context
    if has_request_context() and getattr(g, 'ai_selected_channel', None):
        return g.ai_selected_channel
    # Routing is independent of charging. Reuse the request snapshot even when
    # billing is disabled so defaults and explicit choices use the same channel.
    if has_request_context():
        if not hasattr(g, 'ai_meter_catalog'):
            g.ai_meter_catalog = load_catalog()
        config = g.ai_meter_catalog
    else:
        config = load_catalog()
    return next((c for c in config['channels'] if c['id'] == config['selected_channel'] and c.get('enabled')), None)


def user_pricing(user_id):
    config = runtime_catalog()
    if not config:
        return {'unit': 'million_tokens', 'mode': 'disabled'}
    channel = next((c for c in config['channels'] if c['id'] == config['selected_channel'] and c.get('enabled')), {})
    return {'unit': 'million_tokens', 'mode': 'enforced', 'budget': config['run_budget'],
            'revision': config['revision'], 'channel': channel.get('id'),
            'models': [{'id': m['id'], 'rates': m['rates']} for m in channel.get('models', []) if m.get('enabled')]}
