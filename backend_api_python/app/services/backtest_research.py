"""Confirmed parameter experiments derived from immutable backtest conversations."""
import hashlib
import json
import math
import re
from datetime import datetime

from app.services.script_source import get_script_source_service, _ensure_script_metadata_header
from app.services.strategy_v2.contract import strategy_source_code_hash
from app.services.strategy_evolution.parameter_space import build_parameter_space
from app.services.strategy_evolution.models import SearchParameter, EvolutionConfig
from app.services.strategy_evolution.advisor import validated_candidates
from app.services.strategy_evolution.constraints import discover_parameter_constraints
from app.utils.db import get_db_connection


def frozen_code(run, user_id):
    """Never substitute a mutable source with a different hash."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT code FROM qd_script_source_versions WHERE user_id = ? AND source_id = ? ORDER BY id DESC LIMIT 100',
                    (user_id, int(run.get('source_id') or 0)))
        versions = cur.fetchall() or []
        cur.close()
    for row in versions:
        code = str(row.get('code') or '').strip()
        if strategy_source_code_hash(code) == run.get('code_hash'):
            return code
    return ''


def domains(code):
    result = []
    for item in build_parameter_space({'code': code}).get('parameters', []):
        if item.get('source') != 'code_param' or not item.get('optimizable', True):
            continue
        try:
            SearchParameter.from_payload(item)
        except (TypeError, ValueError):
            continue
        result.append({key: item[key] for key in ('name', 'type', 'default', 'min', 'max', 'step', 'choices', 'values') if key in item})
    return result


def experiments(rows, code, params):
    if not isinstance(rows, list) or not code:
        return []
    allowed = {item['name']: item for item in domains(code)}
    output = []
    for row in rows[:2]:
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row[key].strip()
                                              for key in ('title', 'hypothesis', 'validation')):
            continue
        changes = row.get('changes')
        if not isinstance(changes, dict) or not 1 <= len(changes) <= 3 or set(changes) - set(allowed):
            continue
        definitions = [SearchParameter.from_payload(allowed[key]) for key in changes]
        validated = validated_candidates([changes], definitions)
        if not validated:
            continue
        changes = validated[0]
        current = {key: params.get(key, allowed[key]['default']) for key in changes}
        if changes == current:
            continue
        merged = {**{key: item['default'] for key, item in allowed.items()}, **params, **changes}
        constraints = discover_parameter_constraints(code, set(merged))
        from app.services.strategy_evolution.constraints import first_rejection
        if first_rejection(constraints, merged):
            continue
        proposal = {key: row[key].strip()[:1200] for key in ('title', 'hypothesis', 'validation')}
        proposal.update(changes=changes, current=current, source_hash=strategy_source_code_hash(code))
        proposal['id'] = hashlib.sha256(json.dumps(proposal, sort_keys=True).encode()).hexdigest()[:16]
        output.append(proposal)
    return output


def load_experiment(user_id, run_id, comparison_id, report_id, experiment_id):
    from app.services.backtest_review import BacktestReviewService
    service = BacktestReviewService()
    run = service.owned_run(user_id, run_id)
    report = service.history(user_id, run_id, comparison_id, report_id)
    latest = (report.get('conversation') or [{}])[-1]
    saved = next((item for item in latest.get('experiments', []) if item.get('id') == experiment_id), None)
    code = frozen_code(run, user_id)
    checked = experiments([saved], code, run.get('params') or {}) if saved else []
    if not checked or checked[0]['id'] != experiment_id:
        raise ValueError('backtestChat.experimentUnavailable')
    return run, code, checked[0]


def submit_experiment(user_id, run_id, comparison_id, report_id, experiment_id):
    from app.utils import agent_jobs
    from app.services.strategy_evolution.jobs import run_evolution_job
    load_experiment(user_id, run_id, comparison_id, report_id, experiment_id)
    key = f'backtest-research:{user_id}:{run_id}:{report_id}:{experiment_id}'
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(?, 0))', (key,))
        cur.execute("SELECT job_id, status FROM qd_agent_jobs WHERE user_id = ? AND kind = 'strategy_evolution' AND request->>'researchKey' = ? ORDER BY id DESC LIMIT 1", (user_id, key))
        existing = cur.fetchone()
        if existing and existing.get('status') != 'failed':
            job_id = existing['job_id']
        else:
            receipt = agent_jobs.submit_job(user_id=user_id, agent_token_id=None, kind='strategy_evolution',
                request_payload={'__userId': user_id, 'researchKey': key, 'runId': run_id,
                                 'comparisonId': comparison_id, 'reportId': report_id, 'experimentId': experiment_id},
                runner=run_evolution_job)
            job_id = receipt['job_id']
        db.commit()
        cur.close()
    return {'jobId': job_id}


def find_experiment(user_id, run_id, comparison_id, report_id, experiment_id):
    load_experiment(user_id, run_id, comparison_id, report_id, experiment_id)
    key = f'backtest-research:{user_id}:{run_id}:{report_id}:{experiment_id}'
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT job_id FROM qd_agent_jobs WHERE user_id = ? AND kind = 'strategy_evolution' AND request->>'researchKey' = ? ORDER BY id DESC LIMIT 1", (user_id, key))
        row = cur.fetchone()
        cur.close()
    return {'jobId': row['job_id'] if row else None}


def research_result(user_id, run_id, job_id):
    from app.utils import agent_jobs
    row = agent_jobs.get_job(job_id, user_id=user_id)
    if not row or row.get('kind') != 'strategy_evolution' or row.get('status') != 'succeeded':
        raise ValueError('backtestChat.experimentUnavailable')
    request = row.get('request') or {}
    result = row.get('result') or {}
    request = json.loads(request) if isinstance(request, str) else request
    result = json.loads(result) if isinstance(result, str) else result
    if not request.get('researchKey') or request.get('runId') != run_id or result.get('kind') != 'backtest_research':
        raise ValueError('backtestChat.experimentUnavailable')
    return result


class BoundEvaluator:
    def __init__(self, prepared, baseline):
        self.prepared, self.baseline = prepared, baseline

    @property
    def stats(self):
        return self.prepared.stats

    def __call__(self, params, *args):
        return self.prepared({**self.baseline, **params}, *args)

    def walk_forward_context(self, *args):
        return self.prepared.walk_forward_context(*args)

    def evaluate_plan(self, params, *args):
        return self.prepared.evaluate_plan({**self.baseline, **params}, *args)


def candidate_code(code, params):
    """Persist the tested defaults in the independent branch's declared schema."""
    for name, value in params.items():
        if not isinstance(value, (int, float, bool)) or not math.isfinite(value):
            continue
        literal = str(value).lower() if isinstance(value, bool) else str(value)
        code = re.sub(r'(^[ \t]*#\s*@param\s+' + re.escape(name) + r'\s+(?:int|float|bool)\s+)\S+',
                      lambda match: match[1] + literal, code, flags=re.M)
    return code


def run_experiment(payload, on_progress=None):
    user_id = int(payload['__userId'])
    run, code, proposal = load_experiment(user_id, int(payload['runId']), int(payload.get('comparisonId') or 0),
                                          int(payload['reportId']), payload['experimentId'])
    key = f"backtest-research:{user_id}:{int(payload['runId'])}:{int(payload['reportId'])}:{payload['experimentId']}"
    if payload.get('researchKey') != key:
        raise ValueError('backtestChat.experimentUnavailable')
    with get_db_connection() as lock_db:
        cur = lock_db.cursor()
        cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(?, 0))', (key + ':worker',))
        cur.execute("SELECT id, metadata FROM qd_script_sources WHERE user_id = ? AND metadata->>'research_key' = ? ORDER BY id LIMIT 1", (user_id, key))
        previous = cur.fetchone()
        if previous:
            metadata = previous['metadata']
            metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
            return {**metadata['research_result'], 'sourceId': previous['id']}
        # Release the transaction before loading data or running long evaluations.
        lock_db.commit()
        cur.close()
    return evaluate_experiment(user_id, run, code, proposal, key, on_progress)


def evaluate_experiment(user_id, run, code, proposal, key, on_progress=None):
    from app.services.strategy_v2 import StrategyV2BacktestService
    from app.services.strategy_evolution.evaluator import PreparedEvolutionEvaluator
    from app.services.strategy_evolution.engine import StrategyEvolutionEngine
    # Persist the same JSON-native settings used by the evaluator, not database Decimal/date objects.
    context = {'start_date': str(run['start_date'])[:10], 'end_date': str(run['end_date'])[:10],
               'initial_capital': float(run['initial_capital']), 'commission': float(run['commission']),
               'slippage': float(run['slippage']), 'leverage': float(run.get('leverage') or 1)}
    start = datetime.fromisoformat(context['start_date'])
    end = datetime.fromisoformat(context['end_date']).replace(hour=23, minute=59, second=59)
    baseline = {**{item['name']: item['default'] for item in domains(code)}, **(run.get('params') or {})}
    candidate = {**baseline, **proposal['changes']}
    if on_progress:
        on_progress({'phase': 'preparing', 'completed': 0, 'total': 1})
    prepared = PreparedEvolutionEvaluator(backtest_service=StrategyV2BacktestService(), user_id=user_id,
        code=code, start_date=start, end_date=end, initial_capital=context['initial_capital'],
        leverage_enabled=context['leverage'] > 1, leverage=context['leverage'],
        source_id=int(run['source_id']), strategy_name=str(run['strategy_name']))
    parameters = []
    for item in domains(code):
        if item['name'] not in proposal['changes']:
            continue
        value = proposal['changes'][item['name']]
        parameters.append(SearchParameter.from_payload({**item, 'choices': [value], 'min': value, 'max': value}
                          if not isinstance(value, bool) else {**item, 'choices': [value]}))
    config = EvolutionConfig.from_payload({'method': 'grid', 'trials': 1, 'evaluationMode': 'segmented',
                'costMultipliers': [1, 1.5], 'monteCarloPaths': 100, 'topCandidates': 1})
    study = StrategyEvolutionEngine(BoundEvaluator(prepared, baseline)).run(parameters=parameters, config=config,
        start_date=start, end_date=end, commission=context['commission'], slippage=context['slippage'],
        baseline_params=baseline, on_progress=on_progress)
    # The entire original interval was visible to the analyst; splits are not untouched holdouts.
    result = {'kind': 'backtest_research', 'originalRunId': run['id'], 'experiment': proposal,
              'validationScope': 'retrospective', 'comparison': study.get('comparison'),
              'summary': study.get('summary'), 'baseline': study.get('baseline'),
              'plan': study.get('plan'), 'costStress': (study.get('validation') or {}).get('costStress'),
              'recommendation': 'review_required', 'params': candidate,
              'context': context}
    if on_progress:
        on_progress({'phase': 'finalizing', 'completed': 1, 'total': 1})
    name = re.sub(r'[\"\'\r\n]', ' ', str(run['strategy_name']) + ' · ' + proposal['title'][:60])
    branch = _ensure_script_metadata_header(candidate_code(code, candidate), name, '').strip()
    result['sourceHash'] = strategy_source_code_hash(branch)
    with get_db_connection() as lock_db:
        cur = lock_db.cursor()
        cur.execute('SELECT pg_advisory_xact_lock(hashtextextended(?, 0))', (key + ':worker',))
        cur.execute("SELECT id, metadata FROM qd_script_sources WHERE user_id = ? AND metadata->>'research_key' = ? ORDER BY id LIMIT 1", (user_id, key))
        previous = cur.fetchone()
        if previous:
            metadata = previous['metadata']
            metadata = json.loads(metadata) if isinstance(metadata, str) else metadata
            return {**metadata['research_result'], 'sourceId': previous['id']}
        source_id = get_script_source_service().create_source({'user_id': user_id,
            'name': name, 'code': branch,
            'asset_type': 'portfolio_strategy' if prepared.strategy_type == 'portfolio' else 'script',
            'source_script_source_id': run['source_id'], 'status': 'draft', 'visibility': 'private',
            'metadata': {'research_key': key, 'research_result': result, 'params': candidate}})
        lock_db.commit()
        cur.close()
    return {**result, 'sourceId': source_id}
