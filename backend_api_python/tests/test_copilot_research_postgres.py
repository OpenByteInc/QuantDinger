"""Real checkpoint/idempotency tests confined to a disposable PostgreSQL schema."""
import json
import os
import time
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import Mock

import pytest
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from app.utils.db_postgres import PostgresCursor
from app.services.copilot_agent import store, service, skills


@pytest.fixture
def database(monkeypatch):
    dsn = os.getenv('QD_TEST_POSTGRES_DSN')
    if not dsn:
        pytest.skip('QD_TEST_POSTGRES_DSN required')
    schema = 'qd_copilot_test_' + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(sql.SQL('CREATE SCHEMA {}').format(sql.Identifier(schema)))

    @contextmanager
    def connect():
        native = psycopg2.connect(dsn)
        try:
            with native.cursor() as cur:
                cur.execute(sql.SQL('SET search_path TO {}').format(sql.Identifier(schema)))
            yield SimpleNamespace(cursor=lambda: PostgresCursor(native.cursor(cursor_factory=RealDictCursor)), commit=native.commit)
        finally:
            native.close()

    try:
        with connect() as db:
            cur = db.cursor()
            cur.execute('CREATE TABLE qd_users (id INTEGER PRIMARY KEY)')
            cur.execute('INSERT INTO qd_users VALUES(1),(2)')
            migration = (Path(__file__).parents[1] / 'migrations/20261206_copilot_agent.sql').read_text()
            cur.execute(migration)
            cur.execute(migration)
            db.commit()
        monkeypatch.setattr(store, 'get_db_connection', connect)
        monkeypatch.setattr(store, 'usage', lambda *args: None)
        monkeypatch.setattr(store, 'meter_ordinal', lambda *args: 0)
        yield connect
    finally:
        assert schema.startswith('qd_copilot_test_') and len(schema) == 48
        with admin.cursor() as cur:
            cur.execute(sql.SQL('DROP SCHEMA {} CASCADE').format(sql.Identifier(schema)))
        admin.close()


def test_idempotency_concurrency_tenant_and_conflict(database):
    request = {'run_id': 118}
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda _: store.create(1, 'same-request', request), range(4)))
    assert len({row['id'] for row in rows}) == 1
    task_id = rows[0]['id']
    assert store.get(task_id, 2) is None
    assert store.cancel(task_id, 2) is None
    assert store.recent(2) == []
    assert store.create(2, 'same-request', request)['id'] != task_id
    with pytest.raises(ValueError, match='conflict'):
        store.create(1, 'same-request', {'run_id': 119})
    with store.worker_lock(task_id) as first:
        assert first
        with store.worker_lock(task_id) as second:
            assert not second
    with store.worker_lock(task_id) as third:
        assert third


def test_cancellation_wins_over_late_checkpoint(database):
    row = store.create(1, 'cancel-request', {'run_id': 118})
    state = row['state']
    store.cancel(row['id'], 1)
    state.update(status='completed')
    assert not store.save(state)
    assert store.get(row['id'], 1)['status'] == 'cancelled'
    assert any(item['id'] == row['id'] for item in store.pending())
    store.cancel_cleaned(row['id'], 1)
    assert not any(item['id'] == row['id'] for item in store.pending())


def test_conversation_worker_resumes_and_returns_result_to_same_message(database, monkeypatch):
    from app.services.ai_copilot_store import ensure_tables, create_session
    from app.services.copilot_agent import conversation_graph, conversation_tools
    with database() as db:
        cur = db.cursor()
        ensure_tables(cur)
        sid = create_session(cur, 1, 'worker conversation', {})
        cur.execute('CREATE TABLE qd_script_sources (id INTEGER, user_id INTEGER, name TEXT, asset_type TEXT, status TEXT, template_key TEXT)')
        cur.execute("""INSERT INTO qd_script_sources VALUES
                    (1,1,'Trend','script','draft',NULL),(2,2,'Secret','script','draft',NULL),
                    (3,1,'Managed','script','ready','ai_investment')""")
        db.commit()
    monkeypatch.setattr(conversation_tools, 'get_db_connection', database)
    monkeypatch.setattr(service, 'model_context', lambda *args: nullcontext())
    monkeypatch.setattr(service, 'dispatch', Mock())
    decisions = iter([
        {'call': {'tool': 'strategy.list', 'arguments': {}}},
        {'call': {'tool': 'backtest.experiment', 'arguments': {'run_id': 118, 'report_id': 3, 'proposal_id': 'p'}}},
        {'answer': 'Measured comparison returned to this conversation.'},
    ])
    planner = Mock(side_effect=lambda state: next(decisions))
    monkeypatch.setattr(conversation_graph, 'decide', planner)
    monkeypatch.setattr(conversation_tools.ConversationTools, 'proposal', lambda *args: {'id': 'p', 'changes': {'atr_multiplier': 2}})
    monkeypatch.setattr(conversation_tools.backtest_research, 'find_experiment', lambda *args: {})
    submit = Mock(return_value={'jobId': 'fixture-job'})
    monkeypatch.setattr(conversation_tools.backtest_research, 'submit_experiment', submit)
    monkeypatch.setattr(conversation_tools.ConversationTools, 'poll', lambda *args: {
        'status': 'succeeded', 'result': {'kind': 'backtest_research', 'originalRunId': 118, 'sourceId': 197}})
    row = store.create(1, 'conversation-resume', {'mode': 'conversation', 'session_id': sid,
        'language': 'en-US', 'goal': 'test', 'model': 'fixture', 'channel_id': 'fixture', 'budget': '20'})
    for _ in range(4):
        service.advance(row['id'], 1)
    paused = store.get(row['id'], 1)
    assert paused['status'] == 'approval'
    assert planner.call_count == 2
    submit.assert_not_called()
    assert [r['name'] for r in paused['state']['observations'][0]['result']['items']] == ['Trend']
    store.approve(row['id'], 1, paused['state']['approval_token'])
    for _ in range(5):
        service.advance(row['id'], 1)
    completed = store.get(row['id'], 1)
    assert completed['status'] == 'completed' and planner.call_count == 3
    submit.assert_called_once_with(1, 118, 0, 3, 'p')
    with database() as db:
        cur = db.cursor()
        cur.execute('SELECT id,content FROM qd_ai_copilot_messages WHERE session_id=?', (sid,))
        messages = cur.fetchall()
    assert len(messages) == 1
    assert messages[0]['id'] == row['state']['assistant_message_id']
    assert messages[0]['content'] == completed['state']['answer']


def test_worker_steps_resume_from_database_without_duplicate_calls(database, monkeypatch):
    fixture_skills = Mock()
    fixture_skills.analyze.return_value = {'history_id': 3, 'history_saved': True,
        'conversation': [{'role': 'assistant', 'status': 'ok', 'content': 'fixture', 'experiments': [{'id': 'proposal'}]}]}
    fixture_skills.submit.return_value = 'job-fixture'
    fixture_skills.poll.return_value = {'status': 'succeeded', 'result': {'kind': 'backtest_research', 'originalRunId': 118, 'sourceId': 197}}
    monkeypatch.setattr(skills, 'ResearchSkills', lambda: fixture_skills)
    monkeypatch.setattr(service, 'model_context', lambda *args: nullcontext())
    dispatch = Mock()
    monkeypatch.setattr(service, 'dispatch', dispatch)
    row = store.create(1, 'resume-request', {'run_id': 118, 'model': 'fixture', 'channel_id': 'fixture', 'budget': '20', 'validate': True})
    for _ in range(7):
        service.advance(row['id'], 1)
    assert store.get(row['id'], 1)['status'] == 'completed'
    assert fixture_skills.analyze.call_count == 2
    fixture_skills.submit.assert_called_once()
    fixture_skills.poll.assert_called_once()
    assert dispatch.call_count == 3


def test_active_task_limit(database):
    store.create(1, 'request-one', {})
    store.create(1, 'request-two', {})
    with pytest.raises(ValueError, match='limit'):
        store.create(1, 'request-three', {})


def test_conversation_message_checkpoint_and_exact_approval(database):
    from app.services.ai_copilot_store import ensure_tables, create_session
    with database() as db:
        cur = db.cursor()
        ensure_tables(cur)
        sid = create_session(cur, 1, 'test conversation', {})
        db.commit()
    request = {'mode': 'conversation', 'session_id': sid, 'language': 'en-US', 'goal': 'test'}
    row = store.create(1, 'conversation-one', request)
    assert store.create(1, 'conversation-one', request)['id'] == row['id']
    state = row['state']
    assert state['phase'] == 'decide'
    state.update(status='approval', phase='tool', answer='Test ATR 2?', approval_token='specific-plan',
                 call={'tool': 'backtest.experiment', 'arguments': {'run_id': 118, 'report_id': 2, 'proposal_id': 'p1'}})
    store.save(state)
    with database() as db:
        cur = db.cursor()
        cur.execute('SELECT content,actions_json FROM qd_ai_copilot_messages WHERE session_id=?', (sid,))
        messages = cur.fetchall()
    assert len(messages) == 1
    assert messages[0]['content'] == 'Test ATR 2?'
    with pytest.raises(ValueError):
        store.approve(row['id'], 2, 'specific-plan')
    with pytest.raises(ValueError, match='conflict'):
        store.approve(row['id'], 1, 'stale-plan')
    approved = store.approve(row['id'], 1, 'specific-plan')
    assert approved['state']['approved_call'] == state['call']
    assert store.approve(row['id'], 1, 'specific-plan')['state'] == approved['state']
    store.cancel(row['id'], 1)
    with pytest.raises(ValueError):
        store.approve(row['id'], 1, 'specific-plan')
    state.update(status='completed', answer='late success')
    assert not store.save(state)

def _chat_session(database, user_id=1, title='expiry conversation'):
    from app.services.ai_copilot_store import ensure_tables, create_session
    with database() as db:
        cur = db.cursor()
        ensure_tables(cur)
        sid = create_session(cur, user_id, title, {})
        db.commit()
    return sid


def _paused_approval(database, key, sid, *, user_id=1, token='plan-token', period=30, offset=3600):
    call = {'tool': 'backtest.experiment',
            'arguments': {'run_id': 118, 'report_id': 3, 'proposal_id': f'p-{period}'}}
    request = {'mode': 'conversation', 'session_id': sid, 'language': 'en-US',
               'goal': f'Test period {period}', 'model': 'fixture', 'channel_id': 'fixture', 'budget': '20'}
    row = store.create(user_id, key, request)
    state = row['state']
    state.update(status='approval', phase='tool', answer=f'Test period {period}?', call=call,
                 approved_call=None, approval_token=token, rounds=1, deadline=time.time() + offset)
    store.save(state)
    return row['id'], call


def _use_chat_entry(database, monkeypatch):
    from app.services.copilot_agent import chat_bridge
    from app.services import ai_token_meter
    monkeypatch.setenv('CELERY_TASKS_ENABLED', 'true')
    monkeypatch.setattr(chat_bridge, 'resolve', lambda model, reasoning=None: {
        'model': 'fixture', 'channel': {'id': 'fixture'}})
    monkeypatch.setattr(ai_token_meter, 'current_receipt', lambda: {})
    monkeypatch.setattr(service, 'dispatch', Mock())
    monkeypatch.setattr(chat_bridge, 'get_db_connection', database)


def test_expired_approval_rejected_and_chat_slot_released(database, monkeypatch):
    from app.services.copilot_agent.chat_bridge import start as chat_start
    sid = _chat_session(database)
    _use_chat_entry(database, monkeypatch)
    t1, _ = _paused_approval(database, 'chat-turn-101', sid, token='tok-one', period=30, offset=-10)
    t2, _ = _paused_approval(database, 'chat-turn-102', sid, token='tok-two', period=60, offset=-10)

    with pytest.raises(ValueError, match='conflict'):
        store.approve(t1, 1, 'tok-one')
    expired_one = store.get(t1, 1)
    assert expired_one['status'] == 'failed'
    assert expired_one['state']['error'] == 'researchTask.timeout'

    with pytest.raises(ValueError, match='conflict'):
        store.approve(t2, 1, 'tok-two')
    assert store.get(t2, 1)['status'] == 'failed'

    started = chat_start(1, sid, 103, 'Compare period 15 instead', 'en-US')
    assert started['actions'][0]['type'] == 'agent_task'
    assert store.get(t1, 1)['status'] == 'failed' and store.get(t2, 1)['status'] == 'failed'
def test_abandoned_expired_approvals_do_not_block_new_sessions(database, monkeypatch):
    _use_chat_entry(database, monkeypatch)
    from app.services.copilot_agent.chat_bridge import start as chat_start
    from app.tasks.copilot_agent import recover_research
    sid_old = _chat_session(database, 1, 'old session')
    sid_new = _chat_session(database, 1, 'new session')
    t1, _ = _paused_approval(database, 'chat-turn-201', sid_old, token='tok-a', period=30, offset=-3600)
    t2, _ = _paused_approval(database, 'chat-turn-202', sid_old, token='tok-b', period=60, offset=-3600)

    # Beat recovery drives expired approvals through real worker ticks.
    monkeypatch.setattr(service, 'dispatch', lambda task_id, user_id: service.advance(task_id, user_id))
    recover_research.run()

    for task_id in (t1, t2):
        row = store.get(task_id, 1)
        assert row['status'] == 'failed' and row['state']['error'] == 'researchTask.timeout'

    # A brand-new chat session for the same user is no longer blocked by old proposals.
    result = chat_start(1, sid_new, 203, 'Try a 20-day period on my saved strategy', 'en-US')
    assert result['session_id'] == sid_new


def test_two_unexpired_approvals_still_enforce_two_active_limit(database, monkeypatch):
    _use_chat_entry(database, monkeypatch)
    from app.services.copilot_agent.chat_bridge import start as chat_start
    sid = _chat_session(database)
    _paused_approval(database, 'chat-turn-limit-1', sid, token='tok-l1', period=30, offset=1800)
    _paused_approval(database, 'chat-turn-limit-2', sid, token='tok-l2', period=60, offset=1800)
    with pytest.raises(ValueError, match='researchTask.limit'):
        chat_start(1, sid, 500, 'Third concurrent proposal', 'en-US')


def test_unexpired_pending_approval_survives_followup_and_binds_exact_proposal(database, monkeypatch):
    _use_chat_entry(database, monkeypatch)
    from app.services.copilot_agent.chat_bridge import start as chat_start
    sid = _chat_session(database)
    t1, call1 = _paused_approval(database, 'chat-turn-301', sid, token='tok-exact', period=30, offset=1800)

    # Ordinary follow-up / new proposal in the same session does NOT invalidate the first card.
    chat_start(1, sid, 302, 'Also compare period 20 with 30', 'en-US')
    assert store.get(t1, 1)['status'] == 'approval'
    assert t1 not in {r['id'] for r in store.pending()}

    with pytest.raises(ValueError, match='conflict'):
        store.approve(t1, 1, 'tok-wrong')
    approved = store.approve(t1, 1, 'tok-exact')
    assert approved['status'] == 'running' and approved['state']['approved_call'] == call1
    again = store.approve(t1, 1, 'tok-exact')
    assert again['state'] == approved['state']


def test_expired_approval_worker_tick_uses_no_model_or_experiment_and_updates_card(database, monkeypatch):
    from app.services.copilot_agent import conversation_graph, conversation_tools
    sid = _chat_session(database)
    tid, call = _paused_approval(database, 'chat-turn-401', sid, token='tok-exp', period=45, offset=-5)
    planner = Mock()
    monkeypatch.setattr(conversation_graph, 'decide', planner)
    submit = Mock()
    monkeypatch.setattr(conversation_tools.backtest_research, 'submit_experiment', submit)
    find_exp = Mock(return_value={'jobId': 'should-not-exist'})
    monkeypatch.setattr(conversation_tools.backtest_research, 'find_experiment', find_exp)
    dispatch = Mock()
    monkeypatch.setattr(service, 'dispatch', dispatch)

    service.advance(tid, 1)
    row = store.get(tid, 1)
    assert row['status'] == 'failed' and row['state']['error'] == 'researchTask.timeout'
    planner.assert_not_called()
    submit.assert_not_called()
    find_exp.assert_not_called()
    dispatch.assert_not_called()

    with database() as db:
        cur = db.cursor()
        cur.execute('SELECT actions_json FROM qd_ai_copilot_messages WHERE session_id=?', (sid,))
        rows = cur.fetchall()
        assert len(rows) == 1
        actions = json.loads(rows[0]['actions_json']) if isinstance(rows[0]['actions_json'], str) else rows[0]['actions_json']
        assert actions[0]['payload']['task_id'] == tid


def test_recovery_does_not_overwrite_approval_committed_after_worker_read(database, monkeypatch):
    tid, call = _paused_approval(database, 'deadline-race', _chat_session(database), offset=-5)
    deadline = store.get(tid, 1)['state']['deadline']
    monkeypatch.setattr(service, 'dispatch', Mock())

    # Keep the real approval transaction open across the deadline, without sleeping.
    with database() as tx:
        with monkeypatch.context() as before:
            before.setattr(store, 'time', SimpleNamespace(time=lambda: deadline - 1))
            before.setattr(store, 'get_db_connection', lambda: nullcontext(tx))
            before.setattr(tx, 'commit', lambda: None)
            approved = store.approve(tid, 1, 'plan-token')

        # Recovery reads on a separate connection before the approval commits.
        read = store.get

        def read_then_commit(task_id, user_id):
            snapshot = read(task_id, user_id)
            assert snapshot['status'] == 'approval'
            tx.commit()
            monkeypatch.setattr(store, 'get', read)
            return snapshot

        monkeypatch.setattr(store, 'get', read_then_commit)
        service.advance(tid, 1)

    current = store.get(tid, 1)
    assert current['status'] == 'running'
    assert current['state'] == approved['state']
    assert current['state']['approved_call'] == call
    assert current['state']['deadline'] > deadline


@pytest.mark.parametrize('background', [False, True], ids=['retry', 'after-recovery'])
def test_expired_approval_never_dispatches(database, monkeypatch, background):
    from flask import Flask
    from flask_smorest import Api
    from app.routes import copilot_research
    from app.utils import auth

    tid, _ = _paused_approval(database, 'expired-click', _chat_session(database), offset=-5)
    app = Flask(__name__)
    app.config.update(API_TITLE='test', API_VERSION='1', OPENAPI_VERSION='3.0.3')
    Api(app).register_blueprint(copilot_research.blp, url_prefix='/api/ai')
    monkeypatch.setattr(auth, 'verify_token', lambda _: {
        'user_id': 1, '_verified_user_role': 'user', '_verified_username': 'test'})
    dispatch = Mock()
    monkeypatch.setattr(service, 'dispatch', dispatch)
    if background:
        service.advance(tid, 1)

    client = app.test_client()
    for _ in range(1 if background else 2):
        response = client.post(f'/api/ai/research-tasks/{tid}/approve',
                               json={'approval_token': 'plan-token'}, headers={'Authorization': 'Bearer fixture'})
        dispatch.assert_not_called()
        assert response.status_code == 404
        assert response.get_json()['msg'] == 'researchTask.conflict'
    row = store.get(tid, 1)
    assert row['status'] == 'failed'
    assert row['state']['error'] == 'researchTask.timeout'
