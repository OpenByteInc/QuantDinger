"""Persist agent execution as an assistant message in the original conversation."""
from app.services.ai_copilot_store import insert_message, json_dumps, load_recent_messages, get_session
from app.services.copilot_agent import store
from app.services.copilot_agent.model_context import resolve
from app.utils.db import get_db_connection
from app.services.copilot_agent.presentation import present_answer


PENDING = {'zh-CN': '正在查看相关策略与回测记录。', 'zh-TW': '正在查看相關策略與回測記錄。',
           'en-US': 'Checking the relevant strategies and backtest records.'}


def pending_message(req):
    if req.get('portfolio_review_scope'):
        from app.services.asset_overview.notification_locales import REVIEW
        return REVIEW.get(req['language'], REVIEW['en-US'])[0]
    return PENDING.get(req['language'], PENDING['en-US'])


def action(task_id):
    return {'type': 'agent_task', 'key': 'agent-task-' + task_id, 'payload': {'task_id': task_id}}


def attach(cur, state):
    req = state['request']
    if not get_session(cur, state['user_id'], req['session_id']):
        raise ValueError('researchTask.notFound')
    state['assistant_message_id'] = insert_message(cur, session_id=req['session_id'], user_id=state['user_id'],
        role='assistant', content=pending_message(req),
        attachments=[], intent='platform_agent', actions=[action(state['task_id'])])


def publish(cur, state):
    if state['request'].get('mode') != 'conversation' or not state.get('assistant_message_id'):
        return
    cur.execute('UPDATE qd_ai_copilot_messages SET content=?, actions_json=? WHERE id=? AND user_id=? AND session_id=?',
                (state.get('answer') or ('' if state.get('failure') else pending_message(state['request'])),
                 json_dumps([action(state['task_id'])]), state['assistant_message_id'], state['user_id'], state['request']['session_id']))
    cur.execute('UPDATE qd_ai_copilot_sessions SET updated_at=NOW() WHERE id=? AND user_id=?',
                (state['request']['session_id'], state['user_id']))


def selected_holding(context):
    from app.services.system_snapshot import validate
    if not isinstance(context, dict) or context.get('holding_scope') not in ('live', 'paper'):
        return None
    hint = dict(scope=context['holding_scope'], market=context.get('market'), symbol=context.get('symbol'))
    try:
        validate(dict(view='assets', **hint))
    except ValueError:
        return None
    if context.get('market_type') in ('spot', 'swap'):
        hint['market_type'] = context['market_type']
    return hint


def start(user_id, session_id, user_message_id, goal, language, model=None, reasoning=None, *,
          holding=None, review_scope=None):
    import os
    from app.services.copilot_agent.service import dispatch
    from app.services.ai_token_meter import current_receipt
    if os.getenv('CELERY_TASKS_ENABLED', 'false').lower() not in {'true', '1', 'yes', 'on'}:
        raise ValueError('researchTask.workerRequired')
    if not isinstance(goal, str) or not 0 < len(goal) <= 4000:
        raise ValueError('researchTask.invalid')
    chosen = resolve(model, reasoning=reasoning)
    with get_db_connection() as db:
        cur = db.cursor()
        if not get_session(cur, user_id, session_id):
            raise ValueError('researchTask.notFound')
        history = load_recent_messages(cur, session_id, 12)
        history = [{'role': r['role'], 'content': r['content'][:2500]} for r in history if r['id'] < user_message_id]
        cur.execute("SELECT id,status,state FROM qd_copilot_research_tasks WHERE user_id=? AND request->>'session_id'=? "
                    "AND request->>'mode'='conversation' ORDER BY created_at DESC LIMIT 3", (user_id, str(session_id)))
        resources = []
        for row in reversed(cur.fetchall()):
            state = row['state']
            resources.append({'task_id': row['id'], 'status': row['status'], 'goal': state['request']['goal']})
            for observation in state.get('observations', []):
                result = observation.get('result') or {}
                if 'report_id' in result or 'sourceId' in result:
                    resources.append({'call': observation['call'], 'result': result})
    # Keep canonical handles in structured resources, not in the prose history.
    history = [{**message, 'content': present_answer(message['content'], {'request': {'resources': resources}})}
               if message['role'] == 'assistant' else message for message in history]
    req = {'mode': 'conversation', 'session_id': session_id, 'user_message_id': user_message_id,
           'goal': goal, 'language': language, 'history': history, 'resources': resources[-8:],
           'model': chosen['model'], 'channel_id': chosen['channel']['id'], 'reasoning': reasoning, 'budget': '200',
           'routing_usage': current_receipt()}
    if review_scope in ('paper', 'live'):
        req.update(portfolio_review_scope=review_scope, history=[], resources=[])
    elif holding:
        req['selected_holding'] = holding
    row = store.create(user_id, 'chat-turn-' + str(user_message_id), req)
    dispatch(row['id'], user_id)
    return {'session_id': session_id, 'message_id': row['state']['assistant_message_id'],
            'intent': 'platform_agent', 'reply': pending_message(req), 'actions': [action(row['id'])]}
