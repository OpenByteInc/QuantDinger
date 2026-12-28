from decimal import Decimal
import json
import pytest
import requests

from app.services.ai_token_admin import model_metadata
from app.services import ai_token_admin, ai_token_catalog, model_discovery
from app.services.ai_token_pricing import MeteringError


def discovery_fixture(monkeypatch, provider='deepseek', key='', status=200, payload=None, body=None, base='https://provider.test/v1/'):
    channel = {'id': 'test', 'provider': provider, 'base_url': base}
    monkeypatch.setenv(provider.upper() + '_BASE_URL', base)
    monkeypatch.setattr(ai_token_admin, 'load_catalog', lambda: {**assumptions(), 'channels': [channel]})
    monkeypatch.setattr(ai_token_admin, 'channel_key', lambda _: key)
    calls = []

    class Response:
        status_code = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def iter_content(self, size):
            yield body if body is not None else json.dumps(payload if payload is not None else {'data': [{'id': 'test-model'}]}).encode()

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return Response()

    monkeypatch.setattr(ai_token_admin.requests, 'get', get)
    monkeypatch.setattr(requests.Session, 'get', lambda session, url, **kwargs: get(url, **kwargs))
    return calls


@pytest.mark.parametrize('provider', sorted(ai_token_catalog.PROVIDERS))
def test_all_provider_discovery_headers_and_normalization(monkeypatch, provider):
    payload = {'models': [{'name': 'models/gemini-test', 'inputTokenLimit': 1000, 'outputTokenLimit': 100}]} if provider == 'google' else {'data': [{'id': 'test-model', 'context_window': 1000, 'max_output_tokens': 100}]}
    base = 'http://127.0.0.1:11434/v1' if provider == 'ollama' else 'https://provider.test/v1'
    key = '' if provider == 'ollama' else 'test-key'
    calls = discovery_fixture(monkeypatch, provider, key, payload=payload, base=base)
    result = ai_token_admin.discover_models('test')
    assert len(result['items']) == 1
    assert result['items'][0]['max_input'] == 1000
    assert result['items'][0]['max_output'] == 100
    assert calls[0][0] == base + '/models'
    headers = {'x-goog-api-key': 'test-key'} if provider == 'google' else {'Authorization': 'Bearer test-key'}
    assert calls[0][1]['headers'] == (headers if key else {})
    assert calls[0][1]['allow_redirects'] is False
    assert calls[0][1]['stream'] is True
    assert all(value == ('0' if provider == 'ollama' else None) for value in result['items'][0]['rates'].values())


def test_public_catalog_discovery_does_not_send_empty_bearer(monkeypatch):
    calls = discovery_fixture(monkeypatch, 'openrouter')
    assert ai_token_admin.discover_models('test')['items']
    assert calls[0][1]['headers'] == {}


def test_google_discovery_excludes_models_without_generate_content(monkeypatch):
    rows = [{'name': 'models/embedding', 'supportedGenerationMethods': ['embedContent']},
            {'name': 'models/gemini-chat', 'supportedGenerationMethods': ['generateContent', 'countTokens']}]
    discovery_fixture(monkeypatch, 'google', payload={'models': rows})
    assert [row['id'] for row in ai_token_admin.discover_models('test')['items']] == ['gemini-chat']
    discovery_fixture(monkeypatch, 'google', payload={'models': rows[:1]})
    assert ai_token_admin.discover_models('test') == {'items': [], 'truncated': False}


def test_discovery_skips_invalid_and_duplicate_model_ids(monkeypatch):
    discovery_fixture(monkeypatch, payload={'data': [
        {'id': 'models/'}, {'id': 'a' * 201}, {'id': ' model-a '}, {'id': 'models/model-a'}, {'id': 'model-b'},
    ]})
    assert [row['id'] for row in ai_token_admin.discover_models('test')['items']] == ['model-a', 'model-b']


@pytest.mark.parametrize('base,key,expected', [
    ('https://provider.test/v1', '', {'Authorization': 'Bearer saved-key'}),
    ('https://other.test/v1', '', {}),
    ('https://other.test/v1', 'draft-key', {'Authorization': 'Bearer draft-key'}),
])
def test_draft_discovery_uses_only_credentials_for_its_target(monkeypatch, base, key, expected):
    calls = discovery_fixture(monkeypatch, key='saved-key')
    monkeypatch.setenv('DEEPSEEK_BASE_URL', base)
    result = ai_token_admin.discover_models('test', draft={'provider': 'deepseek', 'base_url': base, 'api_key': key})
    assert result['draft'] is True and result['items']
    assert calls[0][0] == base + '/models'
    assert calls[0][1]['headers'] == expected
    assert ai_token_admin.load_catalog()['channels'][0]['base_url'] == 'https://provider.test/v1/'


def test_discovery_can_preview_new_provider_connection(monkeypatch):
    calls = discovery_fixture(monkeypatch)
    monkeypatch.setenv('GOOGLE_BASE_URL', 'https://provider.test/google')
    result = ai_token_admin.discover_models('new', draft={
        'provider': 'google', 'base_url': 'https://provider.test/google', 'api_key': 'test-key',
    })
    assert result['draft'] and result['items']
    assert calls[0][1]['headers'] == {'x-goog-api-key': 'test-key'}


@pytest.mark.parametrize('addresses', [
    [], ['127.0.0.1'], ['::1'], ['10.0.0.5'], ['169.254.169.254'], ['224.0.0.1'],
    ['93.184.216.34', 'fd00::5'],
])
def test_discovery_rejects_non_public_resolutions(monkeypatch, addresses):
    calls = discovery_fixture(monkeypatch)
    monkeypatch.setattr(model_discovery.socket, 'getaddrinfo',
                        lambda *a, **kw: [(None, None, None, None, (ip, 443)) for ip in addresses])
    monkeypatch.setattr(model_discovery.urllib3, 'HTTPSConnectionPool', lambda *a, **kw: pytest.fail('unexpected IO'))
    with pytest.raises(MeteringError, match='model_discovery_url_required'):
        ai_token_admin.discover_models('test', draft={'provider': 'custom', 'base_url': 'https://gateway.test/v1'})
    assert calls == []


def test_internal_gateway_requires_exact_operator_configuration(monkeypatch):
    base = 'https://gateway.internal:9443/v1'
    calls = discovery_fixture(monkeypatch)
    monkeypatch.setenv('CUSTOM_API_URL', base + '/')
    monkeypatch.setattr(model_discovery.socket, 'getaddrinfo',
                        lambda *a, **kw: [(None, None, None, None, ('10.0.0.5', 9443))])
    assert ai_token_admin.discover_models('test', draft={'provider': 'custom', 'base_url': base})['items']
    with pytest.raises(MeteringError, match='model_discovery_url_required'):
        ai_token_admin.discover_models('test', draft={'provider': 'custom', 'base_url': base + '/other'})
    assert [url for url, _ in calls] == [base + '/models']


@pytest.mark.parametrize('path', [
    '//other.test', '/v1/../other', '/%2e%2e', '/%2Fother', '/%5Cother', '/%252fother', '/v1%0a',
])
def test_public_catalog_rejects_ambiguous_paths_before_dns(monkeypatch, path):
    monkeypatch.setattr(model_discovery.socket, 'getaddrinfo', lambda *a, **kw: pytest.fail('unexpected DNS'))
    with pytest.raises(MeteringError, match='model_discovery_url_required'):
        model_discovery._public_target('https://gateway.test' + path)


@pytest.mark.parametrize('base_path,expected_path', [
    ('', '/models'), ('/v1', '/v1/models'), ('/api/team%20one/v1.5', '/api/team%20one/v1.5/models'),
])
def test_discovery_pins_public_ip_and_verifies_original_host(monkeypatch, base_path, expected_path):
    from io import BytesIO
    from unittest.mock import MagicMock

    calls = discovery_fixture(monkeypatch, key='saved-key')
    monkeypatch.setattr(model_discovery.socket, 'getaddrinfo',
                        lambda *a, **kw: [(None, None, None, None, ('93.184.216.34', 8443))])
    pool = MagicMock()
    connection = pool.return_value.__enter__.return_value
    connection.request.return_value = model_discovery.urllib3.HTTPResponse(
        body=BytesIO(b'{"data": [{"id": "model"}]}'), status=200, preload_content=False,
    )
    monkeypatch.setattr(model_discovery.urllib3, 'HTTPSConnectionPool', pool)
    result = ai_token_admin.discover_models('test', draft={
        'provider': 'deepseek', 'base_url': 'https://gateway.test:8443' + base_path,
    })
    assert result['items'][0]['id'] == 'model' and calls == []
    assert pool.call_args.args == ('93.184.216.34',)
    options = pool.call_args.kwargs
    assert options['port'] == 8443 and options['cert_reqs'] == 'CERT_REQUIRED'
    assert options['server_hostname'] == options['assert_hostname'] == 'gateway.test'
    connection.request.assert_called_once_with(
        'GET', expected_path, headers={'Host': 'gateway.test:8443'}, redirect=False, retries=False, preload_content=False,
    )


def test_draft_discovery_validates_connection_before_contacting_provider(monkeypatch):
    calls = discovery_fixture(monkeypatch)
    with pytest.raises(MeteringError, match='model_discovery_url_required'):
        ai_token_admin.discover_models('test', draft={'provider': 'openai', 'base_url': 'http://provider.test/v1'})
    assert calls == []


@pytest.mark.parametrize('status,key,code', [
    (401, '', 'key_required'), (403, '', 'key_required'),
    (401, 'test-key', 'unauthorized'), (403, 'test-key', 'forbidden'),
    (404, '', 'not_supported'), (405, '', 'not_supported'), (429, '', 'rate_limited'),
    (301, 'test-key', 'redirect'), (503, '', 'unavailable'), (400, '', 'failed'),
])
def test_discovery_reports_actionable_status_without_response_body(monkeypatch, status, key, code):
    discovery_fixture(monkeypatch, key=key, status=status, body=b'upstream-secret')
    with pytest.raises(MeteringError, match='^model_discovery_' + code + '$'):
        ai_token_admin.discover_models('test')


@pytest.mark.parametrize('exception,code', [(requests.Timeout, 'timeout'), (requests.ConnectionError, 'network')])
def test_discovery_network_errors_are_safe(monkeypatch, exception, code):
    discovery_fixture(monkeypatch)
    def fail(*args, **kwargs):
        raise exception('upstream-secret')
    monkeypatch.setattr(ai_token_admin.requests, 'get', fail)
    with pytest.raises(MeteringError, match='^model_discovery_' + code + '$'):
        ai_token_admin.discover_models('test')


@pytest.mark.parametrize('payload', [{'error': 'denied'}, {'base_resp': {'status_code': 1004}}, {'data': {}}, {'data': [{'id': {}}]}, []])
def test_invalid_success_payload_not_mistaken_for_empty_catalog(monkeypatch, payload):
    discovery_fixture(monkeypatch, payload=payload)
    with pytest.raises(MeteringError, match='^invalid_model_catalog$'):
        ai_token_admin.discover_models('test')


@pytest.mark.parametrize('body,code', [(b'<html>error</html>', 'invalid_model_catalog'), (b'x' * 4_000_001, 'model_catalog_too_large')], ids=['html', 'oversize'])
def test_discovery_response_bounds(monkeypatch, body, code):
    discovery_fixture(monkeypatch, body=body)
    with pytest.raises(MeteringError, match='^' + code + '$'):
        ai_token_admin.discover_models('test')


def test_empty_and_truncated_catalogs(monkeypatch):
    discovery_fixture(monkeypatch, payload={'data': []})
    assert ai_token_admin.discover_models('test') == {'items': [], 'truncated': False}
    discovery_fixture(monkeypatch, payload={'data': [{'id': str(i)} for i in range(501)]})
    result = ai_token_admin.discover_models('test')
    assert len(result['items']) == 500 and result['truncated'] is True
    discovery_fixture(monkeypatch, payload={'models': [{'name': 'models/a'}], 'nextPageToken': 'next'})
    assert ai_token_admin.discover_models('test')['truncated'] is True


@pytest.mark.parametrize('provider,code', [('litellm', 'native_model_discovery_unavailable'), ('custom', 'model_discovery_url_required')])
def test_unconfigured_endpoint_does_not_make_request(monkeypatch, provider, code):
    calls = discovery_fixture(monkeypatch, provider, base='')
    with pytest.raises(MeteringError, match='^' + code + '$'):
        ai_token_admin.discover_models('test')
    assert calls == []


def test_environment_key_name_alone_does_not_mean_key_saved(monkeypatch):
    monkeypatch.delenv('TEST_DISCOVERY_API_KEY', raising=False)
    config = {'channels': [{'key_env': 'TEST_DISCOVERY_API_KEY'}]}
    assert ai_token_catalog.public_catalog(config)['channels'][0]['has_key'] is False
    monkeypatch.setenv('TEST_DISCOVERY_API_KEY', 'test-secret')
    public = ai_token_catalog.public_catalog(config)
    assert public['channels'][0]['has_key'] is True
    assert 'test-secret' not in json.dumps(public)


def assumptions(multiplier='2'):
    return dict(credits_per_usd='100', markup=multiplier, payment_fee_percent='0')


def test_atlas_nested_pricing_and_limits():
    row = {
        'input_modalities': [{'type': 'text', 'supported_inputs': {'max_context_length': {'value': 163840, 'unit': 'token'}},
                              'pricing': [{'type': 'prompt', 'unit': 'token', 'cost_usd': '0.00000026'},
                                          {'type': 'cached_prompt', 'unit': 'token', 'cost_usd': '0.00000013'}]}],
        'output_modalities': [{'type': 'text', 'max_length': {'value': 163840, 'unit': 'token'},
                               'pricing': [{'type': 'completion', 'unit': 'token', 'cost_usd': '0.00000038'}]}]
    }
    result = model_metadata(row, 'atlascloud', assumptions())
    assert result['rates'] == dict(input='52.000000', output='76.000000', cache_read='26.000000', cache_write=None)
    assert result['max_input'] == result['max_output'] == 163840
    assert result['missing_fields'] == ['cache_write']
    assert result['json_mode'] is False


@pytest.mark.parametrize('capability', ['json_mode', 'structured_outputs'])
def test_atlas_advertised_text_json_capability_is_discovered(capability):
    row = {'output_modalities': [
        {'type': 'text', 'supported_parameters': {capability: {'type': 'boolean'}}},
    ]}
    assert model_metadata(row, 'atlascloud', assumptions())['json_mode'] is True
    assert model_metadata(row, 'custom', assumptions())['json_mode'] is False


def test_openrouter_uses_administrator_multiplier_not_fixed_margin():
    row = {'pricing': {'prompt': '.000002', 'completion': '.000006', 'input_cache_read': '0'},
           'top_provider': {'context_length': 128000, 'max_completion_tokens': 4096}}
    for multiplier in ['1', '1.25', '3']:
        result = model_metadata(row, 'openrouter', assumptions(multiplier))
        assert Decimal(result['rates']['input']) == Decimal('200') * Decimal(multiplier)
        assert result['rates']['cache_read'] == '0.000000'
        assert result['rates']['cache_write'] is None
        assert result['max_output'] == 4096


def test_grok_normalizes_official_text_prices_and_respects_long_context_tier():
    result = model_metadata({
        'context_length': 256000, 'long_context_threshold': 128000,
        'prompt_text_token_price': 20000, 'cached_prompt_text_token_price': 2000,
        'completion_text_token_price': 80000,
    }, 'grok', assumptions())
    assert result['costs'] == dict(input='2', output='8', cache_read='0.2', cache_write=None)
    assert result['max_input'] == 127999
    assert result['max_output'] is None


def test_unknown_units_and_unconfigured_exchange_do_not_become_free():
    row = {'pricing': {'prompt': '2', 'completion': '5'}}
    assert all(v is None for v in model_metadata(row, 'custom', assumptions())['rates'].values())
    row['pricing']['unit'] = 'million_tokens'
    result = model_metadata(row, 'custom', {**assumptions(), 'credits_per_usd': '0'})
    assert result['costs']['input'] == '2'
    assert result['rates']['input'] is None


def test_malformed_optional_metadata_is_ignored():
    result = model_metadata({'pricing': {'currency': None}, 'input_modalities': [{'type': 'text', 'supported_inputs': []}]}, 'atlascloud', assumptions())
    assert len(result['missing_fields']) == 6


def test_atlas_cache_lifetimes_are_not_silently_overwritten():
    entries = [
        {'type': 'cache_write', 'unit': 'token', 'cost_usd': '0.00000125', 'ttl_seconds': 300},
        {'type': 'cache_write', 'unit': 'token', 'cost_usd': '0.000002', 'ttl_seconds': 3600},
    ]
    for prices in (entries, list(reversed(entries))):
        result = model_metadata({'input_modalities': [{'type': 'text', 'pricing': prices}]}, 'atlascloud', assumptions())
        assert result['costs']['cache_write'] is None
        assert result['rates']['cache_write'] is None
        assert 'cache_write' in result['missing_fields']


def test_atlas_flat_rates_limit_input_below_first_pricing_tier():
    row = {
        'input_modalities': [{'type': 'text', 'supported_inputs': {
            'max_context_length': {'value': 1000000, 'unit': 'token'}}, 'pricing': [
                {'type': 'prompt', 'unit': 'token', 'cost_usd': '.00000125',
                 'overrides': [{'when': {'prompt_tokens': {'gte': 200000}}, 'cost_usd': '.0000025'}]},
        ]}],
        'output_modalities': [{'type': 'text', 'max_length': {'value': 65536, 'unit': 'token'}, 'pricing': [
            {'type': 'completion', 'unit': 'token', 'cost_usd': '.00001',
             'overrides': [{'when': {'prompt_tokens': {'gte': 200000}}, 'cost_usd': '.000015'}]},
        ]}],
    }
    result = model_metadata(row, 'atlascloud', assumptions())
    assert result['max_input'] == 199999
    assert result['max_output'] == 65536
    assert result['costs']['input'] == '1.25'
    assert result['costs']['output'] == '10'
