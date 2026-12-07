"""Opt-in real PostgreSQL checks; all writes stay in a random test schema."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from app.services import ai_token_meter as meter, ai_token_catalog as catalog, ai_token_admin as statements
from app.services import ai_credit_statement as credit_statements
from app.services.ai_token_pricing import MeteringError
from app.utils.db_postgres import PostgresCursor


@pytest.fixture
def pg(monkeypatch):
    dsn = os.getenv('QD_TEST_POSTGRES_DSN')
    if not dsn:
        pytest.skip('QD_TEST_POSTGRES_DSN required for isolated PostgreSQL tests')
    schema = 'qd_meter_test_' + uuid4().hex
    admin = psycopg2.connect(dsn, connect_timeout=5)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))
    class Connection:
        def __init__(self, native): self.native = native
        def cursor(self): return PostgresCursor(self.native.cursor(cursor_factory=RealDictCursor))
        def commit(self): self.native.commit()
    @contextmanager
    def connect():
        native = psycopg2.connect(dsn, connect_timeout=5)
        try:
            with native.cursor() as cur:
                cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            yield Connection(native)
        except BaseException:
            native.rollback()
            raise
        finally:
            native.close()
    def query(statement, args=()):
        with connect() as db:
            cur = db.cursor()
            cur.execute(statement, args)
            rows = cur.fetchall() if cur._cursor.description else []
            db.commit()
            return rows
    try:
        query('CREATE TABLE qd_users(id INTEGER PRIMARY KEY, credits NUMERIC(20,2))')
        query('''CREATE TABLE qd_credits_log(id SERIAL PRIMARY KEY,user_id INTEGER,action TEXT,amount NUMERIC(20,2),
                 balance_after NUMERIC(20,2),feature TEXT,reference_id TEXT,remark TEXT,created_at TIMESTAMPTZ)''')
        migration = (Path(__file__).parents[1] / 'migrations/20261206_ai_token_billing.sql').read_text(encoding='utf-8')
        query(migration)
        query(migration)
        pagination_migration = (Path(__file__).parents[1] / 'migrations/20261206_ai_usage_pagination.sql').read_text(encoding='utf-8')
        query(pagination_migration)
        query(pagination_migration)
        query('INSERT INTO qd_users(id,credits) VALUES (1,100),(2,100)')
        monkeypatch.setattr(meter, 'get_db_connection', connect)
        monkeypatch.setattr(catalog, 'get_db_connection', connect)
        monkeypatch.setattr(statements, 'get_db_connection', connect)
        monkeypatch.setattr(credit_statements, 'get_db_connection', connect)
        yield query
    finally:
        # Only this fixture's literal, randomly generated schema is removed.
        assert schema.startswith('qd_meter_test_') and len(schema) == 46
        with admin.cursor() as cur:
            cur.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        admin.close()


def hold(key='one', ordinal=1, amount='10', uid=1, mode='enforced', rates=None):
    return meter.reserve({'user_id': uid, 'key': key, 'feature': 'test', 'ordinal': ordinal}, mode, '50',
                         'test-channel', 'test-model', {'rates': rates or dict(input='100',output='400',cache_read='10',cache_write='100')}, Decimal(amount))


def usage(attempt, count=1000):
    attempt['usage'] = dict(input=count, output=0, cache_read=0, cache_write=0)
    return attempt


def test_credit_statement_merges_calls_before_paging_without_changing_wallet_or_ledger(pg):
    first = hold(key='first')
    second = hold(key='second')
    assert meter.settle(usage(first), True)
    assert meter.settle(usage(second, 2000), True)
    hold(key='other-user', uid=2)
    before = pg('SELECT * FROM qd_credits_log ORDER BY id')
    wallet = pg('SELECT * FROM qd_users ORDER BY id')
    result = credit_statements.credit_statement(1, page_size=1)
    assert result['total'] == 2
    row = result['items'][0]
    assert row['reference_id'] == second['id']
    assert row['amount'] == '-0.200000'
    assert row['action'] == 'ai_charge'
    assert row['balance_after'] is None
    last = credit_statements.credit_statement(1, page=999, page_size=1)
    assert last['page'] == 2 and last['items'][0]['reference_id'] == first['id']
    assert credit_statements.credit_statement(2)['total'] == 1
    assert credit_statements.credit_statement(0)['items'] == []
    assert pg('SELECT * FROM qd_credits_log ORDER BY id') == before
    assert pg('SELECT * FROM qd_users ORDER BY id') == wallet


def test_credit_statement_pending_full_charge_failure_release_and_small_amounts(pg):
    pending = hold(key='pending')
    unknown = hold(key='unknown')
    meter.settle(unknown, True)
    full = hold(key='full', amount='0.1')
    meter.settle(usage(full), True)
    failed = hold(key='failed')
    meter.settle(usage(failed), False)
    released = hold(key='released')
    pg("UPDATE qd_ai_meter_attempts SET updated_at=NOW()-INTERVAL '31 minutes' WHERE id=?", (released['id'],))
    assert meter.settle(released, False, release_unknown=True)
    small = hold(key='small')
    meter.settle(usage(small, 1), True)
    hold(key='free', amount='0')
    rows = {row['reference_id']: row for row in credit_statements.credit_statement(1)['items']}
    assert len(rows) == 6
    for attempt in (pending, unknown):
        assert rows[attempt['id']]['action'] == 'ai_pending'
        assert rows[attempt['id']]['amount'] == '-10.000000'
    assert rows[full['id']]['amount'] == '-0.100000'
    assert rows[small['id']]['amount'] == '-0.000100'
    for attempt in (failed, released):
        assert rows[attempt['id']]['action'] == 'ai_no_charge'
        assert rows[attempt['id']]['amount'] == '0.000000'


def test_credit_statement_keeps_orphans_incomplete_history_and_non_ai_entries(pg):
    incomplete = hold(key='incomplete')
    meter.settle(usage(incomplete), True)
    pg("DELETE FROM qd_credits_log WHERE reference_id=? AND action='ai_hold'", (incomplete['id'],))
    foreign = hold(key='foreign', uid=2)
    for action, feature, reference in [
        ('ai_hold', 'ai_tokens', 'invalid-uuid'), ('ai_release', 'ai_tokens', None),
        ('refund', None, incomplete['id']), ('recharge', None, None),
        ('ai_hold', 'ai_tokens', foreign['id']),
    ]:
        pg('''INSERT INTO qd_credits_log(user_id,action,amount,balance_after,feature,reference_id,created_at)
              VALUES(1,?,1,100,?,?,NOW())''', (action, feature, reference))
    rows = credit_statements.credit_statement(1)['items']
    assert len(rows) == 6
    assert all(row['action'] not in ('ai_charge', 'ai_no_charge', 'ai_pending') for row in rows)
    assert len([row for row in rows if row['action'] == 'ai_release']) == 2


def test_credit_statement_many_pages_have_no_missing_or_duplicate_calls(pg):
    for i in range(61):
        attempt = hold(key=f'call-{i}', amount='0.1')
        meter.settle(usage(attempt, 1), True)
    pages = [credit_statements.credit_statement(1, page=i, page_size=10) for i in range(1, 8)]
    ids = [row['id'] for page in pages for row in page['items']]
    assert len(ids) == len(set(ids)) == 61
    assert all(page['total'] == 61 for page in pages)


def test_statement_pages_cover_all_stored_attempts_and_isolate_tenants(pg):
    attempt = hold(uid=1)
    hold(key='other-user', uid=2)
    pg('''INSERT INTO qd_ai_meter_attempts(id,run_id,ordinal,channel,model,price_snapshot,created_at)
          SELECT gen_random_uuid(),run_id,n,channel,model,price_snapshot,created_at
          FROM qd_ai_meter_attempts CROSS JOIN generate_series(2,121) AS n WHERE id=?''', (attempt['id'],))
    pages = [statements.usage_statement(1, page=n, page_size=20) for n in range(1, 8)]
    ids = [row['id'] for page in pages for row in page['items']]
    assert len(ids) == len(set(ids)) == 121
    assert all(page['total'] == 121 for page in pages)
    assert all(row['user_id'] == 1 for page in pages for row in page['items'])
    assert statements.usage_statement(page=1)['total'] == 122
    assert statements.usage_statement(2, page=1)['total'] == 1
    assert statements.usage_statement(0, page=1)['total'] == 0


def test_atomic_hold_settle_and_duplicate(pg):
    a = hold()
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('90')
    meter.settle(usage(a), True)
    meter.settle(usage(a), True)
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('99.9')
    assert pg('SELECT SUM(amount) AS total FROM qd_credits_log')[0]['total'] == Decimal('-.1')
    with pytest.raises(MeteringError, match='duplicate'):
        hold()
    assert len(pg('SELECT * FROM qd_ai_meter_attempts')) == 1


def test_unknown_usage_recovery_and_late_completion(pg):
    a = hold()
    meter.settle(a, True)
    assert pg('SELECT state FROM qd_ai_meter_attempts')[0]['state'] == 'unknown'
    assert meter.release_stale_holds() == 0
    pg("UPDATE qd_ai_meter_attempts SET updated_at=NOW()-INTERVAL '31 minutes'")
    assert meter.release_stale_holds() == 1
    meter.settle(usage(a), True)
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('100')


def test_optional_cache_settles_with_exact_six_decimal_ledger(pg):
    a = hold(rates=dict(input='169', output='247', cache_read=None, cache_write=None))
    a['usage'] = dict(input=21496, output=463, cache_read=0, cache_write=0)
    meter.settle(a, True)
    meter.settle(a, True)
    row = pg('SELECT state, charged FROM qd_ai_meter_attempts')[0]
    assert row['state'] == 'settled'
    assert row['charged'] == Decimal('3.747185')
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('96.252815')
    assert pg('SELECT SUM(amount) AS total FROM qd_credits_log')[0]['total'] == Decimal('-3.747185')


def test_unexpected_cache_usage_is_not_silently_free_and_hold_is_recoverable(pg):
    a = hold(rates=dict(input='100', output='400', cache_read=None, cache_write=None))
    a['usage'] = dict(input=1000, output=20, cache_read=100, cache_write=0)
    meter.settle(a, True)
    row = pg('SELECT state, usage, charged FROM qd_ai_meter_attempts')[0]
    assert row['state'] == 'unknown'
    assert row['usage']['cache_read'] == 100
    assert row['charged'] == 0
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('90')
    assert meter.release_stale_holds() == 0
    pg("UPDATE qd_ai_meter_attempts SET updated_at=NOW()-INTERVAL '31 minutes'")
    assert meter.release_stale_holds() == 1
    meter.settle(a, True)
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('100')
    assert pg('SELECT state FROM qd_ai_meter_attempts')[0]['state'] == 'released'


def test_parallel_same_request_claimed_once(pg):
    def submit(_):
        try: return hold()['id']
        except MeteringError: return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(8)))
    assert sum(bool(r) for r in results) == 1
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('90')


def test_recovery_rechecks_freshness_under_lock(pg):
    a = hold()
    assert meter.settle(a, False, release_unknown=True) is False
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('90')
    assert pg('SELECT state FROM qd_ai_meter_attempts')[0]['state'] == 'running'


def test_parallel_wallet_never_overdraws(pg):
    def submit(i):
        try: return hold(key=str(i), amount='40')['id']
        except MeteringError: return None
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(submit, range(6)))
    assert sum(bool(r) for r in results) == 2
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('20')


def test_task_budget_enforced_before_upstream(pg):
    hold(ordinal=1, amount='30')
    with pytest.raises(MeteringError, match='budget'):
        hold(ordinal=2, amount='30')
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('70')


def test_failed_attempt_not_charged_and_price_snapshot_immutable(pg):
    a = hold()
    meter.settle(usage(a), False)
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('100')
    assert pg('SELECT quoted FROM qd_ai_meter_attempts')[0]['quoted'] == Decimal('.1')


def test_explicit_rejection_immediately_releases_without_inventing_usage(pg):
    a = hold()
    a['rejected'] = True
    assert meter.settle(a, False)
    assert meter.settle(a, False) is False
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('100')
    row = pg('SELECT state, usage, charged FROM qd_ai_meter_attempts')[0]
    assert row['state'] == 'failed' and row['usage'] is None and row['charged'] == 0
    assert pg('SELECT SUM(amount) AS total FROM qd_credits_log')[0]['total'] == 0


def test_shadow_rejected_and_small_fraction_charged(pg):
    with pytest.raises(MeteringError, match='obsolete_meter_mode'):
        hold(mode='shadow')
    assert not pg('SELECT * FROM qd_ai_meter_attempts')
    a = hold()
    meter.settle(usage(a, 1), True)
    row = pg('SELECT charged,quoted FROM qd_ai_meter_attempts')[0]
    assert row['charged'] == row['quoted'] == Decimal('.0001')
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('99.9999')


def test_user_scope_and_overrun_capped(pg):
    a = hold(uid=1, amount='.01')
    hold(uid=2, amount='10')
    meter.settle(usage(a), True)
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('99.99')
    assert pg('SELECT credits FROM qd_users WHERE id=2')[0]['credits'] == Decimal('90')


def test_catalog_optimistic_revision(pg):
    config = catalog.load_catalog()
    catalog.save_catalog(config)
    with pytest.raises(MeteringError, match='revision_conflict'):
        catalog.save_catalog(config)


def test_optional_cache_roundtrip_and_runtime_reservation(pg, monkeypatch):
    from types import SimpleNamespace
    config = catalog.load_catalog()
    config['channels'] = [dict(id='test', provider='custom', base_url='https://model.example/v1',
        enabled=True, default_model='test-model', models=[dict(id='test-model', enabled=True,
        usage_verified=True, max_input=10000, max_output=1000,
        rates=dict(input='100', output='400', cache_read='', cache_write=' '))])]
    config['selected_channel'] = 'test'
    catalog.save_catalog(config)
    loaded = catalog.load_catalog()
    model = loaded['channels'][0]['models'][0]
    assert 'cache_not_applicable' not in model
    assert model['rates']['cache_read'] is None
    assert model['rates']['cache_write'] is None
    monkeypatch.setattr(meter, 'runtime_catalog', lambda: loaded)
    with meter.billing_actor(1, 'test', 'optional-cache'):
        a = meter.begin(SimpleNamespace(get_max_tokens=lambda: 1000),
                        {'messages': [], 'model': 'test-model', 'base_url': 'https://model.example/v1'}, 'openai')
    meter.settle(usage(a), True)
    assert pg('SELECT state FROM qd_ai_meter_attempts')[0]['state'] == 'settled'
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('99.9')


def test_stream_usage_snapshots_are_not_summed(pg, monkeypatch):
    config = {**catalog.DEFAULT_CONFIG, 'revision': 1,
              'channels': [{'id': 'test', 'base_url': 'https://model.example/v1', 'enabled': True,
                           'models': [{'id': 'm', 'enabled': True, 'usage_verified': True,
                                       'max_input': 10000, 'max_output': 1000,
                                       'rates': dict(input='100', output='400', cache_read='10', cache_write='100')}]}]}
    monkeypatch.setattr(meter, 'runtime_catalog', lambda: config)
    class Model:
        def get_max_tokens(self): return 1000
        @meter.metered()
        def stream(self, messages, model, base_url):
            meter.capture_usage({'usage': {'prompt_tokens': 100, 'completion_tokens': 20}})
            yield 'hello'
            meter.capture_usage({'usage': {'prompt_tokens': 100, 'completion_tokens': 20}})
    with meter.billing_actor(1, 'test', 'stream'):
        assert list(Model().stream([], 'm', 'https://model.example/v1')) == ['hello']
    row = pg('SELECT * FROM qd_ai_meter_attempts')[0]
    assert row['charged'] == Decimal('.018')
    assert row['state'] == 'settled'
    assert row['usage']['total'] == 120


def test_unauthorized_user_cannot_read_another_wallet_statement(pg, monkeypatch):
    from app.services import ai_token_admin as admin
    monkeypatch.setattr(admin, 'get_db_connection', meter.get_db_connection)
    hold(uid=1)
    hold(uid=2)
    rows = admin.usage_statement(1)
    assert len(rows) == 1 and rows[0]['user_id'] == 1


def test_secret_encrypt_roundtrip_and_redaction(pg, monkeypatch):
    monkeypatch.setenv('CREDENTIAL_ENCRYPTION_KEY', 'isolated-test-encryption-key')
    data = catalog.load_catalog()
    data['channels'] = [{'id': 'key-test', 'provider': 'custom', 'base_url': 'https://model.example/v1',
                         'api_key': 'test-private-key', 'models': []}]
    public = catalog.save_catalog(data)
    assert 'test-private-key' not in str(public)
    stored = pg('SELECT config FROM qd_ai_meter_config')[0]['config']
    assert 'test-private-key' not in str(stored)
    assert catalog.channel_key(stored['channels'][0]) == 'test-private-key'
