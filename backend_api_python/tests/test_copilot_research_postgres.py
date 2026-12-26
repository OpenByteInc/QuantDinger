"""Real checkpoint/idempotency tests confined to a disposable PostgreSQL schema."""
import os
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
