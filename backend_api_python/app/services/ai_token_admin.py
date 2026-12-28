"""Read-only discovery and tenant-scoped token statements."""
import requests

from app.utils.db import get_db_connection
from app.services.ai_token_catalog import load_catalog, channel_key, keyless_local_channel, validate_channel_connection
from app.services.local_models import LOCAL_BASES, LOOPBACK_HOSTS, in_container, is_ollama_base, local_get, ollama_base_url
from app.services.ai_reasoning import discover_reasoning
from app.services.ai_model_limits import compatible_output_limit
from app.services.ai_token_pricing import MeteringError, RATE_KEYS, MILLION, decimal_value, recommend_rates


def model_metadata(row, provider, assumptions):
    """Normalize advertised prices only when the source unit is explicit."""
    costs = {key: None for key in RATE_KEYS}
    limits = {'max_input': None, 'max_output': None}
    json_mode = False

    def limit(key, value):
        if type(value) is int and 0 < value <= 2_000_000:
            limits[key] = value

    def cost(key, value, unit):
        if value is None or unit not in ('token', 'million_tokens'):
            return
        try:
            costs[key] = format((decimal_value(value) * (MILLION if unit == 'token' else 1)).normalize(), 'f')
        except MeteringError:
            pass

    top = row.get('top_provider') or {}
    if not isinstance(top, dict):
        top = {}
    limit('max_input', row.get('inputTokenLimit', top.get('context_length') or row.get('context_length') or row.get('context_window')))
    limit('max_output', row.get('outputTokenLimit', top.get('max_completion_tokens') or row.get('max_output_tokens')))
    pricing = row.get('pricing')
    if isinstance(pricing, dict):
        unit = 'token' if provider == 'openrouter' else pricing.get('unit')
        if str(pricing.get('currency', 'USD')).upper() == 'USD':
            for key, source in dict(input='prompt', output='completion', cache_read='input_cache_read', cache_write='input_cache_write').items():
                cost(key, pricing.get(source), unit)
    if provider == 'grok':
        for key, field in (('input', 'prompt_text_token_price'), ('output', 'completion_text_token_price'),
                           ('cache_read', 'cached_prompt_text_token_price')):
            value = row.get(field)
            if type(value) is int and value >= 0:
                # xAI uses USD cents per 100 million tokens.
                cost(key, decimal_value(value) / 10_000, 'million_tokens')
        threshold = row.get('long_context_threshold')
        if type(threshold) is int and threshold > 1 and limits['max_input']:
            limits['max_input'] = min(limits['max_input'], threshold - 1)
    if provider == 'atlascloud':
        price_candidates = {key: set() for key in RATE_KEYS}
        tier_bounds = []
        for side in ('input', 'output'):
            modalities = row.get(side + '_modalities') or []
            if not isinstance(modalities, list):
                continue
            text = next((m for m in modalities if isinstance(m, dict) and m.get('type') == 'text'), {})
            if side == 'output':
                parameters = text.get('supported_parameters')
                if isinstance(parameters, dict):
                    json_mode = any(
                        isinstance(parameters.get(name), dict) and parameters[name].get('type') == 'boolean'
                        for name in ('json_mode', 'structured_outputs')
                    )
            supported = text.get('supported_inputs') or {}
            bound = supported.get('max_context_length', {}) if side == 'input' and isinstance(supported, dict) else text.get('max_length', {})
            if isinstance(bound, dict) and bound.get('unit') == 'token':
                limit('max_' + side, bound.get('value'))
            prices = text.get('pricing') or []
            mapping = {'prompt': 'input', 'completion': 'output', 'cached_prompt': 'cache_read', 'cache_write': 'cache_write', 'input_cache_write': 'cache_write'}
            if isinstance(prices, list):
                for entry in prices:
                    if isinstance(entry, dict) and entry.get('type') in mapping:
                        key = mapping[entry['type']]
                        cost(key, entry.get('cost_usd'), entry.get('unit'))
                        if costs[key] is not None:
                            price_candidates[key].add(costs[key])
                        for override in entry.get('overrides') or []:
                            if not isinstance(override, dict):
                                continue
                            when = override.get('when') or {}
                            prompt = when.get('prompt_tokens') if isinstance(when, dict) else None
                            if isinstance(prompt, dict):
                                for operator, offset in (('gte', -1), ('gt', 0)):
                                    threshold = prompt.get(operator)
                                    if type(threshold) is int and threshold > 1:
                                        tier_bounds.append(threshold + offset)
        # One flat rate cannot represent multiple cache lifetimes. Require an
        # explicit administrator rate instead of silently selecting the last one.
        for key, candidates in price_candidates.items():
            if len(candidates) > 1:
                costs[key] = None
        # Keep the flat tariff inside the first advertised context tier.
        if tier_bounds and limits['max_input']:
            limits['max_input'] = min(limits['max_input'], *tier_bounds)
    limits['max_output'] = compatible_output_limit(provider, row.get('id'), limits['max_output'])
    rates = {key: None for key in RATE_KEYS}
    try:
        # Preserve missing buckets as unknown; zero is a real, explicit price.
        calculated = recommend_rates({k: costs[k] or '0' for k in RATE_KEYS},
                                     assumptions['credits_per_usd'], assumptions['markup'], assumptions.get('payment_fee_percent', '0'))
        rates = {k: calculated[k] if costs[k] is not None else None for k in RATE_KEYS}
    except (MeteringError, KeyError, TypeError):
        pass
    return {'costs': costs, 'rates': rates, **limits, 'reasoning': discover_reasoning(row, provider), 'json_mode': json_mode,
            'missing_fields': [k for k, value in {**rates, **limits}.items() if value is None]}


def discover_models(channel_id, pricing=None, draft=None):
    config = load_catalog()
    if pricing is not None and not isinstance(pricing, dict):
        raise MeteringError('invalid_pricing_assumption')
    assumptions = {k: (pricing or {}).get(k, config[k]) for k in ('credits_per_usd', 'markup', 'payment_fee_percent')}
    channel = next((c for c in config['channels'] if c['id'] == channel_id), None)
    if draft is not None:
        if not isinstance(draft, dict) or not isinstance(draft.get('api_key', ''), str):
            raise MeteringError('model_discovery_failed')
        provider = draft.get('provider')
        try:
            base_url = validate_channel_connection(draft)
        except (MeteringError, ValueError) as exc:
            if provider in ('custom', 'ollama') and str(exc) in {
                'https_required', 'invalid_ollama_url', 'local_api_key_not_allowed'
            }:
                raise
            raise MeteringError('model_discovery_url_required') from None
        key = draft.get('api_key', '').strip()
        if not key and channel and provider == channel['provider'] and base_url == channel['base_url'].rstrip('/'):
            key = channel_key(channel)
        elif not key and not channel and not keyless_local_channel(draft):
            preset = next((entry for entry in import_configured_channels()
                           if provider == entry['provider'] and base_url == entry['base_url'].rstrip('/')), None)
            if preset:
                key = channel_key(preset)
        channel = {'provider': provider, 'base_url': base_url}
    else:
        if not channel:
            raise MeteringError('channel_not_found')
        key = channel_key(channel) if channel['base_url'] else ''
    if not channel['base_url']:
        raise MeteringError('native_model_discovery_unavailable' if channel['provider'] == 'litellm' else 'model_discovery_url_required')
    local = channel['provider'] in ('custom', 'ollama') and is_ollama_base(channel['base_url'])
    headers = ({'x-goog-api-key': key} if channel['provider'] == 'google' else {'Authorization': f'Bearer {key}'}) if key else {}
    # Never follow a redirect with credentials or accept an unbounded catalogue.
    try:
        url = channel['base_url'].rstrip('/') + '/models'
        options = dict(headers=headers, timeout=(5, 20), stream=True)
        with (local_get(url, **options) if local else requests.get(url, allow_redirects=False, **options)) as response:
            status = response.status_code
            if status in (401, 403):
                raise MeteringError('model_discovery_key_required' if not key else
                                    'model_discovery_unauthorized' if status == 401 else 'model_discovery_forbidden')
            if status in (404, 405):
                raise MeteringError('model_discovery_not_supported')
            if status == 429:
                raise MeteringError('model_discovery_rate_limited')
            if 300 <= status < 400:
                raise MeteringError('model_discovery_redirect')
            if status >= 500:
                raise MeteringError('model_discovery_unavailable')
            if status != 200:
                raise MeteringError('model_discovery_failed')
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > 4_000_000:
                    raise MeteringError('model_catalog_too_large')
            import json
            payload = json.loads(body)
    except requests.Timeout:
        raise MeteringError('model_discovery_timeout') from None
    except requests.RequestException:
        if local:
            if in_container() and any(url.lower().startswith(f'http://{host}:') for host in LOOPBACK_HOSTS):
                raise MeteringError('model_discovery_docker_localhost') from None
            raise MeteringError('model_discovery_local_unreachable') from None
        raise MeteringError('model_discovery_network') from None
    except (ValueError, UnicodeError):
        raise MeteringError('invalid_model_catalog') from None
    if not isinstance(payload, dict):
        raise MeteringError('invalid_model_catalog')
    rows = payload.get('data', payload.get('models'))
    if not isinstance(rows, list):
        raise MeteringError('invalid_model_catalog')
    found = []
    seen = set()
    saw_model_id = False
    for row in rows[:500]:
        if not isinstance(row, dict):
            continue
        model_id = row.get('id') or row.get('name') or ''
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip().removeprefix('models/').strip()
        if not 1 <= len(model_id) <= 200:
            continue
        saw_model_id = True
        methods = row.get('supportedGenerationMethods')
        if channel['provider'] == 'google' and isinstance(methods, list) and 'generateContent' not in methods:
            continue
        if model_id not in seen:
            seen.add(model_id)
            metadata = model_metadata(row, channel['provider'], assumptions)
            if local and channel['provider'] == 'ollama':
                # Editable local budgets, not advertised hardware limits or upstream costs.
                metadata.update(rates=dict.fromkeys(RATE_KEYS, '0'),
                                max_input=metadata['max_input'] or 3072,
                                max_output=metadata['max_output'] or 1024, missing_fields=[])
            found.append({'id': model_id, **metadata})
    if rows and not saw_model_id:
        raise MeteringError('invalid_model_catalog')
    result = {'items': found, 'truncated': len(rows) > 500 or bool(payload.get('nextPageToken'))}
    if draft is not None:
        result['draft'] = True
    return result


def usage_pagination_options(args):
    if 'page' not in args and 'page_size' not in args:
        return {}
    return {'page': args.get('page', 1), 'page_size': args.get('page_size', 10)}


def _positive_int(value, default):
    try:
        return max(1, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


def usage_statement(user_id=None, limit=50, *, page=None, page_size=None):
    paginated = page is not None or page_size is not None
    limit = max(1, min(100, int(limit)))
    where = 'WHERE r.user_id = ?' if user_id is not None else ''
    scope = (int(user_id),) if user_id is not None else ()
    offset = 0
    with get_db_connection() as db:
        cur = db.cursor()
        if paginated:
            limit = min(100, _positive_int(page_size, 10))
            cur.execute(f'''SELECT COUNT(*) AS total FROM qd_ai_meter_attempts a
                            JOIN qd_ai_meter_runs r ON a.run_id=r.id {where}''', scope)
            total = int(cur.fetchone()['total'])
            page = min(_positive_int(page, 1), max(1, (total + limit - 1) // limit))
            offset = (page - 1) * limit
        cur.execute(f'''SELECT a.id,a.channel,a.model,a.response_model,a.usage,a.reserved,a.charged,a.quoted,
                         a.state,a.created_at,r.user_id,r.mode,r.feature,a.price_snapshot
                         FROM qd_ai_meter_attempts a JOIN qd_ai_meter_runs r ON a.run_id=r.id
                         {where} ORDER BY a.created_at DESC, a.id DESC LIMIT ? OFFSET ?''', scope + (limit, offset))
        rows = cur.fetchall()
    items = [dict(r, id=str(r['id']), reserved=str(r['reserved']), charged=str(r['charged']), quoted=str(r['quoted'])) for r in rows]
    if paginated:
        return {'items': items, 'total': total, 'page': page, 'page_size': limit}
    return items


def import_configured_channels():
    from app.services.llm import LLMService, LLMProvider
    channels = []
    for provider in LLMProvider:
        if provider == LLMProvider.OLLAMA:
            channels.append({'id': 'ollama', 'provider': 'ollama', 'base_url': ollama_base_url(),
                             'base_urls': sorted(LOCAL_BASES), 'key_env': '', 'enabled': False,
                             'default_model': '', 'models': []})
            continue
        service = LLMService(provider=provider.value)
        base, model = service.get_base_url(), service.get_default_model()
        if (not base and provider != LLMProvider.LITELLM) or not model:
            continue
        connection = {'provider': provider.value, 'base_url': base}
        key_env = '' if keyless_local_channel(connection) else provider.value.upper() + '_API_KEY'
        channels.append({'id': provider.value, **connection,
                         'key_env': key_env, 'enabled': False,
                         'default_model': model, 'models': [{'id': model, 'enabled': False,
                         'usage_verified': False, 'max_input': None, 'max_output': None,
                         'rates': {key: None for key in RATE_KEYS}}]})
    return channels
