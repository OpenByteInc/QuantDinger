import json

import pytest
import requests

from app.services import ai_token_admin as admin, ai_token_catalog as catalog, ai_token_meter, local_models, llm
from app.services.ai_token_pricing import MeteringError

HOST = 'http://host.docker.internal:11434/v1'
TLS_HOST = 'https://host.docker.internal:11434/v1'
MODEL = 'team/qwen3.5:4b'


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(local_models, 'in_container', lambda: True)
    monkeypatch.setattr(admin, 'load_catalog', lambda: catalog.DEFAULT_CONFIG)
    monkeypatch.setattr(catalog, 'load_catalog', lambda: catalog.DEFAULT_CONFIG)
    monkeypatch.setattr(ai_token_meter, 'runtime_catalog', lambda: None)
    monkeypatch.setattr(llm, 'load_addon_config', lambda: {})
    monkeypatch.setattr(requests.Session, 'send', lambda *a, **kw: pytest.fail('unexpected network'))
    monkeypatch.setenv('CUSTOM_API_KEY', 'must-not-forward')


def draft(url=HOST, provider='ollama', **fields):
    return {'provider': provider, 'base_url': url, **fields}


@pytest.mark.parametrize('url', [
    'http://localhost:11434/v1', 'http://[::1]:11434/v1', HOST, 'http://ollama:11434/v1',
])
@pytest.mark.parametrize('provider', ['custom', 'ollama'])
def test_local_bases(url, provider):
    assert catalog.validate_channel_connection(draft(url + '/', provider)) == url


@pytest.mark.parametrize('url', [
    HOST.replace('11434', '8080'), HOST.replace('internal', 'internal.example.com'),
    HOST.replace('host.', 'user@host.'), HOST + '?key=123', HOST + '#fragment', HOST + '/other',
    'http://192.168.1.20:11434/v1', 'http://example.com/v1', 'http://ollama:11434/api',
])
def test_http_exceptions_are_narrow(url):
    for provider in ('custom', 'ollama'):
        with pytest.raises(MeteringError):
            catalog.validate_channel_connection(draft(url, provider))
    with pytest.raises(MeteringError, match='https_required'):
        catalog.validate_channel_connection(draft(HOST, 'openai'))


def test_no_auth_or_reused_secrets():
    for provider in ('custom', 'ollama'):
        for field in ('api_key', 'key_env'):
            with pytest.raises(MeteringError, match='local_api_key_not_allowed'):
                admin.discover_models('test', draft=draft(provider=provider, **{field: 'CUSTOM_API_KEY'}))
        assert catalog.channel_key(draft(provider=provider, key_env='CUSTOM_API_KEY', encrypted_key='old')) == ''


@pytest.mark.parametrize('docker', [True, False])
def test_preset_from_backend_environment(monkeypatch, docker):
    monkeypatch.setattr(local_models, 'in_container', lambda: docker)
    entry = next(c for c in admin.import_configured_channels() if c['provider'] == 'ollama')
    assert entry['base_url'] == (HOST if docker else 'http://127.0.0.1:11434/v1')
    assert not entry['models'] and not entry['key_env']
    assert (HOST in entry['base_urls']) is docker
    assert TLS_HOST in entry['base_urls']
    for base in entry['base_urls']:
        assert catalog.validate_channel_connection(draft(base)) == base


def test_native_backend_rejects_saved_docker_http_before_io(monkeypatch):
    monkeypatch.setattr(local_models, 'in_container', lambda: False)
    for provider in ('ollama', 'custom'):
        with pytest.raises(MeteringError):
            catalog.validate_channel_connection(draft(HOST, provider))
    with pytest.raises(requests.ConnectionError):
        local_models.local_get(HOST + '/models')
    with pytest.raises(requests.ConnectionError):
        llm.LLMService()._llm_post(HOST + '/chat/completions', headers={}, json_payload={}, timeout=1)


def test_local_discovery_accepts_only_the_fixed_catalog_path():
    with pytest.raises(requests.ConnectionError, match='Unknown local model catalog endpoint'):
        local_models.local_get(HOST + '/other')


def test_docker_http_refuses_credentials_at_transport():
    headers = {'Authorization': 'Bearer fixture'}
    with pytest.raises(requests.ConnectionError, match='credentials'):
        local_models.local_get(HOST + '/models', headers=headers)
    with pytest.raises(requests.ConnectionError, match='credentials'):
        llm.LLMService()._llm_post(HOST + '/chat/completions', headers=headers, json_payload={}, timeout=1)


def test_tls_verification_failure_never_downgrades(monkeypatch):
    calls = []

    def fail(session, request, **kwargs):
        calls.append(request.url)
        assert kwargs['verify'] is True and kwargs['allow_redirects'] is False
        assert not session.trust_env and not kwargs['proxies']
        raise requests.exceptions.SSLError('untrusted certificate')

    monkeypatch.setattr(requests.Session, 'send', fail)
    with pytest.raises(MeteringError, match='model_discovery_local_unreachable'):
        admin.discover_models('test', draft=draft(TLS_HOST))
    with pytest.raises(requests.ConnectionError):
        llm.LLMService()._llm_post(TLS_HOST + '/chat/completions', headers={}, json_payload={}, timeout=1)
    assert calls == [TLS_HOST + '/models', TLS_HOST + '/chat/completions']


def response(data, status=200):
    res = requests.Response()
    res.status_code = status
    res._content = json.dumps(data).encode()
    res._content_consumed = True
    return res


@pytest.mark.parametrize('provider', ['ollama', 'custom'])
def test_read_only_discovery_and_catalog(monkeypatch, provider):
    def get(session, url, **kwargs):
        assert url == HOST + '/models'
        assert not session.trust_env and not kwargs['allow_redirects'] and not kwargs['headers']
        return response({'data': [{'id': MODEL}, {'id': MODEL}]})

    monkeypatch.setattr(requests.Session, 'get', get)
    info = admin.discover_models('test', draft=draft(provider=provider))
    assert info['draft'] and [m['id'] for m in info['items']] == [MODEL]
    model = info['items'][0]
    if provider == 'custom':
        assert model['rates']['input'] is None
        return
    assert model['rates']['input'] == '0' and model['max_output'] == 1024
    channel = draft(id='test', enabled=True, default_model=MODEL, models=[model])
    model.update(enabled=True, usage_verified=True)
    catalog.validate_catalog({'channels': [channel], 'selected_channel': 'test'})


def test_empty_catalog_and_redirect(monkeypatch):
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **kw: response({'data': []}))
    assert admin.discover_models('test', draft=draft())['items'] == []
    monkeypatch.setattr(requests.Session, 'get', lambda *a, **kw: response({}, 307))
    with pytest.raises(MeteringError, match='model_discovery_redirect'):
        admin.discover_models('test', draft=draft())


@pytest.mark.parametrize('url,code', [
    ('http://localhost:11434/v1', 'model_discovery_docker_localhost'),
    (HOST, 'model_discovery_local_unreachable'),
    ('http://example.com/v1', 'invalid_ollama_url'),
])
def test_local_errors(monkeypatch, url, code):
    def fail(*args, **kwargs):
        raise requests.ConnectionError('internal details')

    monkeypatch.setattr(admin, 'in_container', lambda: True)
    monkeypatch.setattr(requests.Session, 'get', fail)
    with pytest.raises(MeteringError) as e:
        admin.discover_models('test', draft=draft(url))
    assert e.value.public_code == code


@pytest.mark.parametrize('base', [HOST, TLS_HOST, 'http://127.0.0.1:11434/v1'])
def test_ollama_inference_preserves_model_no_auth_or_proxy(monkeypatch, base):
    channel = draft(base, id='test', enabled=True, default_model=MODEL, models=[{'id': MODEL, 'max_output': 1024}])
    monkeypatch.setattr(catalog, 'load_catalog', lambda: {'selected_channel': 'test', 'channels': [channel]})
    monkeypatch.setenv('LLM_PROXY_URL', 'http://proxy.invalid')
    monkeypatch.setenv('LLM_USE_SYSTEM_PROXY', 'true')
    service = llm.LLMService()
    assert service.provider == llm.LLMProvider.OLLAMA and service.is_configured()
    monkeypatch.setattr(service, '_record_model_use', lambda *a: None)

    def post(session, url, **kwargs):
        assert url == base + '/chat/completions' and kwargs['json']['model'] == MODEL
        assert not kwargs['allow_redirects'] and 'Authorization' not in kwargs['headers']
        assert not session.trust_env and not kwargs.get('proxies')
        if kwargs['stream']:
            return response({}, 307)
        return response({'choices': [{'message': {'content': 'ok'}}]})

    monkeypatch.setattr(requests.Session, 'post', post)
    assert service.call_llm_api([{'role': 'user', 'content': 'hi'}], use_json_mode=False) == 'ok'
    with pytest.raises(requests.ConnectionError, match='redirect refused'):
        list(service.stream_llm_api([{'role': 'user', 'content': 'hi'}]))
