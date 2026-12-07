import pytest
from flask import Flask
from app.routes.settings import settings_blp
from app.routes.billing import billing_blp
from app.utils import auth
from app.services import ai_token_admin, ai_token_catalog


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(settings_blp, url_prefix='/api/settings')
    app.register_blueprint(billing_blp, url_prefix='/api/billing')
    return app.test_client()


@pytest.mark.parametrize('method,path', [('get', ''), ('put', ''), ('get', '/import'), ('post', '/discover'),
                                        ('post', '/recommend'), ('get', '/usage'), ('post', '/reconcile')])
def test_admin_endpoints_require_admin(client, monkeypatch, method, path):
    request = getattr(client, method)
    url = '/api/settings/ai-token-billing' + path
    assert request(url, json={}).status_code == 401
    monkeypatch.setattr(auth, 'verify_token', lambda _: {'user_id': 7, '_verified_user_role': 'user', '_verified_username': 'test'})
    assert request(url, json={}, headers={'Authorization': 'Bearer test'}).status_code == 403


def test_personal_usage_ignores_supplied_user_id(client, monkeypatch):
    monkeypatch.setattr(auth, 'verify_token', lambda _: {'user_id': 7, '_verified_user_role': 'user', '_verified_username': 'test'})
    calls = []
    monkeypatch.setattr(ai_token_admin, 'usage_statement', lambda uid: calls.append(uid) or [])
    response = client.get('/api/billing/ai-usage?user_id=8', headers={'Authorization': 'Bearer test'})
    assert response.status_code == 200 and calls == [7]


@pytest.mark.parametrize('role,path,expected_user', [
    ('user', '/api/billing/ai-usage', 7),
    ('admin', '/api/settings/ai-token-billing/usage', None),
])
def test_usage_routes_forward_pagination_without_accepting_tenant_override(client, monkeypatch, role, path, expected_user):
    monkeypatch.setattr(auth, 'verify_token', lambda _: {'user_id': 7, '_verified_user_role': role, '_verified_username': 'test'})
    calls = []
    result = {'items': [], 'total': 123, 'page': 7, 'page_size': 10}
    def statement(user_id=None, **kwargs):
        calls.append((user_id, kwargs))
        return result
    monkeypatch.setattr(ai_token_admin, 'usage_statement', statement)
    assert client.get(path + '?page=7&page_size=10').status_code == 401
    response = client.get(path + '?page=7&page_size=10&user_id=8', headers={'Authorization': 'Bearer test'})
    assert response.json == {'code': 1, 'msg': 'success', 'data': result}
    assert calls == [(expected_user, {'page': '7', 'page_size': '10'})]


def test_admin_get_never_returns_secret(client, monkeypatch):
    monkeypatch.setattr(auth, 'verify_token', lambda _: {'user_id': 7, '_verified_user_role': 'admin', '_verified_username': 'test'})
    monkeypatch.setattr(ai_token_catalog, 'load_catalog', lambda: {'channels': [{'encrypted_key': 'private-secret', 'api_key': 'private-clear'}]})
    response = client.get('/api/settings/ai-token-billing', headers={'Authorization': 'Bearer test'})
    assert response.status_code == 200
    assert 'private-' not in response.get_data(as_text=True)


def test_rate_validation_returns_actionable_model_and_field(client, monkeypatch):
    from app.services.ai_token_pricing import MeteringError
    monkeypatch.setattr(auth, 'verify_token', lambda _: {'user_id': 7, '_verified_user_role': 'admin', '_verified_username': 'test'})
    details = {'channel': 'test', 'model': 'test-model', 'field': 'cache_write'}
    def fail(payload):
        raise MeteringError('missing_model_rate', details)
    monkeypatch.setattr(ai_token_catalog, 'save_catalog', fail)
    response = client.put('/api/settings/ai-token-billing', json={}, headers={'Authorization': 'Bearer test'})
    assert response.status_code == 400
    assert response.json['msg'] == 'missing_model_rate'
    assert response.json['data'] == details


@pytest.mark.parametrize('error,expected', [('model_discovery_key_required', 'model_discovery_key_required'), ('private-key', 'model_discovery_failed')])
def test_discovery_only_exposes_allowlisted_error_codes(client, monkeypatch, error, expected):
    from app.services.ai_token_pricing import MeteringError
    monkeypatch.setattr(auth, 'verify_token', lambda _: {'user_id': 7, '_verified_user_role': 'admin', '_verified_username': 'test'})
    def fail(*args):
        raise MeteringError(error)
    monkeypatch.setattr(ai_token_admin, 'discover_models', fail)
    response = client.post('/api/settings/ai-token-billing/discover', json={'channel_id': 'test'}, headers={'Authorization': 'Bearer test'})
    assert response.status_code == 400
    assert response.json['msg'] == expected


@pytest.mark.parametrize('reasoning,expected_reasoning', [
    (None, None),
    ({'mode': 'effort', 'options': ['high', 'low', 'invalid'], 'internal': 'private-meta'},
     {'mode': 'effort', 'options': ['low', 'high']}),
    ({'mode': 'unknown', 'internal': 'private-meta'}, None),
])
def test_personal_models_require_login_and_only_expose_enabled_models(client, monkeypatch, reasoning, expected_reasoning):
    from app.services import ai_model_selection
    assert client.get('/api/billing/ai-models').status_code == 401
    monkeypatch.setattr(auth, 'verify_token', lambda _: {'user_id': 7, '_verified_user_role': 'user', '_verified_username': 'test'})
    channel = {'default_model': 'safe', 'provider': 'openrouter', 'encrypted_key': 'private-secret', 'base_url': 'private-url',
               'models': [{'id': 'safe', 'enabled': True, 'usage_verified': True, 'rates': {}, 'reasoning': reasoning},
                          {'id': 'disabled', 'enabled': False, 'usage_verified': True},
                          {'id': 'unverified', 'enabled': True, 'usage_verified': False}]}
    monkeypatch.setattr(ai_model_selection, 'available_models', lambda: ({'revision': 1}, channel))
    response = client.get('/api/billing/ai-models', headers={'Authorization': 'Bearer test'})
    assert response.status_code == 200
    assert response.json['data']['models'] == [{'id': 'safe', 'rates': {}, 'reasoning': expected_reasoning}]
    assert 'private-' not in response.get_data(as_text=True)
