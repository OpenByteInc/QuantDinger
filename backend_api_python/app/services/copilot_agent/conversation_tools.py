"""Owner-bound capabilities shared by the conversation agent and product services."""
import json
import logging

from app.services.backtest_review import BacktestReviewService, evidence
from app.services import backtest_research
from app.services.script_source import AI_INVESTMENT_TEMPLATE, get_script_source_service
from app.services.strategy_review_evidence import source_context
from app.utils import agent_jobs
from app.utils.db import get_db_connection
from app.services import system_snapshot


TOOLS = {
    'system.snapshot': {'description': 'Read my QuantDinger system, portfolio, deployed strategies and local orders. No trades or exchange requests.', 'arguments': system_snapshot.ARGUMENTS},
    'task.status': {'description': 'Read progress or results of an earlier task in this conversation. Does not restart or approve it.', 'arguments': {'task_id': 'returned task ID'}},
    'strategy.list': {'description': 'Find my saved strategies by name. Returns IDs, not source code.', 'arguments': {'query': 'optional name', 'before_id': 'optional pagination cursor'}},
    'strategy.read': {'description': 'Read an owned strategy source and declared parameters. Current source is not historical backtest source.', 'arguments': {'source_id': 'integer'}},
    'backtest.list': {'description': 'Find my saved successful backtests by strategy name or source ID.', 'arguments': {'query': 'optional name', 'source_id': 'optional integer', 'before_id': 'optional pagination cursor'}},
    'backtest.read': {'description': 'Read a saved backtest. Use view=configuration for dates, parameters, costs and comparability; use summary for metrics, frozen rules and sampled trades.', 'arguments': {'run_id': 'integer', 'view': 'optional configuration or summary (default summary)'}},
    'backtest.analyze': {'description': 'Ask the existing backtest specialist to diagnose a run and propose executable parameter experiments. Returned report_id and proposal IDs are private tool handles; describe proposals to the user by title and parameter changes.', 'arguments': {'run_id': 'integer', 'question': 'specific question'}},
    'backtest.experiment': {'description': 'Request confirmation to test one proposal from a returned report. Produces an independent draft and comparison, never overwrites or deploys.', 'arguments': {'run_id': 'integer', 'report_id': 'integer', 'proposal_id': 'returned proposal ID'}},
}


def integer(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value < 2147483648:
        raise ValueError('invalid_id')
    return value


def normalize(call):
    if not isinstance(call, dict):
        raise ValueError('invalid_tool_call')
    name, args = call.get('tool'), call.get('arguments')
    if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
        raise ValueError('invalid_tool_call')
    if set(args) - set(TOOLS[name]['arguments']):
        raise ValueError('invalid_arguments')
    if name == 'system.snapshot':
        # Some planners send explicit no-op defaults even for the unpaged combined view.
        if args.get('view') == 'system':
            args = dict(args)
            if args.get('scope') == 'both':
                args.pop('scope')
            if type(args.get('page')) is int and args['page'] == 1:
                args.pop('page')
        return {'tool': name, 'arguments': system_snapshot.validate(args)}
    result = {}
    for key, value in args.items():
        if key == 'view':
            if value not in ('configuration', 'summary'):
                raise ValueError('invalid_arguments')
            result[key] = value
        elif key in ('source_id', 'run_id', 'report_id', 'before_id'):
            result[key] = integer(value)
        elif key in ('query', 'question', 'proposal_id', 'task_id'):
            if not isinstance(value, str) or len(value) > (1500 if key == 'question' else 160):
                raise ValueError('invalid_arguments')
            result[key] = value.strip()
    required = {'task.status': ['task_id'], 'strategy.read': ['source_id'], 'backtest.read': ['run_id'],
                'backtest.analyze': ['run_id', 'question'], 'backtest.experiment': ['run_id', 'report_id', 'proposal_id']}
    if any(not result.get(key) for key in required.get(name, [])):
        raise ValueError('missing_arguments')
    return {'tool': name, 'arguments': result}


def json_native(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _source_parameters(source):
    rows = (source.get('param_schema') or {}).get('params')
    params = {}
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict) or 'default' not in row:
                continue
            name = row.get('name')
            if isinstance(name, str) and name.strip():
                params[name] = row['default']
    explicit = (source.get('metadata') or {}).get('params')
    if isinstance(explicit, dict):
        params.update(explicit)
    return params


class ConversationTools:
    def execute(self, state, call):
        name, args, uid = call['tool'], call['arguments'], state['user_id']
        if name == 'system.snapshot':
            try:
                return system_snapshot.read_snapshot(uid, args)
            except Exception as exc:
                logging.getLogger(__name__).warning("Snapshot unavailable: %s (%s)", args.get('view'), type(exc).__name__)
                return {'error': 'system_snapshot_unavailable', 'view': args.get('view')}
        if name == 'task.status':
            from app.services.copilot_agent import store
            task = store.get(args['task_id'], uid)
            if not task or task['request'].get('session_id') != state['request']['session_id']:
                raise ValueError('task_unavailable')
            return {'status': task['status'], 'task_error': task['state'].get('error'),
                    **{k: task['state'][k] for k in
                       ('phase', 'events', 'answer', 'progress', 'result', 'failure') if k in task['state']}}
        if name in ('strategy.list', 'backtest.list'):
            table = 'qd_script_sources' if name == 'strategy.list' else 'qd_backtest_runs'
            label = 'name' if name == 'strategy.list' else 'strategy_name'
            fields = 'id,name,asset_type,status' if name == 'strategy.list' else 'id,source_id,strategy_name,market,symbol,timeframe,start_date,end_date'
            where, params = ['user_id=?'], [uid]
            if name == 'backtest.list':
                where.append("status='success'")
            else:
                where.append('template_key IS DISTINCT FROM ?')
                params.append(AI_INVESTMENT_TEMPLATE)
            if args.get('query'):
                where.append(f'POSITION(lower(?) IN lower({label})) > 0')
                params.append(args['query'])
            if args.get('source_id'):
                where.append('source_id=?')
                params.append(args['source_id'])
            if args.get('before_id'):
                where.append('id<?')
                params.append(args['before_id'])
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(f"SELECT {fields} FROM {table} WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT 21", tuple(params))
                rows = cur.fetchall()
            return json_native({'items': rows[:20], 'next_before_id': rows[19]['id'] if len(rows) > 20 else None})
        if name == 'strategy.read':
            source = get_script_source_service().get_source(args['source_id'], user_id=uid)
            if not source:
                raise ValueError('source_unavailable')
            return {'id': source['id'], 'name': source['name'], 'scope': 'current_source',
                    'source': source_context(source.get('code') or '', _source_parameters(source))}
        service = BacktestReviewService()
        if name == 'backtest.read':
            from app.services.copilot_agent.context import backtest_context
            run = service.owned_run(uid, args['run_id'])
            return backtest_context(evidence(run, service.source(run, uid)), view=args.get('view', 'summary'))
        if name == 'backtest.analyze':
            report = service.review(user_id=uid, run_id=args['run_id'], message=args['question'],
                                    language=state['request']['language'])
            answer = (report.get('conversation') or [{}])[-1]
            if not report.get('history_saved') or answer.get('status') != 'ok':
                errors = {'backtestChat.budgetExceeded': 'meter_budget_exceeded',
                          'backtestChat.inputLimit': 'meter_input_limit',
                          'backtestChat.insufficientCredits': 'insufficient_credits',
                          'backtestChat.modelUnavailable': 'meter_model_not_priced'}
                raise RuntimeError(errors.get(answer.get('error_code'), 'analysis_unavailable'))
            return {'run_id': args['run_id'], 'report_id': report['history_id'],
                    'answer': answer.get('content'), 'proposals': answer.get('experiments') or []}
        if name == 'backtest.experiment':
            job_id = backtest_research.find_experiment(uid, args['run_id'], 0, args['report_id'], args['proposal_id']).get('jobId')
            if not job_id:
                job_id = backtest_research.submit_experiment(uid, args['run_id'], 0, args['report_id'], args['proposal_id'])['jobId']
            return {'job_id': job_id}
        raise ValueError('invalid_tool_call')

    def proposal(self, state, call):
        args = call['arguments']
        report = BacktestReviewService().history(state['user_id'], args['run_id'], report_id=args['report_id'])
        proposals = (report.get('conversation') or [{}])[-1].get('experiments') or []
        proposal = next((p for p in proposals if p.get('id') == args['proposal_id']), None)
        if not proposal:
            raise ValueError('proposal_unavailable')
        return proposal

    def poll(self, state):
        return agent_jobs.get_job(state['job_id'], user_id=state['user_id'])

    def cancel(self, state):
        job_id = state.get('job_id')
        call = state.get('call') or {}
        if not job_id and call.get('tool') == 'backtest.experiment' and state.get('approved_call') == call:
            args = call['arguments']
            job_id = backtest_research.find_experiment(state['user_id'], args['run_id'], 0, args['report_id'], args['proposal_id']).get('jobId')
        if job_id:
            agent_jobs.cancel_job(job_id, user_id=state['user_id'])
