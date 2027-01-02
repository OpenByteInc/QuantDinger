import inspect
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from flask import Flask, g

from app.services import backtest_review as review
from app.services.strategy_review_evidence import source_context
from app.services.strategy_v2.contract import strategy_source_code_hash


CODE = 'def on_bar(context):\n    return context.params.get("period", 20)'


def run(run_id=1, **overrides):
    return {'id': run_id, 'status': 'success', 'source_id': 5, 'code_hash': strategy_source_code_hash(CODE),
            'start_date': '2025-01-01', 'end_date': '2025-12-31', 'commission': 0.001,
            'params': {'period': 20}, 'result': {'totalTrades': 1, 'totalExecutions': 2,
            'closedTrades': [{'profit': -4, 'symbol': 'BTC/USDT'}],
            'aiSourceContext': source_context(CODE, {'period': 20})}, **overrides}


@pytest.fixture
def setup(monkeypatch):
    calls, sql = [], []
    records = {1: run(), 2: run(2, commission=0.002, params={'period': 30})}
    service = review.BacktestReviewService()
    service.runs = SimpleNamespace(get_run=lambda user_id, run_id: records.get(run_id) if user_id == 7 else None)
    cursor = SimpleNamespace(execute=lambda query, args: sql.append((query, args)),
                             fetchone=lambda: {'id': 9}, fetchall=lambda: [], close=lambda: None)
    @contextmanager
    def db():
        yield SimpleNamespace(cursor=lambda: cursor, commit=lambda: None)
    monkeypatch.setattr(review, 'get_db_connection', db)
    from app.services import backtest_research
    monkeypatch.setattr(backtest_research, 'get_db_connection', db)
    monkeypatch.setattr(review, 'LLMService', lambda: SimpleNamespace(provider='test',
        get_default_model=lambda _: 'selected-model',
        safe_call_llm=lambda **kwargs: calls.append(kwargs) or {'answer': 'Test **answer** with 10%.'}))
    monkeypatch.setattr(review, 'current_receipt', lambda: {'total_tokens': 50, 'charged_credits': '0.2'})
    return service, calls, sql, cursor, records


def test_frozen_pair_and_receipt_are_saved(setup):
    service, calls, sql, _, _ = setup
    result = service.review(user_id=7, run_id=1, comparison_run_id=2, message='Compare', language='zh-CN')
    payload = json.loads(calls[0]['user_prompt'])
    assert payload['current']['parameters'] == {'period': 20}
    assert payload['comparison']['parameters'] == {'period': 30}
    assert set(payload['comparison_differences']) == {'commission', 'parameters'}
    assert calls[0]['model'] == 'selected-model'
    assert result['history_saved'] and result['history_id'] == 9
    saved = json.loads(sql[-1][1][-1])
    assert sql[-1][1][:3] == (7, 1, 2)
    assert saved['conversation'][-1]['ai_usage']['charged_credits'] == '0.2'
    assert len(saved['conversation'][-1]['context']['runs']) == 2


@pytest.mark.parametrize(('text', 'expected_status'), [
    ('The observed drawdown is measured. Overfitting is still a hypothesis.', 'ok'),
    ('{"answer": "truncated structured response', 'unavailable'),
])
def test_read_only_review_can_use_plain_prose_without_proposals(setup, monkeypatch, text, expected_status):
    service, _, _, _, _ = setup
    from app.services.llm import LLMService

    model = SimpleNamespace(provider='test', get_default_model=lambda _: 'selected-model',
                            call_llm_api=lambda *args, **kwargs: text)
    model.safe_call_llm = LLMService.safe_call_llm.__get__(model)
    monkeypatch.setattr(review, 'LLMService', lambda: model)

    turn = service.review(user_id=7, run_id=1, message='Summarize existing evidence.')['conversation'][-1]

    assert turn['status'] == expected_status
    assert turn['content'] == (text if expected_status == 'ok' else '')
    assert turn['experiments'] == []


@pytest.mark.parametrize('owner,current,comparison', [(8, 1, 0), (7, 99, 0), (7, 1, 99)])
def test_ownership_for_both_runs_precedes_inference(setup, owner, current, comparison):
    service, calls, sql, _, _ = setup
    with pytest.raises(ValueError, match='runUnavailable'):
        service.review(user_id=owner, run_id=current, comparison_run_id=comparison, message='Why')
    assert not calls and not sql


def test_cross_pair_parent_is_rejected(setup):
    service, calls, sql, _, _ = setup
    with pytest.raises(ValueError, match='historyUnavailable'):
        service.review(user_id=7, run_id=1, comparison_run_id=2, parent_report_id=999, message='Why')
    assert not calls
    assert sql[0][1] == (7, 1, 2, 999)


def test_history_query_never_omits_owner_or_pair(setup):
    service, calls, sql, _, _ = setup
    assert service.history(7, 1, 2) == []
    assert 'user_id = ? AND run_id = ? AND comparison_run_id = ?' in sql[0][0]
    assert sql[0][1] == (7, 1, 2)
    assert not calls


def test_failed_paid_response_retains_receipt(setup, monkeypatch):
    service, _, _, _, _ = setup
    monkeypatch.setattr(review, 'LLMService', lambda: (_ for _ in ()).throw(RuntimeError('secret')))
    result = service.review(user_id=7, run_id=1, message='Why')
    answer = result['conversation'][-1]
    assert answer['status'] == 'unavailable' and not answer['content']
    assert answer['ai_usage']['total_tokens'] == 50
    assert 'secret' not in json.dumps(result)


def test_history_failure_keeps_answer_and_flags_unsaved(setup):
    service, _, _, cursor, _ = setup
    cursor.execute = lambda *args: (_ for _ in ()).throw(RuntimeError('storage failed'))
    result = service.review(user_id=7, run_id=1, message='Why')
    assert not result['history_saved']
    assert result['conversation'][-1]['content']


def test_turn_limit_before_provider(setup):
    service, calls, _, _, _ = setup
    service.history = lambda *args: {'conversation': [{}] * 40}
    with pytest.raises(ValueError, match='limit'):
        service.review(user_id=7, run_id=1, parent_report_id=9, message='Why')
    assert not calls


def test_legacy_source_only_accepts_hash_identical_version(setup):
    service, _, sql, cursor, _ = setup
    old = run(result={})
    cursor.fetchall = lambda: [{'id': 19, 'code': CODE + '\n# newer'}]
    assert not service.source(old, 7)['available']
    assert sql[0][1] == (7, 5)
    cursor.fetchall = lambda: [{'id': 19, 'code': CODE + '\n# newer'}, {'id': 18, 'code': CODE}]
    source = service.source(old, 7)
    assert source['available'] and source['version_id'] == 18
    assert source['scope'] == 'frozen_backtest'


def test_missing_and_sampled_data_not_invented():
    item = run(result={'closedTrades': [{'profit': i} for i in range(1500)], 'totalTrades': 2000})
    evidence = review.evidence(item, source_context('', {}))
    assert len(evidence['closedTrades']) <= 60
    assert evidence['coverage']['closedTrades'] == {'included': len(evidence['closedTrades']), 'stored': 1500, 'total': 2000, 'sampled': True}
    assert evidence['stored_trade_summary']['worst'] == 0
    assert evidence['stored_trade_summary']['best'] == 1499
    assert evidence['metrics']['totalReturn'] is None
    assert evidence['metrics']['totalExecutions'] is None


def test_scrub_credentials_and_finite_values():
    assert review.clean({'api_key': 'secret', 'nested': {'password': 'secret'}, 'pnl': float('nan')}) == {'nested': {}, 'pnl': None}
    assert 'secret' not in review.clean('url https://secret.test/a token=secret')


def test_large_universe_metadata_is_summarized_with_coverage_and_full_digest():
    rows = [{'instrument': f'HKStock:{i:05d}.HK', 'bars': 126, 'contentHash': str(i) * 64,
             'snapshotId': str(i) * 64} for i in range(619)]
    item = run(result={'dataProvenance': {'symbols': rows, 'timeframes': {'1d': {'symbols': rows}}}})
    result = review.evidence(item, source_context('', {}))
    summary = result['dataProvenance']['symbols']
    assert summary['total'] == 619 and summary['included'] == 4 and summary['sampled']
    assert len(json.dumps(result)) < 15000
    before = summary['content_hash']
    rows[555]['bars'] = 125
    after = review.evidence(item, source_context('', {}))
    assert after['dataProvenance']['symbols']['content_hash'] != before
    assert 'dataProvenance' in review.differences(result, after)


def test_large_universe_passes_real_meter_admission_without_charging(setup, monkeypatch):
    from app.services import ai_token_meter as meter
    service, calls, _, _, records = setup
    rows = [{'instrument': f'HKStock:{i:05d}.HK', 'bars': 126, 'contentHash': 'a' * 64,
             'snapshotId': 'b' * 64} for i in range(619)]
    records[1]['result']['dataProvenance'] = {'symbols': rows, 'timeframes': {'1d': {'symbols': rows}}}
    service.review(user_id=7, run_id=1, message='Why')
    model = {'id': 'selected-model', 'enabled': True, 'usage_verified': True, 'max_input': 131072,
             'max_output': 4096, 'rates': {key: '1' for key in meter.RATE_KEYS}}
    monkeypatch.setattr(meter, 'runtime_catalog', lambda: {'max_attempts': 8, 'revision': 1,
        'run_budget': '1000', 'channels': [{'id': 'test', 'base_url': 'https://example.com', 'enabled': True, 'models': [model]}]})
    attempts = []
    monkeypatch.setattr(meter, 'start_attempt', lambda *args: attempts.append(args) or {'id': 'fixture'})
    arguments = {'base_url': 'https://example.com', 'model': 'selected-model', 'messages': [
        {'role': 'system', 'content': calls[0]['system_prompt']}, {'role': 'user', 'content': calls[0]['user_prompt']}]}
    with meter.billing_actor(7, 'test'):
        assert meter.begin(SimpleNamespace(get_max_tokens=lambda: 4096), arguments, 'openai') == {'id': 'fixture'}
    assert len(attempts) == 1


def test_pair_budget_keeps_metrics_extremes_and_truthful_coverage():
    rows = [{'profit': i - 30, 'close_reason': 'x' * 1000} for i in range(60)]
    first = review.evidence(run(result={'closedTrades': rows, 'totalTrades': 60}), source_context('', {}))
    second = review.evidence(run(2, result={'closedTrades': rows, 'totalTrades': 60}), source_context('', {}))
    payload = review.fit_evidence({'current': first, 'comparison': second})
    assert len(json.dumps(payload).encode()) <= 90000
    for item in (first, second):
        assert item['coverage']['closedTrades']['included'] == len(item['closedTrades'])
        assert item['coverage']['closedTrades']['stored'] == 60
        assert item['coverage']['closedTrades']['sampled']
        assert min(row['profit'] for row in item['closedTrades']) == -30
        assert max(row['profit'] for row in item['closedTrades']) == 29


@pytest.mark.parametrize('cause,key', [('meter_input_limit', 'inputLimit'), ('meter_budget_exceeded', 'budgetExceeded'),
    ('insufficient_credits', 'insufficientCredits'), ('meter_pending_limit', 'pendingLimit'),
    ('unknown secret payload', 'billingUnavailable')])
def test_billing_rejections_keep_allowlisted_reason(setup, monkeypatch, cause, key):
    service, _, _, _, _ = setup
    monkeypatch.setattr(review, 'LLMService', lambda: (_ for _ in ()).throw(review.MeteringError(cause)))
    result = service.review(user_id=7, run_id=1, message='Why')
    answer = result['conversation'][-1]
    assert answer['error_code'] == 'backtestChat.' + key
    assert answer['status'] == 'unavailable'
    assert 'secret' not in json.dumps(result)


def test_detailed_arrays_are_bounded_without_changing_coverage():
    names = {'executions': 0, 'orderLedger': 0, 'equityCurve': 16,
             'holdingSnapshots': 0, 'rebalanceRecords': 0}
    rows = [{'time': i, 'value': i} for i in range(200)]
    item = review.evidence(run(result={key: rows for key in names}), source_context('', {}))
    for name, limit in names.items():
        assert len(item[name]) == limit
        if limit:
            assert item[name][0]['time'] == 0 and item[name][-1]['time'] == 199
        assert item['coverage'][name]['stored'] == 200
        assert item['coverage'][name]['sampled']


def test_compact_tables_preserve_money_and_grid_accounting():
    row = {'profit': 1.2345678912345, 'account_realized_profit': -4.123456789,
           'account_entry_time': '2025-01-01', 'account_avg_entry_price': 123.456789,
           'profit_basis': 'grid_cell', 'grid_cell_index': 2, 'quantity': 0.0123456789,
           'amount': 0.0123456789, 'balance': 12345, 'api_key': 'secret'}
    item = review.evidence(run(result={'closedTrades': [row]}), source_context('', {}))
    compact = review.tabular_evidence(item)['closedTrades']
    restored = dict(zip(compact['columns'], compact['rows'][0]))
    for key in ('profit', 'account_realized_profit', 'account_entry_time', 'account_avg_entry_price',
                'profit_basis', 'grid_cell_index', 'quantity'):
        assert restored[key] == row[key]
    assert not {'amount', 'balance', 'api_key'} & restored.keys()
    assert item['stored_trade_summary']['worst'] == row['account_realized_profit']


@pytest.mark.parametrize('question,groups', [
    ('为什么亏损', set()), ('我该怎么调整', set()),
    ('止损为什么没有成交？', {'executions', 'orderLedger'}),
    ('Explain rejected orders and fees', {'executions', 'orderLedger'}),
    ('持仓和调仓明细', set(review.DETAIL_LIMITS)),
    ('Explain position sizing', {'holdingSnapshots', 'rebalanceRecords'}),
])
def test_details_are_question_scoped(question, groups):
    item = review.supplemental_evidence(run(), question)
    assert set(item['coverage']) == groups


def test_order_failure_not_lost_among_successful_orders():
    rows = [{'orderId': i, 'status': 'filled'} for i in range(200)]
    rows[37]['status'] = 'rejected'
    item = run(result={'orderLedger': rows})
    assert review.evidence(item, source_context('', {}))['stored_order_status_counts'] == {'filled': 199, 'rejected': 1}
    extra = review.supplemental_evidence(item, '订单失败')
    assert rows[37] in extra['orderLedger']
    assert extra['coverage']['orderLedger']['included'] == 9
    assert extra['coverage']['orderLedger']['stored'] == 200


def test_followup_prefix_stable_with_details_and_long_history(setup):
    service, calls, _, _, records = setup
    records[1]['result']['executions'] = [{'time': i, 'price': 123} for i in range(50)]
    first = service.review(user_id=7, run_id=1, message='为什么亏损？')
    service.history = lambda *args: first
    service.review(user_id=7, run_id=1, parent_report_id=9, message='检查成交明细和止损')
    prefix = calls[0]['user_prompt'].split(',"supplemental":')[0]
    assert calls[1]['user_prompt'].startswith(prefix + ',"supplemental":')
    second = json.loads(calls[1]['user_prompt'])
    assert len(second['supplemental'][0]['executions']['rows']) == 12
    assert second['conversation'][0]['content'] == '为什么亏损？'
    assert second['question'] == '检查成交明细和止损'
    assert calls[0]['system_prompt'] == calls[1]['system_prompt']
    first['conversation'] = [{'role': 'user' if i % 2 == 0 else 'assistant', 'content': 'x' * 8000} for i in range(18)]
    service.review(user_id=7, run_id=1, parent_report_id=9, message='继续')
    assert calls[2]['user_prompt'].startswith(prefix + ',"supplemental":')


def test_prefix_canonical_and_changes_with_evidence():
    first = review.evidence(run(), source_context('', {}))
    second = review.evidence(run(params={'period': 30}), source_context('', {}))
    prompt = review.build_prompt(first, None, [], [], [], 'Why')
    reordered = {key: first[key] for key in reversed(first)}
    assert review.build_prompt(reordered, None, [], [], [], 'Why') == prompt
    assert review.build_prompt(second, None, [], [], [], 'Why') != prompt


def test_default_payload_size_reduction():
    rows = [{'symbol': 'Crypto:BTC/USDT@swap', 'entry_time': '2025-01-01', 'exit_time': '2025-02-01',
             'profit': i, 'quantity': 0.1, 'amount': 0.1, 'balance': 10000,
             'entry_commission': 1, 'exit_commission': 1, 'commission': 2} for i in range(24)]
    details = [{'time': i, 'reason': 'execution detail ' * 20} for i in range(48)]
    item = run(result={'closedTrades': rows, **{key: details for key in review.DETAIL_LIMITS}})
    current = review.evidence(item, source_context('', {}))
    prompt = review.build_prompt(current, None, [], [], [], 'Why')
    baseline = {**current, 'closedTrades': rows, **{key: review.sample(details, limit) for key, limit in review.DETAIL_LIMITS.items()}}
    assert len(prompt.encode()) < len(review.encode(baseline).encode()) * 0.4


def test_trade_sampling_retains_extreme_outcomes():
    rows = [{'profit': 1, 'id': i} for i in range(200)]
    rows[37]['profit'], rows[83]['profit'] = -999, 999
    sampled = review.trade_samples(rows)
    assert rows[37] in sampled and rows[83] in sampled
    assert len(sampled) <= 60


def test_source_snapshot_added_at_persistence(setup):
    from app.services.strategy_v2 import storage
    _, _, _, _, _ = setup
    # The snapshot is derived from executed code, not an incoming result field.
    source = __import__('inspect').getsource(storage.StrategyBacktestRepository.persist_run)
    assert "compact_result['aiSourceContext'] = source_context(str(code).strip(), params)" in source


@pytest.mark.parametrize('body', [[], {}, {'run_id': True}, {'run_id': -1}, {'run_id': 1.5}, {'run_id': '1 OR 1=1'}])
def test_invalid_route_inputs(body):
    from app.routes.backtest_review_routes import review_backtest
    app = Flask(__name__)
    with app.test_request_context(json=body):
        g.user_id = 7
        response, status = inspect.unwrap(review_backtest)()
        assert status == 400


def test_prompt_grounding_and_no_mutation_contract():
    assert 'comparison_differences' in review.SYSTEM_PROMPT
    assert 'do not merely repeat dashboard metrics' in review.SYSTEM_PROMPT
    assert 'never invent optimal values' in review.SYSTEM_PROMPT
    assert 'cannot execute code' in review.SYSTEM_PROMPT


def test_model_requested_evidence_is_one_bounded_extra_call(setup, monkeypatch):
    service, calls, _, _, records = setup
    responses = iter([{'evidence_requests': [{'run_id': 1, 'group': 'closedTrades'}]}, {'answer': 'Grounded answer'}])
    monkeypatch.setattr(review, 'LLMService', lambda: SimpleNamespace(provider='test', get_default_model=lambda _: 'model',
        safe_call_llm=lambda **kwargs: calls.append(kwargs) or next(responses)))
    answer = service.review(user_id=7, run_id=1, message='Investigate')['conversation'][-1]
    assert len(calls) == 2
    assert calls[1]['user_prompt'].startswith(calls[0]['user_prompt'][:-1])
    assert json.loads(calls[1]['user_prompt'])['evidence_results'][0]['included'] == 1
    assert answer['context']['retrieved'][0]['group'] == 'closedTrades'
    assert 'table' not in answer['context']['retrieved'][0]


def test_model_cannot_loop_retrieval(setup, monkeypatch):
    service, calls, _, _, _ = setup
    monkeypatch.setattr(review, 'LLMService', lambda: SimpleNamespace(provider='test', get_default_model=lambda _: 'model',
        safe_call_llm=lambda **kwargs: calls.append(kwargs) or {'evidence_requests': [{'run_id': 1, 'group': 'closedTrades'}]}))
    answer = service.review(user_id=7, run_id=1, message='Investigate')['conversation'][-1]
    assert len(calls) == 2
    assert answer['status'] == 'unavailable'


def test_agent_final_review_keeps_answer_without_retrieving_new_evidence(setup, monkeypatch):
    service, calls, _, _, _ = setup
    monkeypatch.setattr(review, 'used_agent_wrap_up', lambda: True)
    monkeypatch.setattr(review, 'LLMService', lambda: SimpleNamespace(provider='test', get_default_model=lambda _: 'model',
        safe_call_llm=lambda **kwargs: calls.append(kwargs) or {
            'answer': 'Current evidence is limited.',
            'evidence_requests': [{'run_id': 1, 'group': 'closedTrades'}],
        }))
    answer = service.review(user_id=7, run_id=1, message='Summarize')['conversation'][-1]
    assert len(calls) == 1
    assert answer['status'] == 'ok' and answer['content'] == 'Current evidence is limited.'


def test_evidence_table_nested_values_do_not_alias_the_original():
    from app.services.backtest_review import sample, tabular_evidence

    item = {"executions": [{"detail": {"fills": [1]}}]}
    cloned = tabular_evidence(item)
    cloned["executions"]["rows"][0][0]["fills"].append(2)
    assert item["executions"][0]["detail"]["fills"] == [1]
    assert sample([{}, {"id": 2}], 1) == [{}]
