import json

import pytest
from flask import Flask, Response, jsonify

from app.services import ai_token_meter as meter
from app.services.ai_usage_receipt import init_ai_usage_receipts


def record(tokens=10, charged='0.123456', state='settled', aid='one'):
    meter._remember_receipt({'id': aid, 'usage': {'input': tokens, 'output': 2, 'cache_read': 3,
                            'cache_write': 4, 'total': tokens + 9}, 'charged': charged, 'state': state})


def test_multi_call_receipt_is_exact_and_scoped():
    with meter.billing_actor(1, 'test'):
        record()
        record(20, '0.000001', aid='two')
        receipt = meter.current_receipt()
        assert receipt['charged_credits'] == '0.123457'
        assert receipt['total_tokens'] == 48
        assert receipt['calls'] == 2
        assert receipt['usage_complete'] and not receipt['pending']
    with meter.billing_actor(2, 'test'):
        assert meter.current_receipt() is None


def test_missing_usage_never_looks_like_zero_usage_or_a_settled_hold():
    with meter.billing_actor(1, 'test'):
        record()
        meter._remember_receipt({'id': 'two', 'state': 'unknown', 'reserved': '100'})
        receipt = meter.current_receipt()
        assert receipt['total_tokens'] is None
        assert receipt['known_tokens'] == 19
        assert receipt['charged_credits'] == '0.123456'
        assert receipt['pending']


@pytest.mark.parametrize('streaming', [False, True])
def test_billing_disabled_still_reports_real_usage_without_wallet_access(monkeypatch, streaming):
    monkeypatch.setattr(meter, 'begin', lambda *args: None)
    monkeypatch.setattr(meter, 'settle', lambda *args: pytest.fail('Unbilled call must not settle'))

    class Service:
        def get_max_tokens(self): return 100

        @meter.metered()
        def call(self):
            meter.capture_usage({'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}})
            return 'ok'

        @meter.metered()
        def stream(self):
            meter.capture_usage({'usage': {'prompt_tokens': 10, 'completion_tokens': 2, 'total_tokens': 12}})
            yield 'ok'

    with meter.billing_actor(1, 'test'):
        list(Service().stream()) if streaming else Service().call()
        receipt = meter.current_receipt()
        assert receipt['total_tokens'] == 12
        assert receipt['charged_credits'] == '0.000000'
        assert not receipt['pending']
    assert meter._attempt.get() is None


def test_json_receipt_attaches_to_response_and_assistant():
    app = Flask(__name__)
    init_ai_usage_receipts(app)

    @app.get('/result')
    def result():
        record()
        return jsonify(code=1, data={'assistant_message': {'content': 'ok'}})

    @app.get('/empty')
    def empty(): return jsonify(code=1)

    client = app.test_client()
    payload = client.get('/result').get_json()
    assert payload['ai_usage'] == payload['data']['assistant_message']['ai_usage']
    assert 'ai_usage' not in client.get('/empty').get_json()


@pytest.mark.parametrize('terminal', ['event: done\ndata: {}\n\n', 'data: [DONE]\n\n', 'event: error\ndata: {}\n\n', 'data: {"error":"failed"}\n\n', ''])
def test_stream_receipt_emitted_once_before_terminal(terminal):
    app = Flask(__name__)
    init_ai_usage_receipts(app)

    @app.get('/stream')
    def stream():
        def chunks():
            yield 'data: {"content":"hello"}\n\n'
            record()
            if terminal: yield terminal
        return Response(chunks(), mimetype='text/event-stream')

    text = app.test_client().get('/stream').get_data(as_text=True)
    assert text.count('"ai_usage"') == 1
    receipt_frame = next(frame for frame in text.split('\n\n') if '"ai_usage"' in frame)
    assert json.loads(receipt_frame.removeprefix('data: '))['ai_usage']['charged_credits'] == '0.123456'
    if terminal: assert text.index('"ai_usage"') < text.index(terminal)


def test_background_result_carries_receipt():
    @meter.billable_task('test')
    def task(user_id):
        record()
        return {'answer': 'ok'}
    assert task(1)['ai_usage']['total_tokens'] == 19
    assert meter.current_receipt() is None


def test_research_pool_preserves_billing_owner_and_receipt():
    from app.services.research_agent import _submit
    with meter.billing_actor(37, 'research'):
        def worker():
            record()
            return meter.actor(None)['user_id']
        assert _submit(worker).result(timeout=5) == 37
        assert meter.current_receipt()['total_tokens'] == 19


def test_research_pool_preserves_request_owner():
    from flask import g
    from app.services.research_agent import _submit
    app = Flask(__name__)
    with app.test_request_context('/research'):
        g.user_id = 37
        assert _submit(lambda: meter.actor(None)['user_id']).result(timeout=5) == 37


def test_position_monitor_retains_usage_without_sending_notifications(monkeypatch):
    from types import SimpleNamespace
    from app.services import portfolio_monitor
    receipt = {'total_tokens': 7, 'charged_credits': '0.100000'}
    service = SimpleNamespace(analyze=lambda **kwargs: {'ai_usage': receipt})
    monkeypatch.setattr(portfolio_monitor, 'get_fast_analysis_service', lambda: service)
    result = portfolio_monitor._analyze_single_position({'market': 'Crypto', 'symbol': 'BTC/USDT'}, 'en-US', 1)
    assert result['ai_usage'] == receipt
