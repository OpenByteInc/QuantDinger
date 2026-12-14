import json

import pytest
import requests

from app.services import ai_token_meter as meter, llm
from app.services.ai_token_admin import model_metadata
from app.services.llm import LLMService


@pytest.fixture
def channel(monkeypatch):
    model = 'openai/gpt-6-astra'
    channel = {'id': 'atlas', 'provider': 'atlascloud', 'enabled': True,
               'base_url': 'https://api.atlascloud.ai/api/v1', 'default_model': model,
               'models': [{'id': model, 'max_output': 131072, 'enabled': True, 'usage_verified': True}]}
    monkeypatch.setattr(llm, 'selected_channel', lambda: channel)
    monkeypatch.setattr(llm, 'requested_model', lambda: model)
    monkeypatch.setattr(meter, 'runtime_catalog', lambda: None)
    return channel


@pytest.mark.parametrize('provider,model,advertised,expected', [
    ('atlascloud', 'openai/gpt-6-astra', 131072, 128000),
    ('atlascloud', 'openai/gpt-6-sol', 131072, 128000),
    ('atlascloud', 'openai/gpt-5.6-sol', 131072, 128000),
    ('atlascloud', 'openai/gpt-6.2-astra-codex', 131072, 128000),
    ('atlascloud', 'openai/gpt-5.6-sol-az', 131072, 128000),
    ('atlascloud', 'openai/gpt-6-astra', 4096, 4096),
    ('atlascloud', 'openai/gpt-6-astra', None, None),
    ('atlascloud', 'deepseek-ai/deepseek-v3.2', 163840, 163840),
    ('atlascloud', 'anthropic/claude-sonnet-4.6', 64000, 64000),
    ('atlascloud', 'google/gemini-2.5-flash', 65536, 65536),
    ('atlascloud', 'openai/gpt-oss-120b', 131072, 131072),
    ('custom', 'openai/gpt-6-astra', 131072, 131072),
    ('openrouter', 'openai/gpt-6-astra', 131072, 131072),
])
def test_discovery_corrects_only_affected_provider_models(provider, model, advertised, expected):
    row = {'id': model, 'max_output_tokens': advertised, 'output_modalities': [
        {'type': 'text', 'max_length': {'value': advertised, 'unit': 'token'}}]}
    assert model_metadata(row, provider, {})['max_output'] == expected


@pytest.mark.parametrize('configured', [1024, 4096, 17123, 131072])
def test_saved_model_limit_controls_meter_and_provider(monkeypatch, channel, configured):
    channel['models'][0]['max_output'] = configured
    service = LLMService()
    config = {'channels': [channel], 'max_attempts': 8, 'run_budget': '50', 'revision': 1}
    monkeypatch.setattr(meter, 'runtime_catalog', lambda: config)
    monkeypatch.setattr(meter, 'actor', lambda _: {'ordinal': 0})
    monkeypatch.setattr(meter, 'start_attempt', lambda who, budget, cid, model, snapshot: {'snapshot': snapshot})
    arguments = {'base_url': channel['base_url'], 'model': channel['default_model'], 'messages': []}
    assert service.get_max_tokens() == configured
    current = meter.begin(service, arguments, 'openai')
    assert current['snapshot']['max_output'] == configured
    channel['models'][0]['max_output'] = configured + 1
    token = meter._attempt.set(current)
    try:
        assert service._compatible_payload([], channel['default_model'], 'api.atlascloud.ai')['max_tokens'] == configured
    finally:
        meter._attempt.reset(token)
    assert service.get_max_tokens() == configured + 1


@pytest.mark.parametrize('catalog', [True, False])
def test_chat_and_stream_apply_limit_before_first_request(monkeypatch, channel, catalog):
    service = LLMService()
    if not catalog:
        monkeypatch.setattr(llm, 'selected_channel', lambda: None)
        monkeypatch.setattr(llm, 'requested_model', lambda: None)
        monkeypatch.setattr(llm, 'load_addon_config', lambda: {'llm': {'max_tokens': 131072}})
    payloads = []

    def post(url, **kwargs):
        payloads.append(kwargs['json_payload'])
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({'choices': [{'message': {'content': 'OK'}}]}).encode()
        response._content_consumed = True
        response.iter_lines = lambda **kwargs: [b'data: [DONE]']
        return response

    monkeypatch.setattr(service, '_llm_post', post)
    arguments = ([{'role': 'user', 'content': 'Reply only OK.'}], channel['default_model'],
                 0.2, 'test-key', channel['base_url'], 10)
    assert service._call_openai_compatible(*arguments) == 'OK'
    assert list(service._stream_openai_compatible(*arguments)) == []
    assert len(payloads) == 2
    for payload in payloads:
        assert payload['max_tokens'] == (channel['models'][0]['max_output'] if catalog else 131072)
        assert payload['model'] == channel['default_model']
        assert 'temperature' not in payload
        assert 'response_format' not in payload
        assert 'max_completion_tokens' not in payload


@pytest.mark.parametrize('host', ['gateway.example', 'atlascloud.ai.example'])
def test_unrelated_custom_hosts_keep_configured_limits(monkeypatch, channel, host):
    service = LLMService()
    monkeypatch.setattr(service, 'get_max_tokens', lambda: 131072)
    assert service._compatible_payload([], channel['default_model'], host)['max_tokens'] == 131072
