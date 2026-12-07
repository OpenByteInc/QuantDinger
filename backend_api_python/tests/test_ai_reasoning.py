import json
import pytest
from flask import Flask, jsonify

from app.services import ai_model_selection as selection, llm
from app.services.ai_reasoning import discover_reasoning, normalize_reasoning, request_reasoning_payload


def test_capabilities_are_not_inferred_from_names():
    assert discover_reasoning({'id': 'openai/gpt-5.6-sol'}, 'atlascloud') is None
    assert discover_reasoning({'reasoning': {'mandatory': True}}, 'openrouter') is None
    assert normalize_reasoning({'mode': 'effort', 'options': ['high']}, 'custom') is None
    assert discover_reasoning({'reasoning': {'supported_efforts': ['none', 'low', 'high'], 'mandatory': True}}, 'openrouter') == {'mode': 'effort', 'options': ['low', 'high']}
    assert 'none' in discover_reasoning({'reasoning': {'supported_efforts': None}}, 'openrouter')['options']


def test_boolean_support_is_a_mode_not_an_effort_scale():
    row = {'output_modalities': [{'type': 'text', 'supported_parameters': {'reasoning': {'type': 'boolean'}}}]}
    assert discover_reasoning(row, 'atlascloud') == {'mode': 'toggle', 'options': ['off', 'on']}
    row['output_modalities'][0]['supported_parameters'] = {'reasoning_effort': {'enum': ['low', 'high']}}
    assert discover_reasoning(row, 'atlascloud') == {'mode': 'effort', 'options': ['low', 'high']}


@pytest.fixture
def app(monkeypatch):
    channel = {'id': 'atlas', 'provider': 'atlascloud', 'enabled': True, 'models': [
        {'id': 'toggle', 'enabled': True, 'usage_verified': True, 'reasoning': {'mode': 'toggle', 'options': ['off', 'on']}},
        {'id': 'plain', 'enabled': True, 'usage_verified': True},
    ]}
    monkeypatch.setattr(selection, 'available_models', lambda: ({'revision': 1}, channel))
    monkeypatch.setenv('BILLING_ENABLED', 'false')
    app = Flask(__name__)
    selection.init_ai_model_selection(app)

    @app.post('/api/factors/custom/generate')
    def generate():
        return jsonify(request_reasoning_payload(selection.requested_model()))
    return app


@pytest.mark.parametrize('choice,expected', [('on', 'enabled'), ('off', 'disabled')])
def test_toggle_payload(app, choice, expected):
    result = app.test_client().post('/api/factors/custom/generate', json={'model': 'toggle', 'reasoning_choice': choice})
    assert result.status_code == 200
    assert result.json == {'thinking': {'type': expected}}


@pytest.mark.parametrize('data', [
    {'model': 'plain', 'reasoning_choice': 'high'},
    {'model': 'toggle', 'reasoning_choice': 'high'},
    {'model': 'toggle', 'reasoning_choice': {}},
    {'reasoning_choice': 'on'},
])
def test_reject_invalid_or_unsupported_before_inference(app, data):
    response = app.test_client().post('/api/factors/custom/generate', json=data)
    assert response.status_code == 400
    assert response.json['msg'] == 'ai_reasoning_unavailable'


def test_default_and_cross_model_calls_never_inherit_reasoning(app):
    assert app.test_client().post('/api/factors/custom/generate', json={'model': 'toggle'}).json == {}
    with app.test_request_context('/api/factors/custom/generate', method='POST', json={'model': 'toggle', 'reasoning_choice': 'on'}):
        app.preprocess_request()
        assert request_reasoning_payload('another-model') == {}
    assert request_reasoning_payload('toggle') == {}


def test_openrouter_effort_is_validated_and_forwarded(app, monkeypatch):
    channel = {'id': 'router', 'provider': 'openrouter', 'enabled': True, 'models': [
        {'id': 'effort-model', 'enabled': True, 'usage_verified': True,
         'reasoning': {'mode': 'effort', 'options': ['low', 'high']}},
    ]}
    monkeypatch.setattr(selection, 'available_models', lambda: ({'revision': 1}, channel))
    client = app.test_client()
    assert client.post('/api/factors/custom/generate', json={
        'model': 'effort-model', 'reasoning_choice': 'high',
    }).json == {'reasoning': {'effort': 'high'}}
    assert client.post('/api/factors/custom/generate', json={
        'model': 'effort-model', 'reasoning_choice': 'max',
    }).status_code == 400


@pytest.mark.parametrize('stream', [False, True])
def test_reasoning_reaches_real_transport_builder(app, monkeypatch, stream):
    seen = []

    class Response:
        status_code = 200
        headers = {}
        def json(self):
            return {'choices': [{'message': {'content': 'OK'}, 'finish_reason': 'stop'}]}
        def iter_lines(self, **kwargs):
            for payload in [{'choices': [{'delta': {'content': 'OK'}, 'finish_reason': None}]}, {'choices': [{'delta': {}, 'finish_reason': 'stop'}]}]:
                yield ('data: ' + json.dumps(payload)).encode()
                yield b''
            yield b'data: [DONE]'
            yield b''
        def close(self):
            pass

    service = object.__new__(llm.LLMService)
    monkeypatch.setattr(service, 'get_max_tokens', lambda: 512)
    monkeypatch.setattr(service, '_llm_post', lambda *args, **kwargs: (seen.append(kwargs['json_payload']) or Response()))
    with app.test_request_context('/api/factors/custom/generate', method='POST', json={'model': 'toggle', 'reasoning_choice': 'on'}):
        app.preprocess_request()
        args = ([], 'toggle', .7, 'test', 'https://api.atlascloud.ai/v1', 30)
        result = list(service._stream_openai_compatible(*args)) if stream else service._call_openai_compatible(*args)
        assert result
    assert seen[0]['thinking'] == {'type': 'enabled'}
    assert seen[0]['max_tokens'] == 512
