"""Regression coverage for CI findings at model and HTTP trust boundaries."""
from contextlib import contextmanager
from inspect import unwrap
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import g

from app.utils.model_text import json_object_text, strip_code_fence
from app.utils.public_errors import public_error_message


@pytest.mark.parametrize(('text', 'language', 'expected'), [
    ('```json\n{"ok": true}\n```', 'json', '{"ok": true}'),
    ('```JSON {"ok": true} ```', 'json', '{"ok": true}'),
    ('```PYTHON\nprint(1)\n```', 'python', 'print(1)'),
    ('plain ``` inner text', 'json', 'plain ``` inner text'),
    ('x' + ' ' * 100_000, 'json', 'x'),
])
def test_model_fences_are_removed_without_backtracking(text, language, expected):
    assert strip_code_fence(text, language) == expected


def test_json_span_preserves_original_greedy_extraction_without_backtracking():
    assert json_object_text('before {"a": {"b": 1}} after') == '{"a": {"b": 1}}'
    assert json_object_text('{' * 100_000) is None
    assert json_object_text('}{') is None


def test_indicator_checks_accept_whitespace_without_ambiguous_regexes():
    from app.services.indicator_code_quality import _has_strategy_annotations, _param_read_names
    assert _param_read_names("params  . get( 'length', 10)") == {'length'}
    assert _param_read_names('params' + ' ' * 100_000) == set()
    assert _has_strategy_annotations('  # signal_form : four_way')
    assert _has_strategy_annotations('  timeframe: 1h')
    assert not _has_strategy_annotations(' ' * 100_000)


@pytest.mark.parametrize(('symbol', 'expected'), [('BRK-B', 'BRK.B'), ('BRK.B', 'BRK.B'),
    ('ABC-DD', 'ABC-DD'), ('AB-CD-E', 'AB-CD-E'), ('\u00c9-A', '\u00c9-A'), ('0' * 100_000, '0' * 100_000)])
def test_equity_class_share_normalization(symbol, expected):
    from app.services.market.data_scope import canonical_equity_symbol
    assert canonical_equity_symbol('USStock', symbol) == expected


def test_only_known_business_errors_can_reach_responses():
    allowed = {'researchTask.notFound'}
    assert public_error_message(ValueError('researchTask.notFound'), allowed, 'failed') == 'researchTask.notFound'
    assert public_error_message(ValueError('postgres://private.example/secret\nTraceback'), allowed, 'failed') == 'failed'
    from app.services.ai_token_pricing import MeteringError
    assert MeteringError('insufficient_credits').public_code == 'insufficient_credits'
    assert MeteringError('provider response with credentials').public_code == 'invalid_catalog'


@pytest.mark.parametrize(('action', 'method', 'body', 'dependency', 'expected'), [
    ('start_research', 'POST', {}, 'start', 400),
    ('cancel_research', 'POST', {}, 'cancel', 404),
    ('approve_research', 'POST', {}, 'approve', 404),
])
def test_research_routes_do_not_return_exception_details(app, monkeypatch, action, method, body, dependency, expected):
    from app.routes import copilot_research as routes
    target = routes.store if dependency == 'approve' else routes.service
    monkeypatch.setattr(target, dependency, Mock(side_effect=ValueError('private-database-password')))
    with app.test_request_context('/api/ai/research-tasks', method=method, json=body):
        g.user_id = 7
        handler = unwrap(getattr(routes, action))
        response = app.make_response(handler() if action == 'start_research' else handler('task-id'))
        assert response.status_code == expected
        assert 'private-database-password' not in response.get_data(as_text=True)


def test_agent_validation_preserves_public_not_found_and_hides_internal_errors(app, monkeypatch):
    from app.routes.agent_v1 import notifications
    monkeypatch.setattr(notifications, 'current_user_id', lambda: 7)
    for message, status, public in [('Task not found', 404, 'Task not found'), ('private-database-password', 400, 'invalid_request')]:
        monkeypatch.setattr(notifications._alerts, 'update_task', Mock(side_effect=ValueError(message)))
        with app.test_request_context('/notifications/signal-alerts/1', method='PATCH', json={}):
            response, actual_status = notifications.update_signal_alert.__wrapped__(1)
            assert actual_status == status
            assert response.get_json()['message'] == public


def test_password_fallback_uses_slow_salted_hashes(monkeypatch):
    from app.services import user_service
    monkeypatch.setattr(user_service, 'HAS_BCRYPT', False)
    service = user_service.UserService.__new__(user_service.UserService)
    first = service.hash_password('test-password')
    second = service.hash_password('test-password')
    assert first.startswith('pbkdf2_sha256$600000$')
    assert first != second
    assert service.verify_password('test-password', first)
    assert not service.verify_password('wrong-password', first)
    assert not service.verify_password('test-password', first.replace('$600000$', '$1$'))
    assert not service.verify_password('test-password', 'pbkdf2_sha256$invalid')


def test_legacy_password_is_upgraded_only_after_successful_verification(monkeypatch):
    from app.services import user_service
    service = user_service.UserService.__new__(user_service.UserService)
    legacy = 'sha256$0123456789abcdef0123456789abcdef$8eecc5ab6aa4a3dc495fc6b963ecd56ed159aac5262722a3f519ce87a016f690'
    monkeypatch.setattr(service, 'get_user_by_username', lambda _: {'id': 7, 'status': 'active', 'password_hash': legacy})
    upgrade = Mock()
    monkeypatch.setattr(service, '_upgrade_password_hash', upgrade)
    assert service.authenticate('legacy', 'wrong', update_last_login=False) is None
    upgrade.assert_not_called()
    user = service.authenticate('legacy', 'legacy-password', update_last_login=False)
    upgrade.assert_called_once_with(7, 'legacy-password', legacy)
    assert user == {'id': 7, 'status': 'active'}


def test_password_upgrade_handles_passwords_longer_than_bcrypt_limit():
    from app.services.user_service import UserService
    service = UserService.__new__(UserService)
    password = 'long-password-' * 10
    encoded = service.hash_password(password)
    assert encoded.startswith('pbkdf2_sha256$')
    assert service.verify_password(password, encoded)
    assert not service.verify_password('test', 'sha256$bad$hash')


def test_password_upgrade_cannot_overwrite_a_concurrent_reset(monkeypatch):
    from app.services import user_service
    service = user_service.UserService.__new__(user_service.UserService)
    monkeypatch.setattr(service, 'hash_password', lambda _: 'new-hash')
    cursor = Mock()
    db = SimpleNamespace(cursor=lambda: cursor, commit=Mock())
    @contextmanager
    def connection():
        yield db
    monkeypatch.setattr(user_service, 'get_db_connection', connection)
    service._upgrade_password_hash(7, 'test-password', 'old-hash')
    sql, values = cursor.execute.call_args.args
    assert 'WHERE id = ? AND password_hash = ?' in sql
    assert values == ('new-hash', 7, 'old-hash')
    db.commit.assert_called_once()
