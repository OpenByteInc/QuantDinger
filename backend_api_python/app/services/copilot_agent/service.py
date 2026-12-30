"""Research task lifecycle and worker boundary."""
import os
import re
import time
from contextlib import nullcontext
from decimal import Decimal, InvalidOperation

from app.services.copilot_agent import store
from app.services.copilot_agent.model_context import resolve, model_context
from app.utils.logger import get_logger

logger = get_logger(__name__)


def validate_request(data):
    if not isinstance(data, dict):
        raise ValueError('researchTask.invalid')
    run_id = data.get('run_id')
    goal = data.get('goal')
    if isinstance(run_id, bool) or not isinstance(run_id, int) or not 0 < run_id < 2147483648:
        raise ValueError('researchTask.invalid')
    if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 4000:
        raise ValueError('researchTask.invalid')
    if not isinstance(data.get('validate', False), bool):
        raise ValueError('researchTask.invalid')
    try:
        budget = Decimal(str(data.get('budget', '200')))
        if not budget.is_finite() or not 0 < budget <= 10000:
            raise ValueError('researchTask.invalid')
    except InvalidOperation:
        raise ValueError('researchTask.invalid') from None
    model, reasoning = data.get('model'), data.get('reasoning_choice')
    if model is not None and (not isinstance(model, str) or len(model) > 200):
        raise ValueError('researchTask.invalid')
    if reasoning is not None and (not isinstance(reasoning, str) or len(reasoning) > 30):
        raise ValueError('researchTask.invalid')
    chosen = resolve(model, reasoning=reasoning)
    return {'run_id': run_id, 'goal': goal.strip(), 'validate': data.get('validate', False),
            'budget': str(budget), 'model': chosen['model'], 'channel_id': chosen['channel']['id'],
            'reasoning': reasoning, 'language': str(data.get('language') or 'en-US')[:20]}


def start(user_id, data, request_key):
    if not isinstance(request_key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', request_key):
        raise ValueError('researchTask.invalid')
    if os.getenv('CELERY_TASKS_ENABLED', 'false').lower() not in {'true', '1', 'yes', 'on'}:
        raise ValueError('researchTask.workerRequired')
    request = validate_request(data)
    from app.services.backtest_review import BacktestReviewService
    BacktestReviewService().owned_run(user_id, request['run_id'])
    row = store.create(user_id, request_key, request)
    dispatch(row['id'], user_id)
    return public(row)


def dispatch(task_id, user_id, delay=0):
    from app.tasks.copilot_agent import advance_research
    try:
        advance_research.apply_async(args=[task_id, user_id], countdown=delay)
    except Exception as exc:
        # The scheduler redelivers persisted work after a broker outage.
        logger.warning('Research dispatch deferred (%s); scheduler will retry', type(exc).__name__)


def public(row):
    from app.services.ai_token_meter import combine_receipts
    state = row.get('state') or {}
    request = row['request']
    return {'id': row['id'], 'status': row['status'], 'created_at': row['created_at'],
            'ai_usage': combine_receipts(request.get('routing_usage'), store.usage(row['user_id'], row['id'])) if 'state' in row else None,
            'request': {k: v for k, v in request.items() if k not in ('channel_id', 'history', 'resources', 'routing_usage')},
            'state': {k: state[k] for k in ('phase', 'events', 'report', 'final_report', 'proposal', 'result',
                                          'job_id', 'progress', 'error', 'failure', 'outcome', 'answer', 'assistant_message_id', 'approval_token') if k in state}}


def cancel(task_id, user_id):
    row = store.cancel(task_id, user_id)
    if not row:
        raise ValueError('researchTask.notFound')
    if row['cancelled']:
        dispatch(task_id, user_id)
    return public(row)


def advance(task_id, user_id):
    from app.services.copilot_agent.graph import ResearchGraph, Cancelled
    from app.services.copilot_agent.skills import ResearchSkills
    from app.services.ai_token_meter import agent_wrap_up, billing_actor
    with store.worker_lock(task_id) as acquired:
        if not acquired:
            return
        row = store.get(task_id, user_id)
        if not row:
            return
        state = row['state']
        skills = ResearchSkills()
        graph_class = ResearchGraph
        if state['request'].get('mode') == 'conversation':
            from app.services.copilot_agent.conversation_graph import ConversationGraph
            from app.services.copilot_agent.conversation_tools import ConversationTools
            graph_class, skills = ConversationGraph, ConversationTools()
        if row['cancelled']:
            skills.cancel(state)
            store.cancel_cleaned(task_id, user_id)
            return
        if row['status'] in store.TERMINAL:
            return
        expired_approval = row['status'] == 'approval' and time.time() >= state.get('deadline', 0)
        if row['status'] == 'approval' and not expired_approval:
            return
        request = state['request']
        graph = graph_class(skills, store.save, lambda: bool(store.get(task_id, user_id)['cancelled']))
        try:
            if expired_approval:
                graph.run(state)
            elif state['phase'] in ('analyze', 'compare', 'decide', 'tool'):
                routing_usage = request.get('routing_usage') or {}
                remaining_budget = max(Decimal(0), Decimal(request['budget']) - Decimal(str(routing_usage.get('charged_credits') or 0)))
                with model_context(request['model'], request['channel_id'], request.get('reasoning')):
                    with billing_actor(user_id, 'copilot_research', 'copilot:' + task_id,
                                       budget=remaining_budget, routing_attempt_ids=routing_usage.get('attempt_ids', ()),
                                       ordinal=store.meter_ordinal(user_id, task_id)):
                        with agent_wrap_up() if state['phase'] in ('analyze', 'compare') else nullcontext():
                            graph.run(state)
            else:
                graph.run(state)
        except Cancelled:
            latest = store.get(task_id, user_id)
            skills.cancel(latest['state'])
            store.cancel_cleaned(task_id, user_id)
        except Exception as exc:
            logger.exception('Research step failed: %s', task_id)
            latest = store.get(task_id, user_id)
            failed = latest['state']
            if failed['phase'] in ('submit', 'wait', 'tool', 'await_result'):
                skills.cancel(failed)
            from app.services.copilot_agent.failures import mark_failure
            mark_failure(failed, exc)
            store.save(failed)
        row = store.get(task_id, user_id)
        if row['status'] not in store.TERMINAL and row['status'] != 'approval':
            dispatch(task_id, user_id, 10 if row['status'] == 'waiting' else 1)
