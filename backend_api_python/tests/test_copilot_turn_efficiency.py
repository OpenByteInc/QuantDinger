import copy
import json
from unittest.mock import Mock

import pytest
from flask import Flask, g

from app.services.copilot_agent import routing_ticket
from app.services.copilot_agent.context import backtest_context
from app.services.copilot_agent.failures import mark_failure
from app.services.ai_token_meter import combine_receipts, output_limit, current_receipt


def receipt(ids, credits='1.25', tokens=100):
    return {'attempt_ids': ids, 'charged_credits': credits, 'calls': len(ids), 'total_tokens': tokens,
            'known_tokens': tokens, 'input_tokens': tokens, 'usage_complete': True, 'pending': False}


def test_server_ticket_reuses_one_classification_and_receipt(monkeypatch):
    from app.routes import ai_chat
    classifier = Mock(return_value={'workflow': 'chat'})
    monkeypatch.setattr(ai_chat, '_classify_agent_intent', classifier)
    data = {'session_id': 8, 'model': 'model', 'message': 'Explain run 118', 'attachments': [], 'language': 'en-US'}
    data['routing_ticket'] = routing_ticket.issue(7, data, {'workflow': 'platform_agent'}, receipt(['route']))
    app = Flask(__name__)
    with app.test_request_context(json=data):
        g.user_id = 7
        assert ai_chat._get_or_classify_agent_intent(data['message'], [], {}, 'en-US')['workflow'] == 'platform_agent'
        assert current_receipt()['charged_credits'] == '1.25'
    classifier.assert_not_called()
    for key, value in [('session_id', 9), ('model', 'other'), ('message', 'Deploy'), ('language', 'zh-CN')]:
        assert routing_ticket.read(7, {**data, key: value}) is None
    assert routing_ticket.read(8, data) is None
    assert routing_ticket.read(7, {**data, 'routing_ticket': data['routing_ticket'] + 'tampered'}) is None


def test_expired_ticket_is_not_trusted(monkeypatch):
    data = {'message': 'read'}
    monkeypatch.setattr('itsdangerous.timed.TimestampSigner.get_timestamp', lambda _: 100)
    data['routing_ticket'] = routing_ticket.issue(7, data, {}, None)
    monkeypatch.setattr('itsdangerous.timed.TimestampSigner.get_timestamp', lambda _: 401)
    assert routing_ticket.read(7, data) is None


def test_task_failure_preserves_successful_read_and_names_failed_phase():
    state = {'phase': 'decide', 'events': [{'skill': 'backtest.read', 'status': 'completed'}]}
    mark_failure(state, RuntimeError('meter_budget_exceeded'))
    assert state['error'] == 'researchTask.budgetExceeded'
    assert state['failure']['phase'] == 'decide'
    assert state['events'][0]['status'] == 'completed'
    mark_failure(state, RuntimeError('https://private-provider.example/secret'))
    assert 'private-provider' not in json.dumps(state)


def test_task_status_returns_phase_and_events_without_reading_backtest(monkeypatch):
    from app.services.copilot_agent import store
    from app.services.copilot_agent.conversation_tools import ConversationTools
    task = {'request': {'session_id': 8}, 'status': 'attention', 'state': {'phase': 'decide',
            'events': [{'skill': 'backtest.read', 'status': 'completed'}], 'failure': {'code': 'meter_budget_exceeded'},
            'error': 'researchTask.budgetExceeded'}}
    monkeypatch.setattr(store, 'get', lambda tid, uid: task if uid == 7 else None)
    call = {'tool': 'task.status', 'arguments': {'task_id': 'prior'}}
    result = ConversationTools().execute({'user_id': 7, 'request': {'session_id': 8}}, call)
    assert result['phase'] == 'decide' and result['events'][0]['status'] == 'completed'
    assert 'error' not in result
    assert result['task_error'] == 'researchTask.budgetExceeded'
    with pytest.raises(ValueError):
        ConversationTools().execute({'user_id': 7, 'request': {'session_id': 9}}, call)


def test_compact_evidence_keeps_risk_costs_and_honest_sample_coverage():
    item = {'settings': {'id': 118}, 'parameters': {'atr_multiplier': 1.5},
            'source': {'outline': 'x' * 16000, 'available': True, 'hash': 'frozen'},
            'metrics': {'totalReturn': -26.27}, 'risk_metrics': {'sortinoRatio': -0.67},
            'benchmark_metrics': {'beta': 0.36}, 'executionAssumptions': {'slippage': 0.0005},
            'stored_trade_summary': {'losers': 18, 'winners': 6},
            'closedTrades': [{'profit': n - 18, 'entry_time': n} for n in range(24)],
            'equityCurve': [{'value': n} for n in range(16)],
            'coverage': {'closedTrades': {'stored': 24, 'total': 24, 'sampled': False}},
            'manifest': {'noise': 'x' * 15000}}
    original = copy.deepcopy(item)
    compact = backtest_context(item)
    assert item == original
    assert len(json.dumps(compact)) < len(json.dumps(item)) / 3
    for key in ('parameters', 'metrics', 'risk_metrics', 'benchmark_metrics', 'executionAssumptions'):
        assert compact[key] == item[key]
    assert compact['source']['truncated']
    assert compact['coverage']['closedTrades']['stored'] == 24
    assert compact['coverage']['closedTrades']['sampled']
    assert len(compact['closedTrades']['rows']) <= 8


@pytest.mark.parametrize('configured', [1024, 4096, 16384])
def test_research_uses_the_selected_model_limit(monkeypatch, configured):
    from app.services.copilot_agent import conversation_graph
    from app.services import llm
    monkeypatch.setattr(llm, 'selected_channel', lambda: {
        'default_model': 'm', 'models': [{'id': 'm', 'max_output': configured}]})
    monkeypatch.setattr(llm, 'requested_model', lambda: 'm')
    def call(service, *args, **kwargs):
        assert service.get_max_tokens() == configured
        return '{"answer":"done"}' if kwargs['use_json_mode'] else 'done'
    monkeypatch.setattr(llm.LLMService, 'call_llm_api', call)
    state = {'request': {'language': 'en-US', 'goal': 'Review my portfolio'}}
    assert conversation_graph.decide(state)['answer'] == 'done'
    state['request']['portfolio_review_scope'] = 'paper'
    state['observations'] = [{'call': conversation_graph.decide(state)['call'], 'result': {
        'assets': {'status': 'ok', 'paper': {'total': 10, 'account_count': 1}}}}]
    assert conversation_graph.decide(state)['answer'] == 'done'


def test_configuration_comparison_omits_unrequested_trades_but_keeps_provenance():
    item = {'settings': {'id': 118, 'commission': 0.0005, 'code_hash': 'frozen'},
            'parameters': {'atr_multiplier': 1.5}, 'executionAssumptions': {'fill': 'next_open'},
            'manifest': {'market': 'Crypto'}, 'dataProvenance': {'mode': 'historical'},
            'source': {'outline': 'x' * 10000}, 'closedTrades': [{'profit': -10}]}
    result = backtest_context(item, view='configuration')
    assert result['settings'] == item['settings']
    assert result['parameters'] == item['parameters']
    assert result['dataProvenance'] == item['dataProvenance']
    assert 'closedTrades' not in result and 'source' not in result
    assert result['evidence_view'] == 'configuration'
    from app.services.copilot_agent.conversation_tools import normalize
    assert normalize({'tool': 'backtest.read', 'arguments': {'run_id': 118, 'view': 'configuration'}})['arguments']['view'] == 'configuration'
    with pytest.raises(ValueError):
        normalize({'tool': 'backtest.read', 'arguments': {'run_id': 118, 'view': 'unbounded'}})


def test_usage_combines_routing_and_worker_without_counting_again():
    route = receipt(['route'])
    worker = receipt(['worker'], '2.75', 200)
    combined = combine_receipts(route, worker)
    assert combined['charged_credits'] == '4.000000'
    assert combined['total_tokens'] == 300
    assert combine_receipts(combined, route) == combined
    worker.update(usage_complete=False, total_tokens=None, pending=True)
    combined = combine_receipts(route, worker)
    assert combined['total_tokens'] is None and combined['known_tokens'] == 300 and combined['pending']


def test_planner_recovers_one_wrapped_decision():
    from app.services.copilot_agent.conversation_graph import parse_decision

    tagged = '<invoke name="x">\n</invoke>\n{"call":{"tool":"backtest.read","arguments":{"run_id":1}}}'
    assert parse_decision(tagged)['call']['tool'] == 'backtest.read'
    assert parse_decision('Here you go:\n```json\n{"answer":"done"}\n```\nThanks') == {'answer': 'done'}
    assert parse_decision('<response>{"answer":"done"}</response>') == {'answer': 'done'}
    assert parse_decision('<think>{"answer":"draft"}</think>{"answer":"done"}') == {'answer': 'done'}


@pytest.mark.parametrize('raw', [
    '', '<invoke name="x"></invoke>', '<a>{"answer":"cut off', '{"answer":"one"} {"answer":"two"}',
    '<response>{"call":{"tool":"trade.start","arguments":{}}}</response>',
    '<tag>{"answer":"done","call":{"tool":"strategy.list","arguments":{}}}</tag>',
    'Example: {"call":{"tool":"strategy.list","arguments":{}}}',
    '<think>{"call":{"tool":"strategy.list","arguments":{}}}</think>',
    '<think>{"answer":"draft"}</think>', '<analysis>{"answer":"unfinished"}',
    '{"call":null,"call":{"tool":"strategy.list","arguments":{}}}',
    '<response>{"answer":"one","answer":"two"}</response>',
    '{"call":{"tool":"strategy.read","arguments":{"source_id":1,"source_id":2}}}',
    '{"answer":[],"call":{"tool":"strategy.list","arguments":{}}}',
    '[{"answer":"truncated"}', '```json\nnot a decision\n```',
    '<tool_call>strategy.list</tool_call>', '```json\n{"call":', '[{"answer":"one"}]', 'null',
])
def test_malformed_or_ambiguous_planner_output_stays_invalid_after_tool(monkeypatch, raw):
    from app.services.copilot_agent import conversation_graph

    monkeypatch.setattr(conversation_graph.LLMService, 'call_llm_api', lambda *a, **kw: raw)
    state = {'request': {'language': 'en-US', 'goal': 'Read my strategies'},
             'observations': [{'call': {'tool': 'strategy.list'}, 'result': {'items': []}}]}
    with pytest.raises(ValueError, match='invalid_model_response'):
        conversation_graph.decide(state)


@pytest.mark.parametrize('text', [
    '## EMA settings\n\n```text\nfast_period = 20\n```',
    '[EMA](https://example.org) was tested on daily bars.',
])
def test_plain_markdown_is_only_a_final_answer_and_preserves_formatting(text):
    from app.services.copilot_agent.conversation_graph import parse_decision

    with pytest.raises(ValueError, match='invalid_model_response'):
        parse_decision(text)
    assert parse_decision(text, allow_text=True) == {'answer': text}


def test_planner_accepts_markdown_newlines_without_paid_repair():
    from app.services.copilot_agent.conversation_graph import parse_decision
    assert parse_decision('{"answer":"First line\n\tSecond line"}') == {'answer': 'First line\n\tSecond line'}
    assert parse_decision('```json\n{"answer":"done"}\n```') == {'answer': 'done'}
    assert parse_decision('{"answer":"done","call":null}')['answer'] == 'done'
    assert parse_decision('{"answer":null,"call":{"tool":"backtest.read","arguments":{"run_id":118}}}')['call']['tool'] == 'backtest.read'
    for raw in ['[]', 'null', '{"answer":"cut off', '{"answer":"done","call":{}}',
                '{"call":{"tool":"trade.start","arguments":{}}}', '{"answer":"done","approved":true}']:
        with pytest.raises(ValueError):
            parse_decision(raw)


@pytest.mark.parametrize('error,expected', [
    ('backtestChat.budgetExceeded', 'meter_budget_exceeded'),
    ('backtestChat.inputLimit', 'meter_input_limit'),
    ('backtestChat.insufficientCredits', 'insufficient_credits'),
    ('private upstream URL', 'analysis_unavailable'),
])
def test_specialist_preserves_failure_cause_and_configured_output(monkeypatch, error, expected):
    from app.services.copilot_agent.conversation_tools import ConversationTools, BacktestReviewService
    def review(*args, **kwargs):
        assert output_limit(16000) == 16000
        return {'history_saved': True, 'conversation': [{'status': 'unavailable', 'error_code': error}]}
    monkeypatch.setattr(BacktestReviewService, 'review', review)
    with pytest.raises(RuntimeError, match=expected):
        ConversationTools().execute({'user_id': 7, 'request': {'language': 'en-US'}},
                                    {'tool': 'backtest.analyze', 'arguments': {'run_id': 118, 'question': 'Why?'}})
    assert output_limit(16000) == 16000
