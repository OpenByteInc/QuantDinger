"""Tenant-owned JSON checkpoints; serialize workers with a session advisory lock."""
import json
import time
from contextlib import contextmanager
from uuid import uuid4

from app.utils.db import get_db_connection

TERMINAL = {'completed', 'failed', 'attention', 'cancelled'}


def get(task_id, user_id):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT * FROM qd_copilot_research_tasks WHERE id=? AND user_id=?', (task_id, user_id))
        return cur.fetchone()


def recent(user_id):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT id, request, status, created_at, updated_at FROM qd_copilot_research_tasks '
                    'WHERE user_id=? ORDER BY created_at DESC LIMIT 30', (user_id,))
        return cur.fetchall()


def create(user_id, request_key, request):
    task_id = uuid4().hex
    state = {'phase': 'analyze', 'status': 'queued', 'events': [], 'deadline': time.time() + 3600,
             'request': request, 'user_id': user_id, 'task_id': task_id, 'version': 1}
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(?,0))', (f'copilot-create:{user_id}',))
        cur.execute('SELECT * FROM qd_copilot_research_tasks WHERE user_id=? AND request_key=?', (user_id, request_key))
        previous = cur.fetchone()
        if previous:
            if previous['request'] != request:
                raise ValueError('researchTask.conflict')
            return previous
        cur.execute("SELECT COUNT(*) AS n FROM qd_copilot_research_tasks WHERE user_id=? "
                    "AND status NOT IN ('completed','failed','attention','cancelled')", (user_id,))
        if cur.fetchone()['n'] >= 2:
            raise ValueError('researchTask.limit')
        if request.get('mode') == 'conversation':
            from app.services.copilot_agent.chat_bridge import attach
            state.update(phase='decide', observations=[], rounds=0)
            attach(cur, state)
        cur.execute('INSERT INTO qd_copilot_research_tasks(id,user_id,request_key,request,state) '
                    'VALUES (?,?,?,?::jsonb,?::jsonb) RETURNING *',
                    (task_id, user_id, request_key, json.dumps(request), json.dumps(state)))
        row = cur.fetchone()
        db.commit()
        return row


def save(state):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('UPDATE qd_copilot_research_tasks SET state=?::jsonb, status=?, updated_at=NOW() '
                    'WHERE id=? AND user_id=? AND NOT cancelled RETURNING id',
                    (json.dumps(state, ensure_ascii=False), state['status'], state['task_id'], state['user_id']))
        saved = bool(cur.fetchone())
        if saved and state['request'].get('mode') == 'conversation':
            from app.services.copilot_agent.chat_bridge import publish
            publish(cur, state)
        db.commit()
        return saved


def cancel(task_id, user_id):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("UPDATE qd_copilot_research_tasks SET cancelled=TRUE, status='cancelled', updated_at=NOW() "
                    "WHERE id=? AND user_id=? AND status NOT IN ('completed','failed','attention') RETURNING *",
                    (task_id, user_id))
        row = cur.fetchone()
        db.commit()
        return row or get(task_id, user_id)


def pending():
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT id,user_id FROM qd_copilot_research_tasks WHERE "
                    "status IN ('queued','running','waiting') OR "
                    "(status='approval' AND NOT cancelled AND "
                    "COALESCE((state->>'deadline')::double precision, 0) <= EXTRACT(EPOCH FROM NOW())) OR "
                    "(cancelled AND NOT (state @> '{\"cancel_cleaned\":true}'::jsonb)) "
                    "ORDER BY updated_at LIMIT 100")
        return cur.fetchall()


def cancel_cleaned(task_id, user_id):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("UPDATE qd_copilot_research_tasks SET state=state || '{\"cancel_cleaned\":true}'::jsonb "
                    'WHERE id=? AND user_id=? AND cancelled', (task_id, user_id))
        db.commit()


def _lock_task(cur, task_id, user_id):
    cur.execute('SELECT * FROM qd_copilot_research_tasks WHERE id=? AND user_id=? FOR UPDATE', (task_id, user_id))
    return cur.fetchone()


def _expire_if_due(cur, row):
    """Expire a pending proposal only while holding the same row lock as approve()."""
    if not row or row['cancelled'] or row['status'] != 'approval':
        return False
    state = row['state']
    if time.time() < state.get('deadline', 0):
        return False
    state.update(status='failed', error='researchTask.timeout')
    cur.execute("UPDATE qd_copilot_research_tasks SET state=?::jsonb, status='failed', updated_at=NOW() WHERE id=?",
                (json.dumps(state, ensure_ascii=False), row['id']))
    if state['request'].get('mode') == 'conversation':
        from app.services.copilot_agent.chat_bridge import publish
        publish(cur, state)
    return True


def expire_approval(task_id, user_id):
    # The worker's earlier snapshot may predate an approval or cancellation.
    with get_db_connection() as db:
        cur = db.cursor()
        _expire_if_due(cur, _lock_task(cur, task_id, user_id))
        db.commit()


def approve(task_id, user_id, approval_token):
    with get_db_connection() as db:
        cur = db.cursor()
        row = _lock_task(cur, task_id, user_id)
        if not row or row['cancelled']:
            raise ValueError('researchTask.notFound')
        if not isinstance(approval_token, str) or not approval_token or approval_token != row['state'].get('approval_token'):
            raise ValueError('researchTask.conflict')
        state = row['state']
        if row['status'] == 'failed' and state.get('error') == 'researchTask.timeout':
            raise ValueError('researchTask.conflict')
        if row['status'] != 'approval':
            return row
        expired = _expire_if_due(cur, row)
        if not expired:
            if state['request'].get('mode') != 'conversation' or state['call']['tool'] != 'backtest.experiment':
                raise ValueError('researchTask.invalid')
            state.update(approved_call=state['call'], status='running', deadline=time.time() + 3600)
            cur.execute("UPDATE qd_copilot_research_tasks SET state=?::jsonb, status='running', updated_at=NOW() WHERE id=? RETURNING *",
                        (json.dumps(state, ensure_ascii=False), task_id))
            row = cur.fetchone()
        db.commit()
    if expired:
        raise ValueError('researchTask.conflict')
    return row


@contextmanager
def worker_lock(task_id):
    with get_db_connection() as db:
        cur = db.cursor()
        key = 'copilot-task:' + task_id
        cur.execute('SELECT pg_try_advisory_lock(hashtextextended(?,0)) AS acquired', (key,))
        acquired = cur.fetchone()['acquired']
        db.commit()
        try:
            yield acquired
        finally:
            if acquired:
                cur.execute('SELECT pg_advisory_unlock(hashtextextended(?,0))', (key,))
                db.commit()


def meter_ordinal(user_id, task_id):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT COALESCE(MAX(a.ordinal),0) AS ordinal FROM qd_ai_meter_attempts a '
                    'JOIN qd_ai_meter_runs r ON r.id=a.run_id WHERE r.user_id=? AND r.request_key=?',
                    (user_id, 'copilot:' + task_id))
        return int(cur.fetchone()['ordinal'])


def usage(user_id, task_id):
    from app.services.ai_token_pricing import money, RATE_KEYS
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT a.id,a.usage,a.charged,a.state FROM qd_ai_meter_attempts a '
                    'JOIN qd_ai_meter_runs r ON r.id=a.run_id WHERE r.user_id=? AND r.request_key=? '
                    'ORDER BY a.ordinal', (user_id, 'copilot:' + task_id))
        records = cur.fetchall()
    if not records:
        return None
    known = [r['usage'] for r in records if r.get('usage')]
    complete = len(known) == len(records)
    total = sum(u.get('total', 0) for u in known)
    return {'total_tokens': total if complete else None, 'known_tokens': total,
            **{key + '_tokens': sum(u.get(key, 0) for u in known) for key in RATE_KEYS},
            'charged_credits': str(sum((money(r['charged']) for r in records), money(0))),
            'calls': len(records), 'pending': any(r['state'] in {'running', 'unknown'} for r in records),
            'usage_complete': complete, 'attempt_ids': [str(r['id']) for r in records]}
