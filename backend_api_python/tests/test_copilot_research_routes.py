from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask
from flask_smorest import Api

from app.routes import copilot_research as routes
from app.services.copilot_agent import model_context as routing
from app.services import ai_model_selection, ai_reasoning, ai_token_catalog, ai_token_meter


@pytest.fixture
def client(monkeypatch):
    app = Flask(__name__)
    app.config.update(API_TITLE='test', API_VERSION='1', OPENAPI_VERSION='3.0.3')
    from app.utils import auth
    monkeypatch.setattr(auth, 'verify_token', lambda _: {
        'user_id': 7, '_verified_user_role': 'user', '_verified_username': 'test'})
    api = Api(app)
    api.register_blueprint(routes.blp, url_prefix='/api/ai')
    return app.test_client()


def test_dispatch_failure_does_not_inject_task_or_exception_text_into_logs(monkeypatch, caplog):
    from app.services.copilot_agent import service
    from app.tasks.copilot_agent import advance_research

    task_id = 'untrusted\r\nforged audit entry'
    enqueue = Mock(side_effect=RuntimeError('broker\r\nforged error entry'))
    monkeypatch.setattr(advance_research, 'apply_async', enqueue)
    with caplog.at_level('WARNING', logger=service.logger.name):
        service.dispatch(task_id, 7, delay=3)

    enqueue.assert_called_once_with(args=[task_id, 7], countdown=3)
    record = next(record for record in caplog.records if 'Research dispatch deferred' in record.getMessage())
    assert 'RuntimeError' in record.getMessage()
    assert '\n' not in record.getMessage() and '\r' not in record.getMessage()
    assert 'forged' not in record.getMessage()
    assert record.exc_info is None


def test_worker_model_context_pins_channel_and_reasoning(monkeypatch):
    config = {'selected_channel': 'a', 'channels': [
        {'id': 'a', 'enabled': True, 'provider': 'openrouter', 'default_model': 'other', 'models': []},
        {'id': 'b', 'enabled': True, 'provider': 'openrouter', 'models': [
            {'id': 'chosen', 'enabled': True, 'usage_verified': True,
             'reasoning': {'mode': 'effort', 'options': ['high']}}]},
    ]}
    monkeypatch.setattr(ai_token_catalog, 'load_catalog', lambda: config)
    monkeypatch.setenv('BILLING_ENABLED', 'true')
    with routing.model_context('chosen', 'b', 'high'):
        assert ai_model_selection.requested_model() == 'chosen'
        assert ai_token_catalog.selected_channel()['id'] == 'b'
        assert ai_reasoning.request_reasoning_payload('chosen') == {'reasoning': {'effort': 'high'}}
        assert ai_reasoning.request_reasoning_payload('other') == {}
        assert ai_token_catalog.runtime_catalog() is config
    assert ai_model_selection.requested_model() is None
    assert ai_token_catalog.selected_channel()['id'] == 'a'
    with pytest.raises(ValueError):
        routing.resolve('chosen', 'b', 'max')
    config['channels'][1]['enabled'] = False
    with pytest.raises(ValueError):
        routing.resolve('chosen', 'b')


def test_background_actor_limits_budget_and_continues_ordinals(monkeypatch):
    config = {'max_attempts': 8, 'run_budget': '500', 'revision': 1,
              'channels': [{'id': 'test', 'enabled': True, 'base_url': 'https://example.test', 'models': [
                  {'id': 'test', 'enabled': True, 'usage_verified': True, 'max_input': 10000, 'max_output': 10,
                   'rates': {'input': '1', 'output': '2', 'cache_read': None, 'cache_write': None}}]}]}
    monkeypatch.setattr(ai_token_meter, 'runtime_catalog', lambda: config)
    start_attempt = Mock()
    monkeypatch.setattr(ai_token_meter, 'start_attempt', start_attempt)
    with ai_token_meter.billing_actor(7, 'copilot_research', 'copilot:test', budget='100', ordinal=2):
        ai_token_meter.begin(SimpleNamespace(get_max_tokens=lambda: 10), {'base_url': 'https://example.test', 'model': 'test', 'messages': []}, 'openai')
    actor, budget, *_ = start_attempt.call_args.args
    assert actor['ordinal'] == 3
    assert actor['key'] == 'copilot:test'
    assert budget == 100


def test_unauthenticated_task_access_rejected(monkeypatch):
    app = Flask(__name__)
    app.config.update(API_TITLE='test', API_VERSION='1', OPENAPI_VERSION='3.0.3')
    Api(app).register_blueprint(routes.blp, url_prefix='/api/ai')
    getter = Mock()
    monkeypatch.setattr(routes.store, 'get', getter)
    response = app.test_client().get('/api/ai/research-tasks/other-user-task')
    assert response.status_code == 401
    getter.assert_not_called()


def test_http_routes_pass_only_authenticated_owner(client, monkeypatch):
    getter = Mock(return_value=None)
    monkeypatch.setattr(routes.store, 'get', getter)
    response = client.get('/api/ai/research-tasks/other-user-task?user_id=999', headers={'Authorization': 'Bearer fixture'})
    assert response.status_code == 404
    getter.assert_called_once_with('other-user-task', 7)


def test_start_validates_backtest_ownership_before_persisting(monkeypatch):
    from app.services.copilot_agent import service
    from app.services.backtest_review import BacktestReviewService
    monkeypatch.setenv('CELERY_TASKS_ENABLED', 'true')
    monkeypatch.setattr(service, 'validate_request', lambda _: {'run_id': 123})
    monkeypatch.setattr(BacktestReviewService, 'owned_run', Mock(side_effect=ValueError('backtestChat.runUnavailable')))
    create = Mock()
    monkeypatch.setattr(service.store, 'create', create)
    with pytest.raises(ValueError, match='runUnavailable'):
        service.start(7, {}, 'request-key')
    create.assert_not_called()


def test_worker_error_cancels_child_before_marking_task_terminal(monkeypatch):
    from contextlib import nullcontext
    from app.services.copilot_agent import service, graph, skills
    state = {'phase': 'wait', 'request': {}}
    row = {'state': state, 'cancelled': False, 'status': 'waiting'}
    monkeypatch.setattr(service.store, 'worker_lock', lambda _: nullcontext(True))
    monkeypatch.setattr(service.store, 'get', lambda *_: row)
    monkeypatch.setattr(graph.ResearchGraph, 'run', Mock(side_effect=RuntimeError('poll failed')))
    cancelled = Mock()
    monkeypatch.setattr(skills.ResearchSkills, 'cancel', cancelled)

    def save(failed):
        cancelled.assert_called_once_with(state)
        row['status'] = failed['status']
        return True

    monkeypatch.setattr(service.store, 'save', save)
    service.advance('fixture', 7)
    assert row['status'] == 'attention'
