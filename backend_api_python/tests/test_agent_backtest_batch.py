"""Explicit MCP batches, immutable evidence, comparison and history contracts."""
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from app.routes.agent_v1 import backtests, research_results, _job_submission
from app.services.backtest_batch import validate_candidates, run_backtest_batch, _memoize
from app.services.backtest_comparison import evidence, compare_runs
from app.services.strategy_v2.contract import strategy_source_code_hash
from app.utils import agent_auth, agent_jobs

CODE = "def initialize(context):\n    context.set_universe(['Crypto:BTC/USDT'])\ndef handle_data(context, data):\n    pass"
BODY = {"code": CODE, "startDate": "2025-01-01", "endDate": "2025-12-31",
        "commission": 0, "slippage": 0, "candidates": [{"period": 5}, {"period": 20}]}
HEADERS = {"Authorization": "Bearer qd_agent_BATCH_TEST", "Idempotency-Key": "batch-1"}


@pytest.fixture
def auth(monkeypatch):
    token = {"id": 55, "user_id": 7, "owner_role": "user", "status": "active", "scopes": "R,B",
             "markets": "*", "instruments": "*", "paper_only": True, "rate_limit_per_min": 1000}
    agent_auth._schema_ready = True
    agent_auth._rate_state.clear()
    monkeypatch.setattr(agent_auth, "_lookup_token", lambda _: token)
    monkeypatch.setattr(agent_auth, "_touch_token_last_used", lambda *_: None)
    monkeypatch.setattr(agent_auth, "_audit", lambda *a, **k: None)
    monkeypatch.setattr(agent_auth, "_reserve_idempotency", lambda *a, **k: ("new", {}))
    monkeypatch.setattr(agent_auth, "_complete_idempotency", lambda *a, **k: None)
    @contextmanager
    def no_replay(_):
        yield None
    monkeypatch.setattr(_job_submission, "with_idempotency", no_replay)
    monkeypatch.setattr(_job_submission, "count_active_jobs", lambda **k: 0)
    return token


def test_batch_routes_freeze_source_and_preserve_costs(client, auth, monkeypatch):
    submit = Mock(return_value={"job_id": "batch", "status": "queued"})
    monkeypatch.setattr(_job_submission, "submit_job", submit)
    response = client.post('/api/agent/v1/backtest/batch', headers=HEADERS, json=BODY)
    assert response.status_code == 202, response.get_json()
    payload = submit.call_args.kwargs['request_payload']
    assert payload['__user_id'] == 7 and payload['code'] == CODE
    assert payload['commission'] == payload['slippage'] == 0
    assert submit.call_args.kwargs['kind'] == 'backtest_batch'


@pytest.mark.parametrize('change', [
    {'candidates': []}, {'candidates': [{'x': n} for n in range(21)]},
    {'candidates': [{'x': 1}, {'x': 1}]}, {'candidates': [{'x': float('nan')}]},
    {'candidates': [None]}, {'sortBy': 'magic'}, {'leverageEnabled': 'false'},
    {'__billing': {'charged': 0}}, {'endDate': '2024-01-01'},
    {'initialCapital': 10 ** 400}, {'commission': 10 ** 400},
    {'slippage': 10 ** 400}, {'leverage': 10 ** 400},
])
def test_invalid_batch_rejected_before_charge(client, auth, monkeypatch, change):
    submit = Mock()
    monkeypatch.setattr(_job_submission, 'submit_job', submit)
    assert client.post('/api/agent/v1/backtest/batch', headers=HEADERS, json={**BODY, **change}).status_code == 400
    submit.assert_not_called()


def test_batch_respects_scopes_allowlists_and_caps(client, auth, monkeypatch):
    auth['scopes'] = 'R'
    assert client.post('/api/agent/v1/backtest/batch', headers=HEADERS, json=BODY).status_code == 403
    auth['scopes'] = 'R,B'
    auth['instruments'] = 'ETH/USDT'
    assert client.post('/api/agent/v1/backtest/batch', headers=HEADERS, json=BODY).status_code == 403
    auth['instruments'] = '*'
    monkeypatch.setattr(_job_submission, 'count_active_jobs', lambda **kw: 99)
    assert client.post('/api/agent/v1/backtest/batch', headers=HEADERS, json=BODY).status_code == 429


def test_candidate_overrides_and_duplicate_effective_params():
    assert validate_candidates([{'x': 2}, {'x': 3}], {'x': 1, 'fixed': True}) == [
        {'x': 2, 'fixed': True}, {'x': 3, 'fixed': True}]
    with pytest.raises(ValueError, match='Duplicate'):
        validate_candidates([{}, {'x': 1}], {'x': 1})


def test_batch_runner_persists_ranks_and_reports_saved_ids():
    engine = Mock()
    def run(**kwargs):
        value = kwargs['params']['period']
        return value, {'totalReturn': value, 'maxDrawdown': 3, 'totalTrades': 4,
                       'dataProvenance': {'timeframes': {'1d': [{'instrument': 'BTC', 'contentHash': 'same'}]}}}
    engine.run.side_effect = run
    progress = []
    result = run_backtest_batch({**BODY, '__user_id': 7, 'params': {'fixed': 1}}, progress.append, service=engine)
    assert [item['candidate'] for item in result['ranking']] == [2, 1]
    assert result['ranking'][0]['delta']['totalReturn'] == 15
    assert result['ranking'][0]['sameMarketData'] is True
    assert progress[-1]['runIds'] == [5, 20]
    for call in engine.run.call_args_list:
        assert call.kwargs['persist'] is True
        assert call.kwargs['commission'] == call.kwargs['slippage'] == 0
        assert call.kwargs['params']['fixed'] == 1
        assert call.kwargs['user_id'] == 7


def test_batch_cancellation_stops_before_next_candidate():
    engine = Mock()
    engine.run.return_value = (1, {'totalReturn': 1})
    def cancel(event):
        if event.get('phase') == 'candidate_completed':
            raise agent_jobs.JobCancelledError()
    with pytest.raises(agent_jobs.JobCancelledError):
        run_backtest_batch({**BODY, '__user_id': 7}, cancel, service=engine)
    assert engine.run.call_count == 1


def test_batch_local_snapshots_do_not_mutate_or_refetch():
    import pandas as pd
    source = Mock(return_value={'BTC': pd.DataFrame({'close': [1, 2]})})
    cached = _memoize(source)
    first = cached('BTC', timeframe='1d')
    first['BTC'].iloc[0, 0] = 99
    assert cached('BTC', timeframe='1d')['BTC'].iloc[0, 0] == 1
    assert source.call_count == 1


def test_batch_cache_keys_include_frame_values_hidden_by_display_truncation():
    import pandas as pd
    first = pd.DataFrame({'close': range(100)})
    second = first.copy()
    second.iloc[50, 0] = -1
    assert repr(first) == repr(second)
    source = Mock(side_effect=lambda frame: frame.iloc[50, 0])
    cached = _memoize(source)
    assert cached(first) == 50
    assert cached(second) == -1
    assert source.call_count == 2


def test_storage_saves_source_and_filter_predicates_are_tenant_scoped(monkeypatch):
    import json
    from app.services.strategy_v2 import storage
    cursor, db = Mock(), Mock()
    cursor.lastrowid = 42
    cursor.fetchall.return_value = []
    db.cursor.return_value = cursor
    @contextmanager
    def connection():
        yield db
    monkeypatch.setattr(storage, 'get_db_connection', connection)
    repository = storage.StrategyBacktestRepository()
    repository.persist_run(user_id=7, strategy_id=None, strategy_name='Version A', source_id=8,
        market='Crypto', symbol='BTC/USDT', timeframe='1d', start_date='2025-01-01', end_date='2025-12-31',
        initial_capital=10000, commission=0, slippage=0, leverage=1, manifest={}, params={'period': 5},
        result={'totalReturn': 2}, code=CODE)
    values = cursor.execute.call_args.args[1]
    saved = json.loads(values[18])
    assert saved['sourceSnapshot'] == {'code': CODE, 'codeHash': strategy_source_code_hash(CODE)}
    repository.list_runs(user_id=7, source_id=8, symbol='BTC/USDT', market='Crypto',
        start_date='2025-01-01', end_date='2025-12-31', created_from='2026-01-01', created_to='2026-01-31',
        limit=2, offset=4)
    query, values = cursor.execute.call_args.args
    assert 'user_id = ?' in query and values[0] == 7
    assert 'dataProvenance,symbols' in query and 'universe,instruments' in query
    assert 'end_date >= ?' in query and 'start_date <= ?' in query
    assert values[-5:] == ('BTC/USDT', 'BTC/USDT', 'BTC/USDT', 2, 4)


def test_batch_executes_real_engine_with_shared_frames(tmp_path):
    import pandas as pd
    from app.services.backtest_batch import BatchBacktestService
    from app.services.strategy_v2.snapshot import MarketDataSnapshotStore
    code = '''
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    if not context.portfolio.positions:
        order_target_percent("AAPL", float(context.params.get("weight", 1.0)))
'''
    frame = pd.DataFrame({'open': [100, 101, 102, 103, 104], 'high': [101, 102, 103, 104, 105],
                          'low': [99, 100, 101, 102, 103], 'close': [100, 101, 102, 103, 104],
                          'volume': [1000] * 5}, index=pd.date_range('2026-01-01', periods=5))
    fetch = Mock(return_value=frame)
    repo = Mock()
    repo.persist_run.side_effect = [101, 102]
    engine = BatchBacktestService(repository=repo, frame_fetcher=fetch, snapshot_store=MarketDataSnapshotStore(tmp_path))
    result = run_backtest_batch({'code': code, 'startDate': '2026-01-01', 'endDate': '2026-01-05',
        '__user_id': 7, 'candidates': [{'weight': .5}, {'weight': 1.0}], 'commission': 0, 'slippage': 0}, service=engine)
    assert fetch.call_count == 1
    assert result['ranking'][0]['candidate'] == 2
    assert result['ranking'][0]['metrics']['totalReturn'] > result['ranking'][1]['metrics']['totalReturn']
    assert all(item['sameMarketData'] is True for item in result['ranking'])
    assert all(item['comparable'] is True for item in result['ranking'])
    assert len(repo.persist_run.call_args_list) == 2
    assert all(call.kwargs['code'] == code.strip() for call in repo.persist_run.call_args_list)


def row(run_id, value=2, code=CODE):
    return {'id': run_id, 'source_id': 8, 'code_hash': strategy_source_code_hash(code),
            'start_date': '2025-01-01', 'end_date': '2025-12-31',
            'initial_capital': 10000, 'commission': 0, 'slippage': 0, 'leverage': 1,
            'market': 'Crypto', 'symbol': 'BTC/USDT', 'timeframe': '1d', 'engine_version': 'v2',
            'params': {'x': 4},
            'result': {'totalReturn': value, 'maxDrawdown': 3, 'totalTrades': 4,
                       'executionAssumptions': {'fillRule': 'signal_next_open'},
                       'sourceSnapshot': {'code': code},
                       'dataProvenance': {'timeframes': {'1d': [{'instrument': 'BTC', 'contentHash': 'same'}]}}}}


def test_evidence_source_is_saved_hash_verified_and_optional():
    saved = row(1)
    assert 'code' not in evidence(saved)['source']
    assert evidence(saved, include_source=True)['source']['code'] == CODE
    saved['result']['sourceSnapshot']['code'] = 'changed editor'
    assert evidence(saved, include_source=True)['source'] == {
        'sourceId': 8, 'codeHash': strategy_source_code_hash(CODE), 'status': 'unavailable', 'code': None}
    del saved['result']['sourceSnapshot']
    assert evidence(saved)['source']['status'] == 'unavailable'


def test_comparison_preserves_missing_values_ties_and_different_conditions():
    a, b, c = row(1, 0), row(2, 5), row(3, 5)
    c['commission'] = .001
    c['result']['dataProvenance'] = {}
    output = compare_runs([a, b, c], baseline_id=1)
    assert [r['rank'] for r in output['items']] == [1, 1, 3]
    assert output['items'][0]['delta']['totalReturn'] == 5
    assert output['items'][0]['delta']['sharpeRatio'] is None
    assert output['items'][0]['comparable'] is True
    assert output['items'][1]['differentSettings'] == ['commission']
    assert output['items'][1]['sameMarketData'] is None
    assert output['items'][1]['comparable'] is False


def test_comparison_does_not_certify_missing_costs_as_equal():
    a, b = row(1), row(2)
    a.pop('commission')
    b.pop('commission')
    output = compare_runs([a, b])
    assert all(item['sameMarketData'] is True for item in output['items'])
    assert all(item['comparable'] is False for item in output['items'])
    assert all('commission' in item['unknownSettings'] for item in output['items'])


def test_comparison_detects_different_execution_rules():
    a, b = row(1), row(2)
    a['result']['executionAssumptions'] = {'fillRule': 'signal_next_open'}
    b['result']['executionAssumptions'] = {'fillRule': 'signal_current_close'}
    item = compare_runs([a, b])['items'][1]
    assert item['comparable'] is False
    assert 'executionAssumptions.fillRule' in item['differentSettings']


def test_evidence_includes_frozen_instrument_rules_and_compares_them():
    a, b = row(1), row(2)
    a['result']['instrumentRulesSnapshot'] = {'snapshotId': 'rules-a'}
    b['result']['instrumentRulesSnapshot'] = {'snapshotId': 'rules-b'}
    assert evidence(a)['instrumentRulesSnapshot'] == {'snapshotId': 'rules-a'}
    item = compare_runs([a, b])['items'][1]
    assert 'instrumentRulesSnapshot' in item['differentSettings']
    assert item['comparable'] is False


@pytest.mark.parametrize('provenance', [
    {}, {'timeframes': {'1d': [None]}}, {'timeframes': ['1d']},
    {'timeframes': {'1d': [{'contentHash': 'same'}]}},
    {'timeframes': {'1d': [{'instrument': 'BTC', 'contentHash': 'same'}], '1h': []}},
])
def test_incomplete_market_evidence_remains_unknown(provenance):
    a, b = row(1), row(2)
    a['result']['dataProvenance'] = b['result']['dataProvenance'] = provenance
    assert all(item['sameMarketData'] is None and item['comparable'] is False
               for item in compare_runs([a, b])['items'])


def test_owned_read_and_filter_endpoints(client, auth, monkeypatch):
    repository = Mock()
    repository.get_run.side_effect = lambda *, user_id, run_id: row(run_id) if user_id == 7 and run_id < 3 else None
    repository.list_runs.return_value = [row(1), row(2)]
    monkeypatch.setattr(research_results, 'StrategyBacktestRepository', lambda: repository)
    response = client.get('/api/agent/v1/backtest/runs?source_id=8&symbol=BTC&start_date=2025-01-01&limit=1', headers=HEADERS)
    assert response.get_json()['data']['next_offset'] == 1
    assert repository.list_runs.call_args.kwargs == {'user_id': 7, 'source_id': 8, 'symbol': 'BTC',
                                                    'start_date': '2025-01-01', 'limit': 2, 'offset': 0}
    assert client.get('/api/agent/v1/backtest/runs?start_date=invalid', headers=HEADERS).status_code == 400
    response = client.get('/api/agent/v1/backtest/runs/1/evidence?include_source=true', headers=HEADERS)
    assert response.get_json()['data']['source']['code'] == CODE
    assert client.get('/api/agent/v1/backtest/runs/3/evidence', headers=HEADERS).status_code == 404
    assert client.get('/api/agent/v1/backtest/compare?run_ids=1,3', headers=HEADERS).status_code == 404
    assert client.get('/api/agent/v1/backtest/compare?run_ids=1,1', headers=HEADERS).status_code == 400
    assert client.get('/api/agent/v1/backtest/compare?run_ids=1,2', headers=HEADERS).status_code == 200


def test_batch_charge_is_per_candidate_and_rollback_precedes_dispatch(monkeypatch):
    from app.services.billing_service import BillingError
    cursor, db, billing, executor = Mock(), Mock(), Mock(), Mock()
    db.cursor.return_value = cursor
    @contextmanager
    def connection():
        yield db
    monkeypatch.setattr(agent_jobs, 'get_db_connection', connection)
    monkeypatch.setattr(agent_jobs, 'get_billing_service', lambda: billing)
    monkeypatch.setattr(agent_jobs, '_get_executor', lambda: executor)
    monkeypatch.setenv('CELERY_TASKS_ENABLED', 'false')
    billing.consume_in_transaction.side_effect = [{'charged': 30}, BillingError('INSUFFICIENT_CREDITS', status=402)]
    with pytest.raises(BillingError):
        agent_jobs.submit_job(user_id=7, agent_token_id=None, kind='backtest_batch', request_payload=BODY, runner=Mock())
    db.commit.assert_not_called()
    executor.submit.assert_not_called()
    billing.consume_in_transaction.side_effect = [{'charged': 30}, {'charged': 30}]
    receipt = agent_jobs.submit_job(user_id=7, agent_token_id=None, kind='backtest_batch', request_payload=BODY, runner=Mock())
    assert receipt['billing']['items'] == [{'charged': 30}, {'charged': 30}]
    assert executor.submit.call_count == 1


def test_batch_refund_preserves_completed_candidate_charge(monkeypatch):
    cursor, db, billing = Mock(), Mock(), Mock()
    db.cursor.return_value = cursor
    charges = [{'charged': 30, 'referenceId': 'a', 'runId': 10}, {'charged': 30, 'referenceId': 'b'}]
    cursor.fetchone.return_value = {'user_id': 7, 'status': 'running', 'request': {'__billing': {'items': charges}}}
    @contextmanager
    def connection():
        yield db
    monkeypatch.setattr(agent_jobs, 'get_db_connection', connection)
    monkeypatch.setattr(agent_jobs, 'get_billing_service', lambda: billing)
    billing.refund_in_transaction.side_effect = lambda cur, uid, charge: {**charge, 'refunded': 30}
    assert agent_jobs._finish_job('batch', 'cancelled') is True
    assert [call.args[2] for call in billing.refund_in_transaction.call_args_list] == charges[1:]
    assert db.commit.call_count == 1


def test_batch_completion_is_durable_and_idempotent(monkeypatch):
    import copy
    import json
    cursor, db = Mock(), Mock()
    db.cursor.return_value = cursor
    row = {'status': 'running', 'request': {'__billing': {'items': [{'charged': 30}, {'charged': 30}]}}}
    cursor.fetchone.side_effect = lambda: copy.deepcopy(row)
    @contextmanager
    def connection():
        yield db
    monkeypatch.setattr(agent_jobs, 'get_db_connection', connection)
    event = {'phase': 'completed', 'candidate': 1, 'runId': 10}
    agent_jobs._record_batch_completion('batch', event)
    row['request'] = json.loads(cursor.execute.call_args.args[1][0])
    assert row['request']['__billing']['items'] == [{'charged': 30, 'runId': 10}, {'charged': 30}]
    agent_jobs._record_batch_completion('batch', event)
    assert db.commit.call_count == 1
    row['status'] = 'cancelled'
    agent_jobs._record_batch_completion('batch', {**event, 'candidate': 2})
    assert db.commit.call_count == 1


def test_saved_evidence_and_portfolio_history_in_postgres(monkeypatch, client, auth):
    import json
    import os
    from pathlib import Path
    from types import SimpleNamespace
    from app.services.strategy_v2 import storage
    from app.utils.db_postgres import PostgresCursor
    dsn = os.getenv('TEST_BACKTEST_BATCH_DSN')
    if not dsn:
        pytest.skip('Set TEST_BACKTEST_BATCH_DSN to an isolated PostgreSQL test database')
    import psycopg2
    from psycopg2.extras import RealDictCursor
    raw = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        init = (Path(__file__).resolve().parents[1] / 'migrations/init.sql').read_text(encoding='utf-8')
        start = init.index('CREATE TABLE IF NOT EXISTS qd_backtest_runs (')
        ddl = init[start:init.index('\n);', start) + 3].replace('CREATE TABLE IF NOT EXISTS', 'CREATE TEMP TABLE')
        with raw.cursor() as cur:
            cur.execute('CREATE TEMP TABLE qd_users (id integer PRIMARY KEY); INSERT INTO qd_users VALUES (7), (8)')
            cur.execute(ddl)
        wrapped = SimpleNamespace(cursor=lambda: PostgresCursor(raw.cursor()), commit=raw.commit)
        @contextmanager
        def connection():
            try:
                yield wrapped
            except Exception:
                raw.rollback()
                raise
        monkeypatch.setattr(storage, 'get_db_connection', connection)
        repository = storage.StrategyBacktestRepository()
        ids = []
        for owner, symbol, manifest, provenance in (
            (7, 'basket:2', {'universe': {'instruments': [{'market': 'USStock', 'symbol': 'AAPL'}]}}, {}),
            (7, 'universe:example', {}, {'symbols': [{'instrument': 'USStock:AAPL', 'contentHash': 'same'}]}),
            (8, 'AAPL', {}, {}),
        ):
            ids.append(repository.persist_run(user_id=owner, strategy_id=9, source_id=8, strategy_name='Fixture',
                market='USStock,HKStock', symbol=symbol, timeframe='1d', start_date='2025-01-01',
                end_date='2025-12-31', initial_capital=10000, commission=0, slippage=0, leverage=1,
                manifest=manifest, params={'period': 5}, result={'totalReturn': 2, 'dataProvenance': provenance,
                    'equityCurve': [{'time': f'2025-01-01T00:{i:02d}:00Z', 'value': 10000 + i}
                                    for i in range(60)]}, code=CODE))
        with raw.cursor() as cur:
            cur.execute("UPDATE qd_backtest_runs SET created_at = '2026-01-31 23:59:59'")
        raw.commit()
        filters = dict(user_id=7, source_id=8, strategy_id=9, market='USStock', symbol='aapl',
            start_date='2025-06-01', end_date='2025-08-31', created_from='2026-01-31', created_to='2026-01-31')
        assert [r['id'] for r in repository.list_runs(**filters)] == ids[1::-1]
        assert [r['id'] for r in repository.list_runs(**filters, limit=1, offset=1)] == [ids[0]]
        assert repository.list_runs(**{**filters, 'start_date': '2026-01-01', 'end_date': ''}) == []
        assert repository.get_run(user_id=7, run_id=ids[2]) is None
        saved = repository.get_run(user_id=7, run_id=ids[0])
        assert evidence(saved, include_source=True)['source']['code'] == CODE
        assert saved['params'] == {'period': 5}
        assert [p['value'] for p in saved['result']['equityCurve']] == [10000, 10059]
        response = client.get('/api/agent/v1/backtest/runs?market=USStock&symbol=aapl&limit=1', headers=HEADERS)
        assert response.status_code == 200
        assert response.get_json()['data']['items'][0]['id'] == ids[1]
        assert response.get_json()['data']['next_offset'] == 1
        response = client.get(f'/api/agent/v1/backtest/runs/{ids[0]}/evidence?include_source=true', headers=HEADERS)
        assert response.get_json()['data']['source']['code'] == CODE
        assert client.get(f'/api/agent/v1/backtest/runs/{ids[2]}/evidence', headers=HEADERS).status_code == 404
        assert client.get(f'/api/agent/v1/backtest/compare?run_ids={ids[0]},{ids[2]}', headers=HEADERS).status_code == 404
    finally:
        raw.close()
