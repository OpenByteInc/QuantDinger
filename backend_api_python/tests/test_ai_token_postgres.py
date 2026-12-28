"""Opt-in real PostgreSQL checks; all writes stay in a random test schema."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from app.services import ai_token_meter as meter, ai_token_catalog as catalog, ai_token_admin as statements
from app.services import ai_credit_statement as credit_statements
from app.services import ai_copilot_store as copilot_store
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


TEST_RATES = dict(input='100', output='400', cache_read='10', cache_write='100')


def start(key='one', ordinal=1, uid=1, budget='50', rates=None, *, feature='test', routing_attempt_ids=()):
    who = {'user_id': uid, 'key': key, 'feature': feature, 'ordinal': ordinal,
           'routing_attempt_ids': routing_attempt_ids}
    return meter.start_attempt(who, budget, 'test-channel', 'test-model', {'rates': rates or TEST_RATES})


def hold(key='one', ordinal=1, amount='10', uid=1, rates=None):
    # Seed a pre-upgrade reservation to exercise settlement of old ledger rows.
    with meter.get_db_connection() as db:
        cur = db.cursor()
        cur.execute('''INSERT INTO qd_ai_meter_runs(id,user_id,request_key,feature,mode,budget,held)
                       VALUES (?, ?, ?, 'test', 'enforced', 50, ?)
                       ON CONFLICT (user_id,request_key) DO UPDATE SET held=qd_ai_meter_runs.held+EXCLUDED.held
                       RETURNING id''', (str(uuid4()), uid, key, amount))
        run_id = cur.fetchone()['id']
        attempt_id = str(uuid4())
        snapshot = {'rates': rates or TEST_RATES}
        cur.execute('''INSERT INTO qd_ai_meter_attempts(id,run_id,ordinal,channel,model,price_snapshot,reserved)
                       VALUES (?, ?, ?, 'test-channel', 'test-model', ?::jsonb, ?)''',
                    (attempt_id, run_id, ordinal, json.dumps(snapshot), amount))
        if Decimal(amount):
            cur.execute('UPDATE qd_users SET credits=credits-? WHERE id=? RETURNING credits', (amount, uid))
            meter.ledger(cur, uid, 'ai_hold', -Decimal(amount), cur.fetchone()['credits'], attempt_id, 'AI token reservation')
        db.commit()
    return {'id': attempt_id, 'snapshot': snapshot, 'usage': None}


def test_concurrent_first_copilot_sessions_initialize_schema_once(pg):
    ready = Barrier(4, timeout=10)

    def create_session(index):
        with meter.get_db_connection() as db:
            cur = db.cursor()
            ready.wait()
            copilot_store.ensure_tables(cur)
            session_id = copilot_store.create_session(cur, 1, f'Test {index}', {})
            db.commit()
            return session_id

    with ThreadPoolExecutor(max_workers=4) as pool:
        sessions = list(pool.map(create_session, range(4)))
    assert len(set(sessions)) == 4
    assert pg('SELECT count(*) AS sessions FROM qd_ai_copilot_sessions')[0]['sessions'] == 4


def usage(attempt, count=1000):
    attempt['usage'] = dict(input=count, output=0, cache_read=0, cache_write=0)
    return attempt


def test_admin_spending_excludes_holds_and_adjustments_before_pagination(pg):
    paid = hold(key='paid')
    assert meter.settle(usage(paid), True)
    hold(key='pending')
    pg("""INSERT INTO qd_credits_log (user_id, action, amount, feature, created_at)
          VALUES (1,'admin_adjust',-10,NULL,NOW()), (1,'refund',3,'backtest',NOW()),
                 (1,'consume',-3,'backtest',NOW()), (2,'consume',-7,'backtest',NOW()),
                 (1,'credits_topup',30,NULL,NOW()), (1,'consume',0,'backtest',NOW())""")
    pages = [credit_statements.credit_statement(1, page, 1, spending_only=True) for page in (1, 2)]
    assert all(p['total'] == 2 for p in pages)
    assert {(p['items'][0]['action'], p['items'][0]['amount'], p['items'][0]['feature']) for p in pages} == {
        ('ai_charge', '-0.100000', 'test'), ('consume', '-3.000000', 'backtest')}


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
        start()
    assert len(pg('SELECT * FROM qd_ai_meter_attempts')) == 1


@pytest.mark.parametrize('start_call', [hold, start])
def test_unknown_usage_recovery_and_late_completion(pg, start_call):
    a = start_call()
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
        try: return start()['id']
        except MeteringError: return None
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(8)))
    assert sum(bool(r) for r in results) == 1
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('100')


def test_recovery_rechecks_freshness_under_lock(pg):
    a = hold()
    assert meter.settle(a, False, release_unknown=True) is False
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('90')
    assert pg('SELECT state FROM qd_ai_meter_attempts')[0]['state'] == 'running'


def test_parallel_settlement_never_overdraws_wallet(pg):
    attempts = [start(key=str(i), budget='1000') for i in range(4)]
    ready = Barrier(4, timeout=10)

    def finish(attempt):
        ready.wait()
        return meter.settle(usage(attempt, 800000), True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(finish, attempts))
    charges = pg('SELECT charged FROM qd_ai_meter_attempts ORDER BY charged DESC')
    assert [row['charged'] for row in charges] == [80, 20, 0, 0]
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == 0
    assert pg('SELECT SUM(amount) AS total FROM qd_credits_log')[0]['total'] == -100


def test_small_balance_can_start_and_only_pays_available_credits(pg, monkeypatch):
    pg('UPDATE qd_users SET credits=150 WHERE id=1')
    base_url = 'https://relay.example/v1'
    rates = {**TEST_RATES, 'output': '20000'}
    monkeypatch.setattr(meter, 'runtime_catalog', lambda: {
        'revision': 1, 'run_budget': 1000, 'max_attempts': 20,
        'channels': [{'id': 'test-channel', 'base_url': base_url, 'enabled': True, 'models': [{
            'id': 'test-model', 'enabled': True, 'usage_verified': True, 'rates': rates,
            'max_input': 271999, 'max_output': 131072,
        }]}],
    })
    with meter.billing_actor(1, 'test'):
        a = meter.begin(SimpleNamespace(get_max_tokens=lambda: 131072), {
            'base_url': base_url, 'model': 'test-model', 'messages': [{'role': 'user', 'content': 'Hello'}],
        }, 'openai')
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == 150
    assert not pg('SELECT * FROM qd_credits_log')
    a['usage'] = dict(input=0, output=9000, cache_read=0, cache_write=0)
    assert meter.settle(a, True)
    assert meter.settle(a, True) is False
    assert pg('SELECT reserved,quoted,charged FROM qd_ai_meter_attempts') == [
        {'reserved': 0, 'quoted': 180, 'charged': 150},
    ]
    [entry] = credit_statements.credit_statement(1)['items']
    assert entry['action'] == 'ai_charge'
    assert entry['amount'] == '-150.000000' and entry['balance_after'] == '0.000000'
    [spent] = credit_statements.credit_statement(1, spending_only=True)['items']
    assert spent['amount'] == entry['amount'] and spent['feature'] == 'test'
    with pytest.raises(MeteringError, match='insufficient_credits'):
        start(key='next-task', budget='1000')
    assert start(key='free-task', budget='1000', rates=dict.fromkeys(TEST_RATES, '0'))['id']


def test_postpaid_attempt_leaves_room_for_existing_hold_on_same_task(pg):
    old = hold()
    new = start(ordinal=2)
    assert meter.settle(usage(new, 500_000), True)
    assert meter.settle(usage(old, 110_000), True)
    assert pg('SELECT spent,held FROM qd_ai_meter_runs')[0] == {'spent': 50, 'held': 0}
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == 50


def test_agent_gets_one_free_final_call_only_when_its_own_debit_exhausts_balance(pg):
    active = start(key='active', feature='copilot_research', budget='1000')
    other = start(key='other', feature='copilot_research', budget='1000')
    assert meter.settle(usage(other), True)
    assert meter.settle(usage(active, 1_100_000), True)
    with pytest.raises(MeteringError, match='insufficient_credits'):
        start(key='active', ordinal=2, feature='copilot_research')
    with meter.agent_wrap_up():
        for key, feature in [('other', 'copilot_research'), ('new', 'copilot_research'), ('chat', 'chat')]:
            with pytest.raises(MeteringError, match='insufficient_credits'):
                start(key=key, ordinal=2, feature=feature)
        final = meter.start_attempt({'user_id': 1, 'key': 'active', 'feature': 'copilot_research',
                                     'ordinal': 2, 'routing_attempt_ids': ()}, '1000', 'test-channel',
                                    'test-model', {'rates': TEST_RATES, 'max_output': 7312})
        assert final['snapshot']['agent_wrap_up'] is True
        assert final['snapshot']['max_output'] == 7312
        with pytest.raises(MeteringError, match='insufficient_credits'):
            start(key='active', ordinal=3, feature='copilot_research')
    pg('UPDATE qd_users SET credits=50 WHERE id=1')
    assert meter.settle(usage(final, 20_000), True)
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == 50
    assert pg('SELECT quoted,charged FROM qd_ai_meter_attempts WHERE id=?', (final['id'],)) == [
        {'quoted': 2, 'charged': 0},
    ]
    assert not pg('SELECT id FROM qd_credits_log WHERE reference_id=?', (final['id'],))


def test_concurrent_replay_of_a_routing_receipt_grants_only_one_agent_final_call(pg):
    routing = start(key='routing', budget='1000')
    assert meter.settle(usage(routing, 1_100_000), True)
    ready = Barrier(2, timeout=10)

    def attempt(key):
        ready.wait()
        with meter.agent_wrap_up():
            try:
                return start(key=key, feature='copilot_research', routing_attempt_ids=(routing['id'],))
            except MeteringError as exc:
                assert str(exc) == 'insufficient_credits'

    with ThreadPoolExecutor(max_workers=2) as pool:
        allowed = [item for item in pool.map(attempt, ('first', 'replay')) if item]
    assert len(allowed) == 1
    assert allowed[0]['snapshot']['agent_wrap_up'] is True


def test_settlement_caps_task_and_blocks_further_calls_after_exhaustion(pg):
    pg('UPDATE qd_users SET credits=2000 WHERE id=1')
    a = start(budget='1000')
    assert meter.settle(usage(a, 11_000_000), True)
    assert pg('SELECT budget,spent FROM qd_ai_meter_runs')[0] == {'budget': 1000, 'spent': 1000}
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == 1000
    with pytest.raises(MeteringError, match='budget') as error:
        start(ordinal=2, budget='1000')
    assert error.value.details == {'remaining_credits': '0.000000'}
    assert start(key='new-task', budget='1000')['id']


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
    pg('''INSERT INTO qd_ai_meter_runs (id,user_id,request_key,feature,mode,budget)
          VALUES (?, 1, 'old-shadow', 'test', 'shadow', 50)''', (str(uuid4()),))
    with pytest.raises(MeteringError, match='meter_mode_changed_for_request'):
        start(key='old-shadow')
    assert not pg('SELECT * FROM qd_ai_meter_attempts')
    a = start()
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


def test_catalog_save_returns_its_own_revision_and_snapshot(pg, monkeypatch):
    config = catalog.load_catalog()
    config['markup'] = '2'
    newer_config = {**config, 'revision': config['revision'] + 2, 'markup': '3'}
    monkeypatch.setattr(catalog, 'load_catalog', lambda: newer_config)
    saved = catalog.save_catalog(config)
    assert saved['revision'] == config['revision'] + 1
    assert saved['markup'] == '2'
    [row] = pg('SELECT revision, config FROM qd_ai_meter_config')
    assert row['revision'] == saved['revision']
    assert row['config']['markup'] == saved['markup']


def test_optional_cache_roundtrip_and_runtime_settlement(pg, monkeypatch):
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
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == 100
    meter.settle(usage(a), True)
    assert pg('SELECT state FROM qd_ai_meter_attempts')[0]['state'] == 'settled'
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == Decimal('99.9')


def test_invalid_research_output_keeps_usage_without_debit(pg, monkeypatch):
    from app.services.copilot_agent.conversation_graph import parse_decision, review_text

    class Model:
        @meter.metered()
        def call(self, response):
            meter.capture_usage({'usage': {'prompt_tokens': 100, 'completion_tokens': 20}})
            return response

    attempts = []
    def begin(*args):
        attempt = start(key='invalid-review', ordinal=len(attempts) + 1)
        attempts.append(attempt)
        return attempt

    monkeypatch.setattr(meter, 'begin', begin)
    for validate, invalid in [(parse_decision, '{"call":'), (review_text, ' '),
                              (review_text, '{"call":{"tool":"strategy.list","arguments":{}}}')]:
        with meter.validate_output(validate), pytest.raises(ValueError, match='invalid_model_response'):
            Model().call(invalid)
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] == 100
    rows = pg('SELECT state,charged,usage FROM qd_ai_meter_attempts')
    assert len(rows) == 3
    assert all(r['state'] == 'failed' and r['charged'] == 0 and r['usage']['total'] == 120 for r in rows)
    assert Model().call('ordinary reply') == 'ordinary reply'
    assert pg('SELECT credits FROM qd_users WHERE id=1')[0]['credits'] < 100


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


def test_switch_to_local_model_does_not_reuse_provider_secret(pg, monkeypatch):
    monkeypatch.setattr('app.services.local_models.in_container', lambda: True)
    monkeypatch.setenv('CREDENTIAL_ENCRYPTION_KEY', 'isolated-test-encryption-key')
    data = catalog.load_catalog()
    data['channels'] = [{'id': 'test', 'provider': 'custom', 'base_url': 'https://example.test/v1',
                         'api_key': 'fixture', 'models': []}]
    saved = catalog.save_catalog(data)
    assert saved['channels'][0]['has_key']
    model = {'id': 'team/fixture:4b', 'enabled': True, 'usage_verified': True,
             'rates': {'input': '0', 'output': '0'}, 'max_input': 3072, 'max_output': 1024}
    saved['channels'][0].update(provider='ollama', base_url='http://host.docker.internal:11434/v1',
                                enabled=True, default_model=model['id'], models=[model])
    saved['selected_channel'] = 'test'
    published = catalog.save_catalog(saved)
    assert not published['channels'][0]['has_key']
    selected = catalog.selected_channel()
    assert selected['default_model'] == model['id']
    assert 'encrypted_key' not in selected and catalog.channel_key(selected) == ''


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
