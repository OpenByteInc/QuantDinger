import copy
from unittest.mock import Mock

import pytest
from flask import Flask

from app.routes import settings
from app.services.settings import schema
from app.services.settings.schema import ai, billing, operations, product, research, trading
from app.services.settings.schema import policy
from app.utils import auth


@pytest.mark.parametrize('method,path', [
    ('get', '/schema'), ('get', '/values'), ('post', '/save'),
    ('get', '/market-catalog'), ('post', '/market-catalog/sync'),
    ('get', '/instrument-catalog'), ('get', '/openrouter-balance'),
    ('post', '/test-connection'), ('get', '/advertisements'), ('put', '/advertisements'),
    ('get', '/ai-token-billing'), ('put', '/ai-token-billing'),
    ('get', '/ai-token-billing/import'), ('post', '/ai-token-billing/discover'),
    ('post', '/ai-token-billing/recommend'), ('get', '/ai-token-billing/usage'),
    ('post', '/ai-token-billing/reconcile'),
])
def test_settings_admin_boundaries_survive_schema_extraction(monkeypatch, method, path):
    application = Flask(__name__)
    application.register_blueprint(settings.settings_blp, url_prefix='/api/settings')
    request = getattr(application.test_client(), method)
    assert request('/api/settings' + path, json={}).status_code == 401
    monkeypatch.setattr(auth, 'verify_token', lambda _: {
        'user_id': 7, 'role': 'admin',
        '_verified_user_role': 'user', '_verified_username': 'regular-user',
    })
    assert request('/api/settings' + path, json={}, headers={'Authorization': 'Bearer test'}).status_code == 403


def test_settings_schema_has_one_owner_and_stable_group_order():
    assert settings.CONFIG_SCHEMA is schema.CONFIG_SCHEMA
    assert list(schema.CONFIG_SCHEMA) == [
        'features', 'brand', 'contact', 'social', 'legal', 'auth', 'ai',
        'trading', 'strategy_runtime', 'market_modules', 'data_source',
        'macro_tools', 'market_intelligence', 'search', 'email', 'sms',
        'agent', 'network', 'security', 'billing',
    ]
    groups = []
    for module in (product, ai, trading, research, operations, billing):
        for key, group in module.SCHEMA.items():
            groups.append(key)
            assert schema.CONFIG_SCHEMA[key] is group
    assert len(groups) == len(set(groups))


def test_route_policy_exports_keep_the_shared_policy_objects():
    for name in (
        'ADVANCED_KEYS', 'FIXED_TOKEN_IDENTIFIERS', 'DEPLOYMENT_ONLY_SETTINGS',
        'RESTART_REQUIRED_SETTINGS', 'STRATEGY_RUNTIME_SETTINGS',
        'TRADING_RUNTIME_SETTINGS', 'AGENT_RUNTIME_SETTINGS',
    ):
        assert getattr(settings, name) is getattr(policy, name)


def test_request_annotations_do_not_mutate_shared_schema():
    original = copy.deepcopy(schema.CONFIG_SCHEMA)
    annotated = settings._effective_schema({'BILLING_ENABLED': 'true'})
    assert annotated is not schema.CONFIG_SCHEMA
    for group_key, group in annotated.items():
        for item in group['items']:
            assert item['is_advanced'] == (item['key'] in policy.ADVANCED_KEYS)
            original_item = next(value for value in schema.CONFIG_SCHEMA[group_key]['items'] if value['key'] == item['key'])
            assert item is not original_item
    settings._effective_schema({'BILLING_ENABLED': 'false'})
    assert schema.CONFIG_SCHEMA == original
    assert 'billing' in schema.CONFIG_SCHEMA


@pytest.fixture
def admin_settings_client(monkeypatch):
    application = Flask(__name__)
    application.register_blueprint(settings.settings_blp, url_prefix='/api/settings')
    monkeypatch.setattr(auth, 'verify_token', lambda _: {
        'user_id': 1, 'role': 'admin',
        '_verified_user_role': 'admin', '_verified_username': 'test-admin',
    })
    client = application.test_client()
    client.environ_base['HTTP_AUTHORIZATION'] = 'Bearer test'
    return client


@pytest.mark.parametrize('billing_enabled', [False, True])
@pytest.mark.parametrize('has_secrets', [False, True])
def test_full_schema_and_values_keep_passwords_private(
    admin_settings_client, monkeypatch, billing_enabled, has_secrets,
):
    original = copy.deepcopy(schema.CONFIG_SCHEMA)
    env = {'BILLING_ENABLED': str(billing_enabled), 'POSTGRES_PASSWORD': 'hidden-test-value'}
    for group in schema.CONFIG_SCHEMA.values():
        for item in group['items']:
            if item['type'] == 'password' and has_secrets:
                env[item['key']] = 'private-test-value'
    monkeypatch.setattr(settings, 'read_env_file', lambda: dict(env))

    schema_response = admin_settings_client.get('/api/settings/schema')
    values_response = admin_settings_client.get('/api/settings/values')
    assert schema_response.status_code == values_response.status_code == 200
    fields = schema_response.get_json()['data']
    values = values_response.get_json()['data']
    assert set(fields) == set(values)
    assert ('billing' in fields) is billing_enabled
    assert 'private-test-value' not in values_response.get_data(as_text=True)
    assert 'hidden-test-value' not in values_response.get_data(as_text=True)
    password_count = 0
    for group_key, group in fields.items():
        expected_keys = set()
        for item in group['items']:
            key = item['key']
            expected_keys.add(key)
            if item['type'] == 'password':
                password_count += 1
                expected_keys.add(key + '_configured')
                assert values[group_key][key] == ''
                assert values[group_key][key + '_configured'] is has_secrets
            else:
                assert values[group_key][key] == env.get(key, item.get('default', ''))
        assert set(values[group_key]) == expected_keys
    assert password_count > 0
    assert schema.CONFIG_SCHEMA == original


@pytest.mark.parametrize('group,key,value', [
    ('brand', 'BRAND_APP_NAME', 'Test Brand'),
    ('ai', 'JEV_MODEL', 'test-model'),
    ('trading', 'MAKER_WAIT_SEC', '17'),
    ('data_source', 'TIINGO_TIMEOUT', '17'),
    ('network', 'LLM_PROXY_URL', 'http://127.0.0.1:9999'),
    ('billing', 'USDT_PAY_ENABLED', 'True'),
])
def test_each_schema_module_keeps_save_read_and_restart_contracts(
    admin_settings_client, monkeypatch, group, key, value,
):
    original = copy.deepcopy(schema.CONFIG_SCHEMA)
    env = {'BILLING_ENABLED': 'true', 'POSTGRES_PASSWORD': 'hidden-test-value'}
    monkeypatch.setattr(settings, 'read_env_file', lambda: dict(env))

    def persist(values):
        env.update(values)
        return True

    write = Mock(side_effect=persist)
    monkeypatch.setattr(settings, 'write_env_file', write)
    runtime_calls = {}
    for name in ('clear_config_cache', 'reload_runtime_env', 'refresh_runtime_services'):
        runtime_calls[name] = Mock()
        monkeypatch.setattr(settings, name, runtime_calls[name])

    response = admin_settings_client.post('/api/settings/save', json={group: {key: value}})
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['code'] == 1
    assert payload['data']['updated_keys'] == [key]
    requires_restart = key in policy.RESTART_REQUIRED_SETTINGS
    assert payload['data']['requires_restart'] is requires_restart
    assert payload['data']['restart_required_keys'] == ([key] if requires_restart else [])
    assert payload['data']['hot_reloaded_keys'] == ([] if requires_restart else [key])
    for runtime_call in runtime_calls.values():
        assert runtime_call.call_count == (0 if requires_restart else 1)
    write.assert_called_once()
    assert env['POSTGRES_PASSWORD'] == 'hidden-test-value'
    values = admin_settings_client.get('/api/settings/values').get_json()['data']
    assert values[group][key] == value
    assert schema.CONFIG_SCHEMA == original
