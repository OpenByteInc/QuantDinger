from types import SimpleNamespace

import pytest
from flask import Flask, g

from app.services import ai_token_meter as meter
from app.services import llm
from app.services.ai_token_pricing import MeteringError


def test_chat_stream_fallback_shares_idempotency_scope():
    app = Flask(__name__)
    actors = []
    for suffix in ('/stream', ''):
        with app.test_request_context('/api/ai/chat/message' + suffix, headers={'Idempotency-Key': 'same-request'}):
            g.user_id = 7
            actors.append(meter.actor(None))
    assert actors[0]['key'] == actors[1]['key']


def test_unpriced_model_rejected_before_reservation(monkeypatch):
    monkeypatch.setattr(meter, 'runtime_catalog', lambda: {'mode': 'enforced', 'max_attempts': 8, 'pilot_users': [], 'channels': []})
    with meter.billing_actor(7, 'test'):
        with pytest.raises(MeteringError, match='meter_model_not_priced'):
            meter.begin(None, {'model': 'unknown', 'base_url': 'https://example.com'}, 'openai')


def test_selected_channel_preserves_exact_model_and_credentials(monkeypatch):
    monkeypatch.setattr(llm, 'selected_channel', lambda: {'provider': 'custom', 'base_url': 'https://relay.example/v1', 'default_model': 'vendor/model'})
    monkeypatch.setattr(llm, 'channel_key', lambda _: 'isolated-test-key')
    service = llm.LLMService()
    assert service.provider == llm.LLMProvider.CUSTOM
    assert service.get_base_url() == 'https://relay.example/v1'
    assert service.get_default_model() == 'vendor/model'
    assert service.get_api_key() == 'isolated-test-key'
    assert service._normalize_model_for_provider('vendor/model', llm.LLMProvider.CUSTOM) == 'vendor/model'


def test_celery_redelivery_retains_billing_identity(monkeypatch):
    import celery
    monkeypatch.setattr(celery, 'current_task', SimpleNamespace(request=SimpleNamespace(id='same-task')))

    @meter.billable_task('translation')
    def task(user_id):
        return dict(meter.actor(None))

    assert task(7)['key'] == task(7)['key'] == 'translation:same-task'
    assert meter._actor.get() is None


def test_meter_budget_errors_are_not_swallowed_by_safe_llm(monkeypatch):
    service = llm.LLMService()
    def fail(*args, **kwargs):
        raise MeteringError('meter_budget_exceeded')
    monkeypatch.setattr(service, 'call_llm_api', fail)
    with pytest.raises(MeteringError, match='meter_budget_exceeded'):
        service.safe_call_llm('system', 'user', {})


def test_intent_classifier_never_falls_back_after_billing_rejection(monkeypatch):
    from app.routes import ai_chat

    def reject(*args, **kwargs):
        raise MeteringError('meter_duplicate_request')

    monkeypatch.setattr(ai_chat.LLMService, 'safe_call_llm', reject)
    monkeypatch.setattr(ai_chat.LLMService, 'is_configured', lambda self: True)
    with pytest.raises(MeteringError, match='meter_duplicate_request'):
        ai_chat._classify_agent_intent('Explain drawdown.', [], {}, 'en-US')


@pytest.mark.parametrize('status,rejected', [(400, True), (401, True), (429, True), (408, False), (500, False), (None, False)])
@pytest.mark.parametrize('streaming', [False, True])
def test_definitive_rejections_release_but_timeouts_remain_unknown(monkeypatch, status, rejected, streaming):
    current = {'id': 'test-attempt'}
    settled = []
    monkeypatch.setattr(meter, 'begin', lambda *args: current)
    monkeypatch.setattr(meter, 'settle', lambda state, success: settled.append((dict(state), success)))

    class Failure(Exception):
        status_code = status

    class Model:
        @meter.metered()
        def call(self):
            raise Failure()

        @meter.metered()
        def stream(self):
            raise Failure()
            yield

    with pytest.raises(Failure):
        list(Model().stream()) if streaming else Model().call()
    assert len(settled) == 1 and settled[0][1] is False
    assert bool(settled[0][0].get('rejected')) is rejected
    assert meter._attempt.get() is None
