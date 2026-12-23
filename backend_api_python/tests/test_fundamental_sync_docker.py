"""Opt-in integration checks for durable jobs and point-in-time coverage."""
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event
from types import SimpleNamespace

import pandas as pd
import pytest

from app.data.market_symbols_seed import search_symbols
from app.services import fundamental_sync as sync
from app.services.fundamental_coverage import coverage_for
from app.services.fundamental_data import FundamentalDataService
from app.services.market_data_collector import MarketDataCollector
from app.services.universe import get_universe_service

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    os.getenv('QD_SP500_DOCKER_TEST') != '1' or 'qd_portfolio_test' not in os.getenv('DATABASE_URL', ''),
    reason='Requires isolated portfolio Docker database',
)]


@pytest.fixture
def pool():
    uid = sync.query('INSERT INTO qd_users(username,password_hash) VALUES (%s,%s) RETURNING id', ('fundamental-' + uuid.uuid4().hex, '!'))['id']
    symbols = ['T' + uuid.uuid4().hex[:8].upper() for _ in range(2)]
    universe = get_universe_service().create_manual(uid, dict(name='Fundamental test', market='USStock', members=[dict(symbol=s) for s in symbols]))
    yield uid, universe['id'], symbols
    sync.query('DELETE FROM qd_fundamental_snapshots WHERE symbol=ANY(%s)', (symbols,))
    sync.query('DELETE FROM qd_universes WHERE id=%s', (universe['id'],))
    sync.query('DELETE FROM qd_users WHERE id=%s', (uid,))


def write_snapshot(market, symbol, available=None, net_income=10, source='integration-fixture'):
    FundamentalDataService.upsert(dict(market=market, symbol=symbol, period_end=date.today()-timedelta(days=60),
        available_at=available or date.today()-timedelta(days=10), source=source,
        market_cap=1000, shares_outstanding=10, net_income=net_income))


def test_us_market_catalogue_excludes_unverified_and_foreign_issues_before_queueing(pool):
    uid, _, symbols = pool
    foreign = (
        '000040.KS 000070.KS 000087.KS 000320.KS 000325.KS 000390.KS 000660.KS 000725.KS '
        '002210.KS 002450.KS 002720.KS 002870.KS 0029.KL 004060.KS 00406A.TW 0044K0.KQ '
        '0071M0.KQ 0096B0.KQ 0105P0.KQ 010780.KS 0127T0.KS 0127V0.KS 0174R0.KS 0197X0.KS'
    ).split()
    listed, unverified = symbols
    share_class = listed + '.B'
    legacy = unverified + '.V'
    issues = [listed, share_class, unverified, legacy, *foreign]
    inserted = sync.query("""INSERT INTO qd_market_symbols
            (market,symbol,name,exchange,market_type,asset_class,is_active)
        SELECT 'USStock',ticker,ticker,venue,'spot','equity',1
        FROM unnest(%s::text[], %s::text[]) AS sample(ticker,venue)
        ON CONFLICT DO NOTHING RETURNING id,asset_id""",
        (issues, ['NASDAQ', 'NYSE'] + [''] * (len(issues) - 2)), True)
    job = None
    try:
        job = sync.start_job(uid, market='USStock', incremental=False)
        items = sync.query('SELECT symbol FROM qd_fundamental_sync_items WHERE job_id=%s',
                           (job['job_id'],), True)
        assert {row['symbol'] for row in items}.intersection(issues) == {listed, share_class}
        assert sync.eligible_sync_item('USStock', share_class, 'USStock')
        assert search_symbols('USStock', share_class)[0]['symbol'] == share_class
        assert search_symbols('USStock', legacy) == []
        assert not sync.eligible_sync_item('USStock', legacy, 'USStock')
    finally:
        if job and job['started']:
            sync.query('DELETE FROM qd_fundamental_sync_jobs WHERE id=%s', (job['job_id'],))
        sync.query('DELETE FROM qd_market_symbols WHERE id=ANY(%s)', ([r['id'] for r in inserted],))
        sync.query("""DELETE FROM qd_market_assets a WHERE id=ANY(%s)
            AND NOT EXISTS (SELECT 1 FROM qd_market_symbols s WHERE s.asset_id=a.id)""",
            ([r['asset_id'] for r in inserted],))


@pytest.mark.parametrize('foreign_symbol', ['000040.KS', 'GTC.L', 'HKBN.F', 'GVR.V'])
def test_legacy_market_job_does_not_query_or_retry_foreign_listings(pool, monkeypatch, foreign_symbol):
    uid, _, symbols = pool
    members = [dict(market='USStock', symbol=foreign_symbol)]
    monkeypatch.setattr(sync, 'scope_members', lambda *a, **kw: members)
    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: pytest.fail('unexpected provider request'))
    job = sync.start_job(uid, market='USStock', incremental=False)
    try:
        assert sync.run_one()
        members[0] = dict(market='USStock', symbol=symbols[0])
        status = sync.market_status(uid, 'USStock')['job']
        assert status['retryable_failed'] == 0
        assert status['items'][0]['attempts'] == 1
        assert status['items'][0]['out_of_scope']
        with pytest.raises(ValueError, match='invalidRetry'):
            sync.start_job(uid, market='USStock', retry_job=job['job_id'])
    finally:
        sync.query('DELETE FROM qd_fundamental_sync_jobs WHERE id=%s', (job['job_id'],))


def test_batch_job_persists_then_supplies_live_panel(pool, monkeypatch):
    uid, universe, symbols = pool
    calls = []
    def provider(**kw):
        calls.append(kw['symbol'])
        write_snapshot(**kw)
    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(sync_history=provider))
    accepted = ['market_cap', 'net_income']
    initial = coverage_for(uid, universe, accepted)
    assert initial['ready'] == 0
    job = sync.start_job(uid, universe)
    assert not sync.start_job(uid, universe)['started']
    assert sync.run_one()
    assert sync.run_one()
    assert not sync.run_one()
    result = sync.status_for(uid, universe)
    assert result['job']['id'] == job['job_id']
    assert result['job']['status'] == 'complete'
    assert sorted(calls) == sorted(symbols)
    assert coverage_for(uid, universe, accepted)['ready'] == 2
    service = FundamentalDataService()
    members = [dict(key='USStock:' + symbol, market='USStock', symbol=symbol) for symbol in symbols]
    frames = {item['key']: pd.DataFrame({'close': [105]}, index=[pd.Timestamp(date.today())]) for item in members}
    panel = service.enrich_panel(frames, members)
    from app.services.strategy_v2.readiness import validate_fundamentals
    validate_fundamentals(panel, ['market_cap', 'net_income'])
    assert all(frame.iloc[-1]['market_cap'] == 1050 for frame in panel.values())


def test_failure_retry_and_new_job_only_contains_failed_symbols(pool, monkeypatch):
    uid, universe, symbols = pool
    failing = {symbols[0]}
    def provider(**kw):
        if kw['symbol'] in failing:
            raise TimeoutError('injected')
        write_snapshot(**kw)
    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(sync_history=provider))
    job = sync.start_job(uid, universe)
    for _ in range(4):
        sync.query("UPDATE qd_fundamental_sync_items SET retry_at=NOW() WHERE job_id=%s", (job['job_id'],))
        assert sync.run_one()
    assert sync.status_for(uid, universe)['job']['status'] == 'partial'
    failing.clear()
    retry = sync.start_job(uid, universe, retry_job=job['job_id'])
    assert len(sync.status_for(uid, universe)['job']['items']) == 1
    assert sync.run_one()
    assert sync.status_for(uid, universe)['job']['id'] == retry['job_id']
    assert coverage_for(uid, universe, ['market_cap', 'net_income'])['ready'] == 2


def test_expired_claim_recovers_and_concurrent_ticks_do_not_duplicate(pool, monkeypatch):
    uid, universe, symbols = pool
    job = sync.start_job(uid, universe)
    sync.query("UPDATE qd_fundamental_sync_items SET status='running',attempts=1,token='dead',lease_until=NOW()-INTERVAL '1 minute' WHERE job_id=%s AND symbol=%s", (job['job_id'], symbols[0]))
    calls = []
    def provider(**kw):
        calls.append(kw['symbol'])
        write_snapshot(**kw)
    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(sync_history=provider))
    with ThreadPoolExecutor(max_workers=2) as executor:
        assert all(executor.map(lambda _: sync.run_one(), range(2)))
    assert sorted(calls) == sorted(symbols)
    assert sync.status_for(uid, universe)['job']['status'] == 'complete'


@pytest.mark.parametrize('provider_fails', [False, True])
def test_cancelled_market_job_ignores_late_provider_completion(pool, monkeypatch, provider_fails):
    uid, _, symbols = pool
    monkeypatch.setattr(sync, 'scope_members', lambda *a, **kw: [dict(market='USStock', symbol=s) for s in symbols])
    entered, resume = Event(), Event()

    def provider(**kwargs):
        entered.set()
        assert resume.wait(10)
        if provider_fails:
            raise TimeoutError('late response after cancellation')

    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(sync_history=provider))
    job = sync.start_job(uid, market='USStock', incremental=False, auto_update=True)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(sync.run_one)
        try:
            assert entered.wait(10)
            sync.cancel_market('USStock')
        finally:
            resume.set()
        assert running.result(timeout=10)
    state = sync.query('SELECT status FROM qd_fundamental_sync_jobs WHERE id=%s', (job['job_id'],))
    items = sync.query('SELECT status,token,lease_until FROM qd_fundamental_sync_items WHERE job_id=%s', (job['job_id'],), True)
    assert state['status'] == 'cancelled'
    assert all(row['status'] == 'cancelled' and row['token'] is None and row['lease_until'] is None for row in items)
    assert sync.query('SELECT enabled FROM qd_fundamental_sync_schedules WHERE user_id=%s', (uid,))['enabled']
    assert not sync.run_one()


def test_expired_worker_cannot_overwrite_new_claim(pool, monkeypatch):
    uid, universe, _ = pool
    job = sync.start_job(uid, universe)

    def provider(**kwargs):
        sync.query("UPDATE qd_fundamental_sync_items SET token='new-owner',attempts=2 WHERE job_id=%s AND symbol=%s", (job['job_id'], kwargs['symbol']))
        raise TimeoutError('stale worker result')

    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(sync_history=provider))
    assert sync.run_one()
    row = sync.query("SELECT status,attempts,token FROM qd_fundamental_sync_items WHERE job_id=%s AND token='new-owner'", (job['job_id'],))
    assert row == dict(status='running', attempts=2, token='new-owner')


def test_provider_gate_serializes_workers_and_preserves_cooldown():
    from app.services.market import provider_gate as gate

    sync.query("DELETE FROM qd_market_provider_gates WHERE provider='equity_bulk'")
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            claims = list(executor.map(lambda _: gate.acquire_batch(), range(2)))
        tokens = [token for token in claims if token]
        assert len(tokens) == 1
        old = tokens[0]
        sync.query("UPDATE qd_market_provider_gates SET lease_until=NOW()-INTERVAL '1 second' WHERE provider='equity_bulk'")
        new = gate.acquire_batch()
        assert new and new != old
        gate.release_batch(old)
        assert gate.acquire_batch() is None
        assert gate.admit()
        assert not gate.admit()
        gate.defer()
        gate.release_batch(new)
        assert gate.acquire_batch() is None
        assert not gate.admit()
        sync.query("UPDATE qd_market_provider_gates SET next_at=NOW()-INTERVAL '1 second' WHERE provider='equity_bulk'")
        assert gate.acquire_batch()
    finally:
        sync.query("DELETE FROM qd_market_provider_gates WHERE provider='equity_bulk'")


def test_current_snapshot_does_not_backfill_and_missing_is_not_profit_zero(pool):
    uid, universe, symbols = pool
    write_snapshot('USStock', symbols[0], available=date.today(), net_income=0)
    write_snapshot('USStock', symbols[1], available=date.today(), net_income=None)
    accepted = ['market_cap', 'net_income']
    assert coverage_for(uid, universe, accepted, as_of=date.today()-timedelta(days=1))['ready'] == 0
    result = coverage_for(uid, universe, accepted)
    assert result['ready'] == 1
    assert next(row for row in result['items'] if row['symbol'] == symbols[1])['missing'] == ['net_income']


def test_older_report_does_not_hide_missing_fields_in_latest_period(pool):
    _, universe, symbols = pool
    symbol = symbols[0]
    today = date.today()
    FundamentalDataService.upsert(dict(
        market='USStock', symbol=symbol, period_end=today, available_at=today,
        source='old-incomplete', market_cap=1000, net_income=None,
    ))
    FundamentalDataService.upsert(dict(
        market='USStock', symbol=symbol, period_end=today-timedelta(days=60), available_at=today,
        source='corrected-provider', market_cap=1000, net_income=25,
    ))

    result = coverage_for(pool[0], universe, ['market_cap', 'net_income'])
    corrected = next(row for row in result['items'] if row['symbol'] == symbol)

    assert corrected['ready'] is False
    assert corrected['missing'] == ['net_income']
    assert corrected['source'] == 'old-incomplete'
    assert corrected['period_end'] == today


def test_successful_provider_collection_is_not_failed_by_optional_field_coverage(pool, monkeypatch):
    uid, universe, symbols = pool
    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(
        sync_history=lambda **kw: write_snapshot(**kw, source='yfinance_quarterly')))
    job = sync.start_job(uid, universe)
    assert sync.run_one() and sync.run_one()
    status = sync.status_for(uid, universe)['job']
    assert status['status'] == 'complete'
    assert all(item['status'] == 'success' and item['attempts'] == 1 for item in status['items'])
    assert coverage_for(uid, universe)['ready'] == 0


def test_market_schedule_runs_when_due_and_private_universe_stays_private(pool, monkeypatch):
    from app.services.market import data_scope
    uid, universe, symbols = pool
    monkeypatch.setattr(data_scope, 'market_members', lambda market: [dict(market=market,symbol=s) for s in symbols])
    sync.set_schedule(uid, None, True, market='USStock', include_new=True)
    assert sync.market_status(uid, 'USStock')['schedule']['include_new'] is True
    assert sync.market_status(uid, 'USStock')['job'] is None
    sync.query("UPDATE qd_fundamental_sync_schedules SET next_at=NOW()-INTERVAL '1 minute' WHERE scope_market='USStock'")
    sync.enqueue_scheduled()
    assert sync.market_status(uid, 'USStock')['job']['status'] == 'queued'
    sync.enqueue_scheduled()
    assert sync.query("SELECT COUNT(*) AS n FROM qd_fundamental_sync_jobs WHERE scope_market='USStock' AND user_id=%s", (uid,))['n'] == 1
    sync.set_schedule(uid, None, False, market='USStock')
    assert not sync.market_status(uid, 'USStock')['schedule']['enabled']
    sync.cancel_market('USStock')
    with pytest.raises(ValueError):
        sync.status_for(uid + 10000, universe)


def test_admin_routes_enforce_role_and_use_real_database(pool, app, monkeypatch):
    from app.utils.auth import generate_token
    from app.services.market import data_scope
    uid, universe, symbols = pool
    monkeypatch.setattr(data_scope, 'market_members', lambda market: [dict(market=market,symbol=s) for s in symbols])
    sync.query("INSERT INTO qd_user_client_sessions(user_id,client_type,token_version) VALUES(%s,'pc',1)", (uid,))
    user = sync.query('SELECT username,token_version FROM qd_users WHERE id=%s', (uid,))
    headers = {'Authorization': 'Bearer ' + generate_token(uid, user['username'], 'user', user['token_version'])}
    client = app.test_client()
    url = '/api/factors/fundamentals/market/USStock'
    assert client.get(url).status_code == 401
    assert client.get(url, headers=headers).status_code == 403
    sync.query("UPDATE qd_users SET role='admin' WHERE id=%s", (uid,))
    headers = {'Authorization': 'Bearer ' + generate_token(uid, user['username'], 'admin', user['token_version'])}
    response = client.get(url, headers=headers)
    assert response.status_code == 200
    assert response.json['data']['coverage']['ready'] == 0
    assert client.post(url + '/sync', json={'fields': ['bad']}, headers=headers).status_code == 400
    assert client.post(url + '/sync', json={'incremental': 'false'}, headers=headers).status_code == 400
    assert client.post(url + '/sync', json={'mode': 'history'}, headers=headers).json['data']['started']
    assert not client.post(url + '/sync', json={'mode': 'history'}, headers=headers).json['data']['started']


def test_incremental_skips_fresh_reports_and_fetches_only_new_member(pool, monkeypatch):
    uid, universe, symbols = pool
    calls = []
    def provider(**kw):
        calls.append(kw['symbol'])
        write_snapshot(**kw, source='yfinance_quarterly')
    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(sync_history=provider))
    sync.start_job(uid, universe)
    assert sync.run_one() and sync.run_one()
    calls.clear()
    sync.start_job(uid, universe)
    job = sync.status_for(uid, universe)['job']
    assert job['status'] == 'complete' and job['skipped_count'] == 2
    assert not sync.run_one() and not calls
    new_symbol = 'T' + uuid.uuid4().hex[:8].upper()
    symbols.append(new_symbol)
    get_universe_service().replace_manual_members(uid, universe, [dict(symbol=s) for s in symbols])
    sync.start_job(uid, universe)
    assert sync.run_one()
    assert calls == [new_symbol]
    assert sync.status_for(uid, universe)['job']['skipped_count'] == 2
    sync.start_job(uid, universe, incremental=False)
    assert len(sync.status_for(uid, universe)['job']['items']) == 3


def test_recent_snapshot_does_not_suppress_first_historical_import(pool):
    uid, universe, symbols = pool
    for symbol in symbols:
        write_snapshot('USStock', symbol)
    sync.start_job(uid, universe)
    assert len(sync.status_for(uid, universe)['job']['items']) == 2


def test_automatic_failures_cool_down_and_explicit_retry_bypasses_wait(pool, monkeypatch):
    uid, universe, symbols = pool
    def provider(**kw):
        if kw['symbol'] == symbols[0]:
            raise TimeoutError('injected')
        write_snapshot(**kw, source='yfinance_quarterly')
    monkeypatch.setattr(sync, 'get_fundamental_data_service', lambda: SimpleNamespace(sync_history=provider))
    job = sync.start_job(uid, universe)
    for _ in range(4):
        sync.query('UPDATE qd_fundamental_sync_items SET retry_at=NOW() WHERE job_id=%s', (job['job_id'],))
        assert sync.run_one()
    sync.start_job(uid, universe)
    assert sync.status_for(uid, universe)['job']['skipped_count'] == 2
    sync.start_job(uid, universe, retry_job=job['job_id'])
    assert [i['symbol'] for i in sync.status_for(uid, universe)['job']['items']] == [symbols[0]]


def test_ai_fundamentals_write_through_and_reuse_rich_snapshot(pool, monkeypatch):
    _, _, symbols = pool
    symbol = symbols[0]
    provider_payload = {
        'source': 'integration-provider',
        'market_cap': 1_500_000_000.0,
        'net_income': 125_000_000.0,
        'roe': 18.5,
        'financial_statements': {
            'latest_quarter': {
                'period_end': (date.today() - timedelta(days=30)).isoformat(),
                'currency': 'USD',
                'income_statement': {
                    'total_revenue': 450_000_000.0,
                    'net_income': 125_000_000.0,
                },
            },
        },
        'earnings': {
            'history': [
                {
                    'date': (date.today() - timedelta(days=30)).isoformat(),
                    'eps_actual': 2.1,
                    'eps_estimate': 1.9,
                },
            ],
        },
    }

    writer = MarketDataCollector.__new__(MarketDataCollector)
    monkeypatch.setattr(writer, '_fetch_fundamental_uncached', lambda market, requested: provider_payload)
    first = writer._get_fundamental('USStock', symbol)
    assert first['data_quality']['storage']['writeback'] == 'success'

    row = sync.query(
        '''SELECT metadata_json FROM qd_fundamental_snapshots
           WHERE market=%s AND symbol=%s ORDER BY ingested_at DESC LIMIT 1''',
        ('USStock', symbol),
    )
    stored = row['metadata_json']['analysisPayload']
    assert stored['financial_statements']['latest_quarter']['income_statement']['net_income'] == 125_000_000.0
    assert stored['earnings']['history'][0]['eps_actual'] == 2.1

    write_snapshot(
        'USStock',
        symbol,
        available=date.today(),
        source='yfinance_quarterly',
    )

    provider_calls = []
    reader = MarketDataCollector.__new__(MarketDataCollector)
    monkeypatch.setattr(
        reader,
        '_fetch_fundamental_uncached',
        lambda market, requested: provider_calls.append((market, requested)),
    )
    second = reader._get_fundamental('USStock', symbol)
    assert provider_calls == []
    assert second['data_quality']['storage']['served_from'] == 'database'
    statement = second['financial_statements']['latest_quarter']
    original = provider_payload['financial_statements']['latest_quarter']
    assert {key: statement[key] for key in original} == original
    assert statement['derived']['profit_margin'] == pytest.approx(125_000_000 / 450_000_000 * 100)
    assert second['earnings'] == provider_payload['earnings']
