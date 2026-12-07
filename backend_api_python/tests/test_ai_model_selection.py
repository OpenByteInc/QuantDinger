import pytest
from flask import Flask, jsonify

from app.services import ai_model_selection as selection, ai_token_catalog as catalog, llm


@pytest.fixture
def app(monkeypatch):
    channel = {'id': 'relay', 'enabled': True, 'provider': 'custom',
               'base_url': 'https://relay.example/v1', 'default_model': 'default',
               'models': [{'id': 'chosen', 'enabled': True, 'usage_verified': True},
                          {'id': 'disabled', 'enabled': False, 'usage_verified': True}]}
    monkeypatch.setattr(selection, 'available_models', lambda: ({'revision': 3}, channel))
    monkeypatch.setattr(catalog, 'load_catalog', lambda: {'revision': 3, 'channels': [], 'selected_channel': ''})
    monkeypatch.setenv('BILLING_ENABLED', 'false')
    monkeypatch.setenv('AI_CODE_GEN_MODEL', 'env-model')
    monkeypatch.setattr(llm, 'channel_key', lambda channel: 'test-key')
    app = Flask(__name__)
    selection.init_ai_model_selection(app)

    @app.post('/api/indicator/aiGenerate')
    def generate():
        service = llm.LLMService(provider='openai')
        return jsonify(model=selection.requested_model(),
                       default=service.get_default_model(), code=service.get_code_generation_model(),
                       provider=service.provider.value, metered=catalog.runtime_catalog() is not None)

    return app


def test_selection_overrides_code_env_without_enabling_billing(app):
    result = app.test_client().post('/api/indicator/aiGenerate', json={'model': 'chosen'})
    assert result.json == {'model': 'chosen', 'default': 'chosen', 'code': 'chosen',
                           'provider': 'custom', 'metered': False}
    with app.test_request_context('/'):
        assert selection.requested_model() is None
        assert catalog.selected_channel() is None


@pytest.mark.parametrize('model', ['disabled', 'unknown', {}, ['chosen'], 'x' * 201])
def test_invalid_selection_rejected_before_generation(app, model):
    response = app.test_client().post('/api/indicator/aiGenerate', json={'model': model})
    assert response.status_code == 400
    assert response.json['msg'] == 'ai_model_unavailable'


@pytest.mark.parametrize('stream', [False, True])
def test_call_and_stream_route_exact_selected_model(app, monkeypatch, stream):
    service = llm.LLMService(provider='openai')
    seen = []
    monkeypatch.setattr(service, 'is_configured', lambda *args: True)
    monkeypatch.setattr(llm, 'load_addon_config', lambda: {})
    def call(*args, **kwargs):
        seen.append((args, kwargs))
        return iter(['ok']) if stream else 'ok'
    monkeypatch.setattr(service, '_stream_openai_compatible' if stream else '_call_openai_compatible', call)
    with app.test_request_context('/api/indicator/aiGenerate', method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        if stream:
            assert list(service.stream_llm_api([], model='other')) == ['ok']
        else:
            assert service.call_llm_api([], model='other') == 'ok'
    assert seen and seen[0][0][1] == 'chosen'


def test_unsupported_route_does_not_accept_model_override(app):
    with app.test_request_context('/api/other', method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        assert selection.requested_model() is None


def test_atlas_gpt6_sampling_compatibility_is_provider_scoped():
    adapt = llm.LLMService._compatible_temperature
    assert adapt('openai/gpt-6-sol', 'https://api.atlascloud.ai/api/v1', 0.2) == 1
    assert adapt('deepseek-ai/deepseek-v3.2', 'https://api.atlascloud.ai/api/v1', 0.2) == 0.2
    assert adapt('openai/gpt-6-sol', 'https://other.example/v1', 0.2) == 0.2


@pytest.mark.parametrize('billing', ['true', 'false'])
def test_default_routing_and_limits_do_not_depend_on_billing(monkeypatch, billing):
    channel = {'id': 'relay', 'enabled': True, 'provider': 'custom',
               'default_model': 'default', 'models': [{'id': 'default', 'max_output': 8192}]}
    monkeypatch.setattr(catalog, 'load_catalog', lambda: {'channels': [channel], 'selected_channel': 'relay'})
    monkeypatch.setenv('BILLING_ENABLED', billing)
    monkeypatch.setenv('AI_CODE_GEN_MODEL', 'obsolete-model')
    monkeypatch.setattr(llm, 'load_addon_config', lambda: {'llm': {'max_tokens': 100}})
    app = Flask(__name__)
    with app.test_request_context('/'):
        service = llm.LLMService()
        assert service.provider == llm.LLMProvider.CUSTOM
        assert service.get_default_model() == 'default'
        assert service.get_code_generation_model() == 'default'
        assert service.get_max_tokens() == 8192
        assert (catalog.runtime_catalog() is None) == (billing == 'false')


def test_settings_schema_has_only_advanced_ai_behavior():
    from app.routes.settings import _effective_schema
    items = _effective_schema({})['ai']['items']
    keys = {item['key'] for item in items}
    assert {'OPENROUTER_TEMPERATURE', 'AI_ANALYSIS_CONSENSUS_TIMEFRAMES', 'JEV_ENABLED'} <= keys
    assert not {'LLM_PROVIDER', 'AI_CODE_GEN_MODEL', 'LLM_MAX_TOKENS', 'ATLASCLOUD_MODEL', 'ATLASCLOUD_API_KEY'} & keys


@pytest.mark.parametrize('path', sorted(selection.MODEL_PATHS))
def test_all_interactive_paths_select_model(app, path):
    with app.test_request_context(path, method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        assert selection.requested_model() == 'chosen'


@pytest.mark.parametrize('path', ['/api/factors/custom/generate', '/api/strategies/review-report', '/api/community/indicators/42/share-draft'])
@pytest.mark.parametrize('model', ['chosen', 'disabled'])
def test_additional_authoring_paths_enforce_catalogue(app, path, model):
    with app.test_request_context(path, method='POST', json={'model': model}):
        result = app.preprocess_request()
        if model == 'chosen':
            assert result is None
            assert llm.LLMService().get_code_generation_model() == 'chosen'
        else:
            assert result[1] == 400
            assert selection.requested_model() is None


@pytest.mark.parametrize('path', ['/api/community/indicators/42/share-draft/other', '/api/community/indicators/42', '/api/community/indicators/x/share-draft'])
def test_share_model_route_match_is_narrow(app, path):
    with app.test_request_context(path, method='POST', json={'model': 'chosen'}):
        assert app.preprocess_request() is None
        assert selection.requested_model() is None
