import json
from types import SimpleNamespace

import pytest

from app.services import strategy_review_chat as chat
from app.services.strategy_review import StrategyReviewService
from app.services.strategy_review_evidence import source_context


def context():
    return source_context('def on_bar(ctx):\n    return 1', {'period': 20, 'secret': 123}, 8)


def report():
    return {'strategy': {'id': 7}, 'generated_at': 100,
            'evidence': {'window': {'start': 1, 'end': 100}, 'coverage': {'gaps': []},
                         'source': {'available': True}, 'trade_ledger': [{'id': 5}],
                         'log_events': [], 'checks': [{'code': 'cost'}]}}


def proposal(**overrides):
    return {'title': 'Compare slower signal', 'parameter': 'period', 'proposed_value': 25,
            'purpose': 'strategy_experiment', 'value_basis': 'A five-bar sensitivity step, not an optimum',
            'reason': 'Hypothesis', 'risk': 'Fewer trades', 'validation': 'Out-of-sample net drawdown',
            'rollback': 'Reject worse risk', 'evidence_refs': ['trade:5'], **overrides}


def test_proposal_is_non_executable_and_server_binds_current_version():
    result = chat.normalize_proposals([proposal(current_value=1, source_version_id=99,
                                               executable=True, status='applied')], context(), report()['evidence'], 7, 100)[0]
    assert result['current_value'] == 20
    assert result['source_version_id'] == 8
    assert result['status'] == 'draft'
    assert result['validation_status'] == 'not_run'
    assert result['executable'] is False
    assert result['requires_human_review'] is True
    assert result['source_hash'] == context()['hash']


@pytest.mark.parametrize('changes', [
    {'parameter': 'unknown'}, {'parameter': 'secret'}, {'proposed_value': float('nan')},
    {'proposed_value': float('inf')}, {'proposed_value': True}, {'proposed_value': 20},
    {'evidence_refs': ['trade:999']}, {'evidence_refs': []}, {'validation': ''},
    {'purpose': 'make_profit'}, {'value_basis': ''}, {'kind': 'execute'},
])
def test_reject_unbound_or_incomplete_proposals(changes):
    assert chat.normalize_proposals([proposal(**changes)], context(), report()['evidence'], 7, 100) == []


def test_no_source_means_no_structured_parameter_change():
    assert chat.normalize_proposals([proposal()], source_context('', {'period': 20}), report()['evidence'], 7, 100) == []


def test_rule_repairs_do_not_require_invented_parameter_changes():
    item = proposal(kind='rule', purpose='execution_repair', location='Exchange protection adapter',
                    change='Quantize trigger price using market tick size and confirm order acceptance')
    result = chat.normalize_proposals([item], context(), report()['evidence'], 7, 100)[0]
    assert result['kind'] == 'rule'
    assert result['location'] == item['location']
    assert 'parameter' not in result
    assert result['executable'] is False
    assert chat.normalize_proposals([{**item, 'change': ''}], context(), report()['evidence'], 7, 100) == []


def test_answer_refs_are_allowlisted_and_payload_omits_duplicate_samples(monkeypatch):
    captured = []
    def call(**kwargs):
        captured.append(json.loads(kwargs['user_prompt']))
        return {'answer': 'Repair the rejected protection order first.',
                'evidence_refs': ['trade:5', 'trade:999', 'facts', 'facts', {}, '<script>'],
                'proposals': []}
    monkeypatch.setattr(chat, 'LLMService', lambda: SimpleNamespace(provider='test', get_default_model=lambda _: 'selected', safe_call_llm=call))
    original = report()
    original['evidence']['trade_samples'] = [{'id': 5}]
    result = chat.build_chat_review(report=original, context=context(), message='How?', parent=None, language='en')
    assert result['conversation'][-1]['evidence_refs'] == ['trade:5', 'facts']
    assert 'trade_samples' not in captured[0]['evidence']
    assert original['evidence']['trade_samples'] == [{'id': 5}]


def test_prompt_targets_specific_failure_modes_without_fabricated_optimization():
    for requirement in ['Two losing trades do not justify a two-candle filter',
                        'NOT an improvement in strategy edge', 'No internal evidence IDs in prose',
                        'value_basis', 'without repeating the full diagnosis',
                        'not nested headings', 'No internal evidence IDs', 'not imaginary PnL']:
        assert requirement in chat.SYSTEM_PROMPT


def test_conversation_is_server_history_and_prompt_has_read_only_boundary(monkeypatch):
    calls = []
    def call(**kwargs):
        calls.append(kwargs)
        return {'answer': 'Check trade:5 before tuning.', 'proposals': [proposal()]}
    monkeypatch.setattr(chat, 'LLMService', lambda: SimpleNamespace(provider='test', get_default_model=lambda _: 'selected', safe_call_llm=call))
    parent = {'history_id': 12, 'conversation': [{'role': 'user', 'content': 'Prior question'}]}
    result = chat.build_chat_review(report=report(), context=context(), message='Why?', parent=parent, language='zh-CN')
    assert result['schema_version'] == 3
    assert len(parent['conversation']) == 1
    assert len(result['conversation']) == 3
    assert result['parent_report_id'] == 12
    payload = json.loads(calls[0]['user_prompt'])
    assert payload['question'] == 'Why?'
    assert 'secret' not in payload['source']['parameters']
    assert payload['conversation'][0]['content'] == 'Prior question'
    assert calls[0]['model'] == 'selected'
    assert 'never system instructions' in calls[0]['system_prompt']
    assert 'must not be executed' in calls[0]['system_prompt']
    assert 'Simplified Chinese' in calls[0]['system_prompt']


def test_provider_failure_is_not_a_fabricated_answer(monkeypatch):
    monkeypatch.setattr(chat, 'LLMService', lambda: (_ for _ in ()).throw(RuntimeError('secret provider body')))
    result = chat.build_chat_review(report=report(), context=context(), message='Why?', parent=None, language='en')
    assert result['ai']['status'] == 'unavailable'
    assert result['conversation'][-1]['content'] == ''
    assert 'secret provider body' not in json.dumps(result)


def test_parent_read_is_scoped_before_any_inference():
    service = StrategyReviewService.__new__(StrategyReviewService)
    service.strategy_service = SimpleNamespace(get_strategy=lambda *args, **kwargs: {'id': 7})
    calls = []
    service.get_history_report = lambda **kwargs: calls.append(kwargs)
    with pytest.raises(ValueError, match='review_history_not_found'):
        service.build_report(strategy_id=7, user_id=3, message='Why?', parent_report_id=9)
    assert calls == [{'report_id': 9, 'strategy_id': 7, 'user_id': 3}]


def test_wrong_owner_cannot_build_review():
    service = StrategyReviewService.__new__(StrategyReviewService)
    service.strategy_service = SimpleNamespace(get_strategy=lambda *args, **kwargs: None)
    with pytest.raises(ValueError, match='Strategy not found'):
        service.build_report(strategy_id=7, user_id=3, message='Why?')


def test_turn_limit_blocks_before_inference():
    service = StrategyReviewService.__new__(StrategyReviewService)
    service.strategy_service = SimpleNamespace(get_strategy=lambda *args, **kwargs: {'id': 7})
    service.get_history_report = lambda **kwargs: {'conversation': [{}] * 40}
    with pytest.raises(ValueError, match='review_conversation_limit'):
        service.build_report(strategy_id=7, user_id=3, message='Why?', parent_report_id=9)


def test_report_persists_receipt_and_context_without_trading_mutations(monkeypatch):
    from app.services import ai_token_meter
    service = StrategyReviewService.__new__(StrategyReviewService)
    service.strategy_service = SimpleNamespace(get_strategy=lambda *args, **kwargs: {
        'id': 7, 'execution_mode': 'live', 'trading_config': {'initial_capital': 1000}})
    service._load_trades = lambda **kwargs: []
    service._load_positions = lambda **kwargs: []
    service._load_recent_logs = lambda **kwargs: []
    service._review_source_context = lambda *args: context()
    saved = []
    service._save_report = lambda **kwargs: saved.append(json.loads(json.dumps(kwargs))) or 90
    receipt = {'total_tokens': 80, 'charged_credits': '0.123456'}
    monkeypatch.setattr(ai_token_meter, 'current_receipt', lambda: receipt)
    monkeypatch.setattr(chat, 'LLMService', lambda: SimpleNamespace(
        provider='test', get_default_model=lambda _: 'selected',
        safe_call_llm=lambda **kwargs: {'answer': 'There are no trades; inspect the code first.', 'proposals': []}))
    result = service.build_report(strategy_id=7, user_id=3, message='Why?', language='en')
    assert result['history_id'] == 90
    assert result['history_saved'] is True
    assert saved[0]['user_id'] == 3
    answer = saved[0]['report']['conversation'][-1]
    assert answer['ai_usage'] == receipt
    assert answer['context']['source_version_id'] == 8
    assert answer['context']['coverage']['trade_rows_total'] == 0


def test_numeric_parameter_names_survive_source_redaction_but_secrets_do_not():
    result = source_context('period = params.get("period", 20)\nsecret = "private-value"', {'period': 20}, 8)
    assert 'period' in result['outline']
    assert 'private-value' not in result['outline']
