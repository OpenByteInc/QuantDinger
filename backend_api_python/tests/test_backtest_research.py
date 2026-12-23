from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
import sys
import inspect

import pytest

from app.services import backtest_research as research, backtest_review as review
from app.services.strategy_review_evidence import source_context


CODE = '''# @param period int 20 range=5:60:5
# @param allocation float 0.5 range=0.1:1:0.1
def on_bar(context):
    return context.params.get("period", 20)
'''
PROPOSAL = {'title': 'Longer trend', 'hypothesis': 'Reduce churn', 'validation': 'Compare net returns and drawdown', 'changes': {'period': 30}}


def test_domains_and_validated_proposals():
    domains = research.domains(CODE)
    assert {item['name'] for item in domains} == {'period', 'allocation'}
    item = research.experiments([PROPOSAL], CODE, {'period': 20})[0]
    assert item['current'] == {'period': 20}
    assert item['changes'] == {'period': 30}
    assert research.experiments([item], CODE, {'period': 20}) == [item]
    branch = research.candidate_code(CODE, {'period': 30, 'allocation': 0.4})
    assert {item['name']: item['default'] for item in research.domains(branch)} == {'period': 30, 'allocation': 0.4}
    assert '# @param period int 20' in CODE


@pytest.mark.parametrize('changes', [{'period': 31}, {'period': 1000}, {'period': True}, {'period': float('nan')},
                                    {'period': '30'}, {'period': 20}, {'unknown': 1}, {}, {'period': float('inf')}])
def test_reject_invalid_or_unchanged_proposal(changes):
    assert research.experiments([{**PROPOSAL, 'changes': changes}], CODE, {'period': 20}) == []


def test_metrics_complete_units_and_missing_status():
    result = {'annualizedDownsideDeviation': 18.11, 'valueAtRisk95': .0234,
              'benchmarkRelativeMetrics': {'status': 'available', 'observations': 729, 'beta': .36, 'mSquared': -.207, 'alphaAnnualized': -.0026}}
    data = review.evidence({'id': 1, 'result': result}, source_context('', {}))
    assert data['risk_metrics']['annualizedDownsideDeviation'] == 18.11
    assert data['risk_metrics']['valueAtRisk95'] == .0234
    assert data['risk_metrics']['calmarRatio'] is None
    assert data['benchmark_metrics'] == result['benchmarkRelativeMetrics']
    assert data['metric_units']['annualizedDownsideDeviation'] == 'percent'
    assert data['metric_units']['benchmark_rates'] == 'fraction'


def test_retrieval_is_bounded_filtered_and_tenant_scoped():
    rows = [{'symbol': 'BTC', 'exit_time': f'2025-01-{i % 28 + 1:02d}', 'profit': i, 'api_key': 'secret'} for i in range(200)]
    run = {'id': 1, 'result': {'closedTrades': rows}}
    query = {'run_id': 1, 'group': 'closedTrades', 'start': '2025-01-02', 'end': '2025-01-08', 'symbol': 'BTC'}
    pages = review.retrieve_evidence([run], [query] * 10)
    assert len(pages) == 3
    assert all(page['included'] <= 40 for page in pages)
    assert pages[0]['matched'] < 200 and pages[0]['next_offset'] == 40
    assert 'secret' not in str(pages)
    assert review.retrieve_evidence([run], [{**query, 'run_id': 2}, {**query, 'group': []}, {**query, 'group': 'api_keys'}]) == []


def test_bound_evaluator_preserves_unchanged_parameters():
    calls = []
    prepared = SimpleNamespace(stats={'backtestRuns': 1}, evaluate_plan=lambda *args: calls.append(args))
    bound = research.BoundEvaluator(prepared, {'allocation': .3, 'period': 20})
    bound.evaluate_plan({'period': 30}, (), .001, .001)
    assert calls[0][0] == {'period': 30, 'allocation': .3}
    assert bound.stats['backtestRuns'] == 1


def test_completed_research_result_owner_and_run(monkeypatch):
    from app.utils import agent_jobs
    calls = []
    row = {'kind': 'strategy_evolution', 'status': 'succeeded', 'request': {'researchKey': 'key', 'runId': 1}, 'result': {'kind': 'backtest_research'}}
    monkeypatch.setattr(agent_jobs, 'get_job', lambda job_id, user_id: calls.append(user_id) or row)
    assert research.research_result(7, 1, 'job')['kind'] == 'backtest_research'
    assert calls == [7]
    with pytest.raises(ValueError):
        research.research_result(7, 2, 'job')
    row['status'] = 'running'
    with pytest.raises(ValueError):
        research.research_result(7, 1, 'job')


@pytest.mark.parametrize('postgres_types', ['plain', 'decimal', 'date_and_decimal'])
def test_actual_engine_compares_one_candidate_and_creates_independent_draft(monkeypatch, postgres_types):
    from app.services.strategy_evolution import evaluator
    from app.services.script_source import _json_dump
    calls, saved = [], []

    class Prepared:
        strategy_type = 'cta'
        def __init__(self, **kwargs):
            self.stats = {'backtestRuns': 0}
        def walk_forward_context(self, *args):
            return {}
        def evaluate_plan(self, *args):
            return None
        def __call__(self, params, start, end, commission, slippage):
            self.stats['backtestRuns'] += 1
            calls.append((dict(params), commission, slippage))
            quality = params['period'] / 10 - (commission + slippage) * 100
            curve = [{'time': (start + timedelta(days=i)).isoformat(), 'value': 10000 * (1 + quality / 100 * i / 90)} for i in range(90)]
            return {'totalReturn': quality, 'maxDrawdown': -2, 'sharpeRatio': 1.5, 'winRate': 55, 'totalTrades': 20, 'equityCurve': curve}

    monkeypatch.setattr(evaluator, 'PreparedEvolutionEvaluator', Prepared)
    cursor = SimpleNamespace(execute=lambda *args: None, fetchone=lambda: None, close=lambda: None)
    @contextmanager
    def db():
        yield SimpleNamespace(cursor=lambda: cursor, commit=lambda: None)
    monkeypatch.setattr(research, 'get_db_connection', db)
    def create_source(payload):
        payload['metadata'] = json.loads(_json_dump(payload['metadata']))
        saved.append(payload)
        return 99
    monkeypatch.setattr(research, 'get_script_source_service', lambda: SimpleNamespace(create_source=create_source))
    run = {'id': 1, 'source_id': 10, 'strategy_name': 'Original', 'params': {'period': 20, 'allocation': .3},
           'start_date': '2023-01-01', 'end_date': '2025-12-31', 'initial_capital': 10000, 'commission': .001, 'slippage': .001}
    if postgres_types != 'plain':
        run.update(initial_capital=Decimal('10000.00000000'),
                   commission=Decimal('0.00100000'), slippage=Decimal('0.00100000'), leverage=Decimal('1.0000'))
    if postgres_types == 'date_and_decimal':
        run.update(start_date=date(2023, 1, 1), end_date=date(2025, 12, 31))
    proposal = research.experiments([PROPOSAL], CODE, run['params'])[0]
    result = research.evaluate_experiment(7, run, CODE, proposal, 'fixture')
    assert result['sourceId'] == 99 and result['originalRunId'] == 1
    assert result['validationScope'] == 'retrospective'
    assert result['comparison']['returnDelta'] > 0
    assert result['summary']['evaluatedTrials'] == 1
    assert result['costStress']
    assert {row[0]['period'] for row in calls} == {20, 30}
    assert all(row[0]['allocation'] == .3 for row in calls)
    assert len(saved) == 1 and saved[0]['visibility'] == 'private' and saved[0]['status'] == 'draft'
    assert saved[0]['source_script_source_id'] == 10
    assert '# @param period int 30' in saved[0]['code']
    roundtrip = json.loads(json.dumps(result, allow_nan=False))
    assert roundtrip['context'] == {'start_date': '2023-01-01', 'end_date': '2025-12-31', 'initial_capital': 10000,
                                     'commission': .001, 'slippage': .001, 'leverage': 1}
    assert saved[0]['metadata']['research_result']['context'] == roundtrip['context']


def test_worker_rejects_forged_identity(monkeypatch):
    monkeypatch.setattr(research, 'load_experiment', lambda *args: ({}, CODE, PROPOSAL))
    with pytest.raises(ValueError, match='experimentUnavailable'):
        research.run_experiment({'__userId': 7, 'runId': 1, 'reportId': 9, 'experimentId': 'abc', 'researchKey': 'forged'})


def test_duplicate_confirmation_reuses_job_and_restore_is_read_only(monkeypatch):
    from app.utils import agent_jobs
    submissions, checks, queries = [], [], []
    monkeypatch.setattr(research, 'load_experiment', lambda *args: checks.append(args))
    cur = SimpleNamespace(execute=lambda query, args: queries.append((query, args)),
                          fetchone=lambda: {'job_id': 'saved-job'} if submissions else None, close=lambda: None)
    @contextmanager
    def db():
        yield SimpleNamespace(cursor=lambda: cur, commit=lambda: None)
    monkeypatch.setattr(research, 'get_db_connection', db)
    monkeypatch.setattr(agent_jobs, 'submit_job', lambda **kwargs: submissions.append(kwargs) or {'job_id': 'saved-job'})
    assert research.find_experiment(7, 1, 0, 9, 'abc') == {'jobId': None}
    assert research.submit_experiment(7, 1, 0, 9, 'abc') == {'jobId': 'saved-job'}
    assert research.submit_experiment(7, 1, 0, 9, 'abc') == {'jobId': 'saved-job'}
    assert research.find_experiment(7, 1, 0, 9, 'abc') == {'jobId': 'saved-job'}
    assert len(submissions) == 1
    assert submissions[0]['request_payload']['__userId'] == 7
    from app.services.strategy_evolution.jobs import run_evolution_job
    assert submissions[0]['runner'] is run_evolution_job
    assert len(checks) == 4
    assert any('pg_advisory_xact_lock' in query for query, _ in queries)


def test_frozen_code_is_hash_identical_and_owner_scoped(monkeypatch):
    from app.services.strategy_v2.contract import strategy_source_code_hash
    queries = []
    cur = SimpleNamespace(execute=lambda query, args: queries.append(args),
                          fetchall=lambda: [{'code': CODE + '\n# later'}, {'code': CODE}], close=lambda: None)
    @contextmanager
    def db():
        yield SimpleNamespace(cursor=lambda: cur)
    monkeypatch.setattr(research, 'get_db_connection', db)
    assert research.frozen_code({'source_id': 9, 'code_hash': strategy_source_code_hash(CODE)}, 7) == CODE.strip()
    assert queries == [(7, 9)]
    assert research.frozen_code({'source_id': 9, 'code_hash': 'missing'}, 7) == ''


def test_explicit_retry_of_failed_experiment_preserves_history_and_deduplicates(monkeypatch):
    from app.utils import agent_jobs
    latest = {'job_id': 'failed-job', 'status': 'failed'}
    submissions = []
    monkeypatch.setattr(research, 'load_experiment', lambda *args: None)
    cur = SimpleNamespace(execute=lambda *args: None, fetchone=lambda: dict(latest), close=lambda: None)
    @contextmanager
    def db():
        yield SimpleNamespace(cursor=lambda: cur, commit=lambda: None)
    def submit(**kwargs):
        submissions.append(kwargs)
        latest.update(job_id='retry-job', status='queued')
        return {'job_id': 'retry-job'}
    monkeypatch.setattr(research, 'get_db_connection', db)
    monkeypatch.setattr(agent_jobs, 'submit_job', submit)
    assert research.find_experiment(7, 1, 0, 9, 'abc') == {'jobId': 'failed-job'}
    assert submissions == []
    assert research.submit_experiment(7, 1, 0, 9, 'abc') == {'jobId': 'retry-job'}
    for status in ('queued', 'running', 'succeeded', 'cancelled'):
        latest['status'] = status
        assert research.submit_experiment(7, 1, 0, 9, 'abc') == {'jobId': 'retry-job'}
    assert len(submissions) == 1


def test_experiment_endpoint_accepts_only_saved_proposal_identifiers(monkeypatch):
    from flask import Flask, g
    from app.routes.backtest_review_routes import start_backtest_experiment
    calls = []
    monkeypatch.setattr(research, 'submit_experiment', lambda *args: calls.append(args) or {'jobId': 'job'})
    monkeypatch.setattr(research, 'find_experiment', lambda *args: {'jobId': None})
    app = Flask(__name__)
    body = {'run_id': 1, 'report_id': 9, 'experiment_id': 'a' * 16, 'code': 'ignored', 'changes': {'bad': 123}}
    with app.test_request_context(method='POST', json=body):
        g.user_id = 7
        response, status = inspect.unwrap(start_backtest_experiment)()
        assert status == 202 and response.json['data']['jobId'] == 'job'
    assert calls == [(7, 1, 0, 9, 'a' * 16)]
    with app.test_request_context('/?run_id=1&report_id=9&experiment_id=' + 'a' * 16):
        g.user_id = 7
        response, status = inspect.unwrap(start_backtest_experiment)()
        assert status == 200 and response.json['data']['jobId'] is None
    assert len(calls) == 1


@pytest.mark.skipif(sys.platform != 'linux', reason='Strategy execution requires Linux network isolation')
def test_real_strategy_execution_with_synthetic_market_data(monkeypatch, tmp_path):
    import math
    import pandas as pd
    import app.services.strategy_v2 as strategy_v2
    from app.services.strategy_v2.snapshot import MarketDataSnapshotStore
    code = '''# @param period int 20 range=5:60:5
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1d")
    context.set_warmup(2)
    g.counter = 0
def handle_data(context, data):
    g.counter += 1
    period = int(context.params.get("period", 20))
    if g.counter % period == 0:
        order_target_percent("AAPL", 0.5)
    elif g.counter % period == period // 2:
        order_target_percent("AAPL", 0)
'''
    index = pd.date_range('2023-12-01', '2025-12-31', freq='1D')
    prices = [100 + i * .03 + 8 * math.sin(i / 12) for i in range(len(index))]
    frame = pd.DataFrame({'open': prices, 'high': [p + 1 for p in prices], 'low': [p - 1 for p in prices], 'close': prices, 'volume': 1000000}, index=index)
    fetches, saved = [], []
    def fetch(market, symbol, frequency, start, end, **kwargs):
        fetches.append((symbol, frequency))
        return frame.loc[(frame.index >= pd.Timestamp(start)) & (frame.index <= pd.Timestamp(end))].copy()
    service = strategy_v2.StrategyV2BacktestService(frame_fetcher=fetch, snapshot_store=MarketDataSnapshotStore(tmp_path))
    monkeypatch.setattr(strategy_v2, 'StrategyV2BacktestService', lambda: service)
    cur = SimpleNamespace(execute=lambda *args: None, fetchone=lambda: None, close=lambda: None)
    @contextmanager
    def db():
        yield SimpleNamespace(cursor=lambda: cur, commit=lambda: None)
    monkeypatch.setattr(research, 'get_db_connection', db)
    monkeypatch.setattr(research, 'get_script_source_service', lambda: SimpleNamespace(create_source=lambda data: saved.append(data) or 99))
    run = {'id': 1, 'source_id': 10, 'strategy_name': 'Synthetic round trips', 'params': {'period': 20},
           'start_date': '2024-01-01', 'end_date': '2025-12-31', 'initial_capital': 10000, 'commission': .001, 'slippage': .001}
    result = research.evaluate_experiment(7, run, code, research.experiments([PROPOSAL], code, run['params'])[0], 'fixture')
    assert result['summary']['actualBacktestRuns'] >= 4
    assert result['summary']['evaluatedTrials'] == 1
    assert result['baseline']['components']['validationActivity'] > 0
    assert result['params'] == {'period': 30}
    assert result['costStress']
    assert len(fetches) == 1
    assert saved[0]['source_script_source_id'] == 10
