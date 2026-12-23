from types import SimpleNamespace

import pytest
from flask import Flask

from app.routes.user import user_blp
from app.services import ai_credit_statement, billing_service
from app.utils import auth


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.register_blueprint(user_blp, url_prefix='/api/user')
    monkeypatch.setattr(auth, 'verify_token', lambda _: {
        'user_id': 7, '_verified_user_role': 'user', '_verified_username': 'test'})
    return app.test_client()


def test_statement_requires_auth_and_ignores_tenant_override(client, monkeypatch):
    calls = []
    monkeypatch.setattr(ai_credit_statement, 'credit_statement',
                        lambda *args: calls.append(args) or {'items': [], 'total': 0})
    url = '/api/user/my-credits-log?view=statement&page=3&page_size=10&user_id=8'
    assert client.get(url).status_code == 401
    result = client.get(url, headers={'Authorization': 'Bearer test'})
    assert result.json['code'] == 1
    assert calls == [(7, 3, 10)]


def test_raw_remains_default_and_unknown_view_is_rejected(client, monkeypatch):
    calls = []
    monkeypatch.setattr(billing_service, 'get_billing_service', lambda: SimpleNamespace(
        get_credits_log=lambda *args: calls.append(args) or {'items': []}))
    headers = {'Authorization': 'Bearer test'}
    assert client.get('/api/user/my-credits-log', headers=headers).json['code'] == 1
    assert calls == [(7, 1, 20)]
    assert client.get('/api/user/my-credits-log?view=other', headers=headers).status_code == 400


def test_statement_failure_is_not_reported_as_empty_history_or_exposed(client, monkeypatch):
    def fail(*args):
        raise RuntimeError('private database details')
    monkeypatch.setattr(ai_credit_statement, 'credit_statement', fail)
    response = client.get('/api/user/my-credits-log?view=statement', headers={'Authorization': 'Bearer test'})
    assert response.status_code == 500
    assert response.json == {'code': 0, 'msg': 'credits_log_unavailable', 'data': None}


def test_admin_credit_history_requires_admin_and_valid_target(client, monkeypatch):
    url = '/api/user/credits-log?view=spending'
    headers = {'Authorization': 'Bearer test'}
    calls = []
    monkeypatch.setattr(ai_credit_statement, 'credit_statement',
                        lambda *args, **kw: calls.append((args, kw)) or {'items': [], 'total': 0})
    assert client.get(url + '&user_id=8').status_code == 401
    assert client.get(url + '&user_id=8', headers=headers).status_code == 403
    monkeypatch.setattr(auth, 'verify_token', lambda _: {
        'user_id': 7, '_verified_user_role': 'admin', '_verified_username': 'admin'})
    for suffix in ('', '&user_id=-1', '&user_id=abc'):
        assert client.get(url + suffix, headers=headers).status_code == 400
    assert client.get('/api/user/credits-log?view=other&user_id=8', headers=headers).status_code == 400
    result = client.get(url + '&user_id=8&page=3&page_size=110', headers=headers)
    assert result.json['data']['view'] == 'spending'
    assert calls == [((8, 3, 100), {'spending_only': True})]


def test_admin_raw_ledger_remains_default_and_errors_are_safe(client, monkeypatch):
    monkeypatch.setattr(auth, 'verify_token', lambda _: {
        'user_id': 7, '_verified_user_role': 'admin', '_verified_username': 'admin'})
    calls = []
    monkeypatch.setattr(billing_service, 'get_billing_service', lambda: SimpleNamespace(
        get_credits_log=lambda *args: calls.append(args) or {'items': []}))
    headers = {'Authorization': 'Bearer test'}
    url = '/api/user/credits-log?user_id=8&page=-2'
    assert client.get(url, headers=headers).json['data'] == {'items': []}
    assert calls == [(8, 1, 20)]

    def fail(*args, **kwargs):
        raise RuntimeError('private details')
    monkeypatch.setattr(ai_credit_statement, 'credit_statement', fail)
    response = client.get(url + '&view=spending', headers=headers)
    assert response.status_code == 500
    assert response.json == {'code': 0, 'msg': 'credits_log_unavailable', 'data': None}
