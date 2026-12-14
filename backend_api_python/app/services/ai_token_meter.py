"""Per-attempt metering with idempotent, balance-capped settlement.

New calls debit at settlement. Outstanding reservations from older versions
continue to settle against their original holds.
"""
import hashlib
import inspect
import json
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from uuid import UUID, uuid4

from app.utils.db import get_db_connection
from app.services.ai_token_catalog import runtime_catalog
from app.services.ai_token_pricing import MeteringError, money, decimal_value, price_usage, normalize_usage, RATE_KEYS

_attempt = ContextVar('ai_meter_attempt', default=None)
_actor = ContextVar('ai_meter_actor', default=None)
_output_validator = ContextVar('ai_output_validator', default=None)
_agent_wrap_up = ContextVar('ai_agent_wrap_up', default=False)


@contextmanager
def validate_output(validate):
    """Validate non-streaming results before recording a successful charge."""
    validator = _output_validator.set(validate)
    try:
        yield
    finally:
        _output_validator.reset(validator)


@contextmanager
def agent_wrap_up():
    token = _agent_wrap_up.set(True)
    try:
        yield
    finally:
        _agent_wrap_up.reset(token)


def used_agent_wrap_up():
    return bool((_actor.get() or {}).get('wrap_up_used'))


def agent_balance_depleted():
    return bool((_actor.get() or {}).get('balance_depleted'))


def is_agent_wrap_up_call():
    return (_attempt.get() or {}).get('snapshot', {}).get('agent_wrap_up') is True


@contextmanager
def billing_actor(user_id, feature, request_key=None, *, budget=None, ordinal=0, routing_attempt_ids=()):
    state = {'user_id': int(user_id), 'feature': feature,
             'key': request_key or uuid4().hex, 'ordinal': ordinal}
    if budget is not None:
        state['budget'] = money(budget)
    if routing_attempt_ids:
        state['routing_attempt_ids'] = routing_attempt_ids
    token = _actor.set(state)
    try:
        yield state
    finally:
        _actor.reset(token)


def billable_task(feature):
    """Carry tenant attribution into finite background functions."""
    def decorate(fn):
        signature = inspect.signature(fn)
        @wraps(fn)
        def wrapped(*args, **kwargs):
            bound = signature.bind(*args, **kwargs)
            uid = bound.arguments.get('user_id')
            if uid and not _actor.get():
                from celery import current_task
                task_id = getattr(getattr(current_task, 'request', None), 'id', None)
                request_key = f'{feature}:{task_id}' if task_id else None
                with billing_actor(uid, feature, request_key):
                    result = fn(*args, **kwargs)
                    receipt = current_receipt()
                    if isinstance(result, dict) and receipt:
                        result['ai_usage'] = receipt
                    return result
            return fn(*args, **kwargs)
        return wrapped
    return decorate


def actor(service):
    from flask import g, request, has_request_context
    if has_request_context() and getattr(g, 'user_id', None):
        if not hasattr(g, 'ai_meter_actor'):
            # Only an explicit idempotency header deduplicates separate HTTP requests.
            supplied = request.headers.get('Idempotency-Key') or uuid4().hex
            operation = request.path.removesuffix('/stream') if request.path.startswith('/api/ai/chat/message') else request.path
            key = hashlib.sha256((operation + ':' + supplied).encode()).hexdigest()
            g.ai_meter_actor = {'user_id': int(g.user_id), 'feature': request.path[:120], 'key': key, 'ordinal': 0}
        return g.ai_meter_actor
    state = _actor.get()
    if state:
        return state
    if getattr(service, 'billing_user_id', None):
        if not getattr(service, '_billing_actor', None):
            service._billing_actor = {'user_id': int(service.billing_user_id), 'feature': 'ai_task',
                                     'key': uuid4().hex, 'ordinal': 0}
        return service._billing_actor
    raise MeteringError('meter_user_required')


def begin(service, arguments, protocol):
    config = runtime_catalog()
    if not config:
        return None
    who = actor(service)
    ordinal = who['ordinal'] + 1
    if ordinal > int(config['max_attempts']):
        raise MeteringError('meter_attempt_limit')
    base = str(arguments.get('base_url', '')).rstrip('/')
    model = str(arguments.get('model', ''))
    channel = next((c for c in config['channels'] if c['base_url'] == base and c.get('enabled')), None)
    item = next((m for m in (channel or {}).get('models', []) if m['id'] == model and m.get('enabled')), None)
    if not item or not item.get('usage_verified'):
        raise MeteringError('meter_model_not_priced')
    rates = item.get('rates', {k: '0' for k in RATE_KEYS})
    max_input = item.get('max_input', 65536)
    max_output = item.get('max_output') or service.get_max_tokens()
    messages = arguments.get('messages', [])
    # Text bytes plus framing enforce a conservative input limit.
    # Image token counts are provider-specific; use the configured window.
    serialized = json.dumps(messages, ensure_ascii=False)
    image = 'image_url' in serialized or 'inline_data' in serialized
    bound = max_input if image else len(serialized.encode('utf-8')) + 512 + len(messages) * 32
    if bound > max_input:
        raise MeteringError('meter_input_limit')
    snapshot = {'revision': config['revision'], 'rates': rates, 'priced': True,
                'protocol': protocol, 'max_output': max_output}
    budget = min(money(config['run_budget']), who.get('budget', money(config['run_budget'])))
    current = start_attempt({**who, 'ordinal': ordinal}, budget, channel['id'], model, snapshot)
    who['ordinal'] = ordinal
    if current.get('snapshot', {}).get('agent_wrap_up') is True:
        who['wrap_up_used'] = True
    return current


def _claim_agent_wrap_up(cur, who, run_id):
    # The debit that exhausted the wallet may come from this task or its intent routing.
    # Consume its allowance in the same transaction so replaying a routing receipt cannot grant it twice.
    cur.execute('''SELECT action, balance_after, reference_id FROM qd_credits_log
                   WHERE user_id=? AND amount<>0 ORDER BY id DESC LIMIT 1''', (who['user_id'],))
    debit = cur.fetchone()
    if not debit or debit['action'] != 'ai_charge' or debit['balance_after'] != 0:
        return False
    try:
        source = str(UUID(debit['reference_id']))
    except (TypeError, ValueError, AttributeError):
        return False
    cur.execute('''UPDATE qd_ai_meter_attempts
                   SET price_snapshot=price_snapshot || '{"agent_wrap_up_claimed":true}'::jsonb
                   WHERE id=? AND (run_id=? OR id::text=ANY(?::text[]))
                     AND NOT price_snapshot @> '{"agent_wrap_up_claimed":true}'::jsonb
                     AND NOT EXISTS (SELECT 1 FROM qd_ai_meter_attempts
                                     WHERE run_id=? AND price_snapshot @> '{"agent_wrap_up":true}'::jsonb)
                   RETURNING id''', (source, run_id, list(who.get('routing_attempt_ids', ())), run_id))
    return cur.fetchone() is not None


def start_attempt(who, budget, channel, model, snapshot):
    rid, aid = str(uuid4()), str(uuid4())
    snapshot = {**snapshot, 'debit_on_settlement': True}
    billable = any(rate is not None and decimal_value(rate) > 0 for rate in snapshot['rates'].values())
    with get_db_connection() as db:
        cur = db.cursor()
        # Consistent lock order: wallet -> run -> attempt.
        cur.execute('SELECT credits FROM qd_users WHERE id = ? FOR UPDATE', (who['user_id'],))
        wallet = cur.fetchone()
        if not wallet:
            raise MeteringError('meter_user_not_found')
        cur.execute('''SELECT COUNT(*) AS n FROM qd_ai_meter_attempts a JOIN qd_ai_meter_runs r ON r.id=a.run_id
                       WHERE r.user_id=? AND a.state IN ('running','unknown')''', (who['user_id'],))
        if cur.fetchone()['n'] >= 8:
            raise MeteringError('meter_pending_limit')
        cur.execute('''INSERT INTO qd_ai_meter_runs(id,user_id,request_key,feature,mode,budget)
                       VALUES (?,?,?,?,?,?) ON CONFLICT (user_id,request_key) DO NOTHING''',
                    (rid, who['user_id'], who['key'], who['feature'], 'enforced', money(budget)))
        cur.execute('SELECT * FROM qd_ai_meter_runs WHERE user_id = ? AND request_key = ? FOR UPDATE',
                    (who['user_id'], who['key']))
        run = cur.fetchone()
        if run['mode'] != 'enforced':
            raise MeteringError('meter_mode_changed_for_request')
        cur.execute('SELECT id FROM qd_ai_meter_attempts WHERE run_id = ? AND ordinal = ?', (run['id'], who['ordinal']))
        if cur.fetchone():
            raise MeteringError('meter_duplicate_request')
        if billable and money(run['budget']) <= money(run['spent']) + money(run['held']):
            raise MeteringError('meter_budget_exceeded', {
                'remaining_credits': '0.000000',
            })
        if billable and (wallet['credits'] or 0) <= 0:
            if (wallet['credits'] != 0 or who['feature'] != 'copilot_research' or not _agent_wrap_up.get()
                    or not _claim_agent_wrap_up(cur, who, run['id'])):
                raise MeteringError('insufficient_credits')
            snapshot['agent_wrap_up'] = True
        cur.execute('''INSERT INTO qd_ai_meter_attempts(id,run_id,ordinal,channel,model,price_snapshot)
                       VALUES (?,?,?,?,?,?::jsonb)''',
                    (aid, run['id'], who['ordinal'], channel, model, json.dumps(snapshot)))
        db.commit()
    return {'id': aid, 'snapshot': snapshot, 'usage': None, 'upstream_id': '', 'response_model': '', 'invalid': False}


def ledger(cur, uid, action, amount, balance, aid, remark):
    cur.execute('''INSERT INTO qd_credits_log(user_id,action,amount,balance_after,feature,reference_id,remark,created_at)
                   VALUES (?,?,?,?,?,?,?,NOW())''',
                (uid, action, amount, balance, 'ai_tokens', aid, remark))


def capture_usage(payload, protocol='openai'):
    current = _attempt.get()
    if current is None:
        return
    current['upstream_id'] = str(payload.get('id') or payload.get('responseId') or current['upstream_id'])[:200]
    current['response_model'] = str(payload.get('model') or payload.get('modelVersion') or current['response_model'])[:200]
    try:
        usage = normalize_usage(payload, protocol)
        if usage is not None:
            # Stream reports are cumulative snapshots, not incremental deltas.
            current['usage'] = usage
            if not current.get('id'):
                return
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute('''UPDATE qd_ai_meter_attempts SET usage=?::jsonb, upstream_id=?, response_model=?, updated_at=NOW()
                               WHERE id=? AND state='running' ''',
                            (json.dumps(usage), current['upstream_id'], current['response_model'], current['id']))
                db.commit()
    except MeteringError:
        current['invalid'] = True


def output_limit(default):
    current = _attempt.get()
    return current['snapshot'].get('max_output', default) if current else default


def settle(current, success, *, release_unknown=False):
    aid = current['id']
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute('''SELECT r.user_id, r.id AS run_id FROM qd_ai_meter_attempts a
                       JOIN qd_ai_meter_runs r ON r.id = a.run_id WHERE a.id = ?''', (aid,))
        owner = cur.fetchone()
        if not owner:
            raise MeteringError('meter_attempt_not_found')
        cur.execute('SELECT credits FROM qd_users WHERE id = ? FOR UPDATE', (owner['user_id'],))
        wallet = cur.fetchone()
        cur.execute('SELECT * FROM qd_ai_meter_runs WHERE id = ? FOR UPDATE', (owner['run_id'],))
        run = cur.fetchone()
        cur.execute("SELECT *, updated_at < NOW() - INTERVAL '30 minutes' AS stale FROM qd_ai_meter_attempts WHERE id = ? FOR UPDATE", (aid,))
        attempt = cur.fetchone()
        if attempt['state'] not in {'running','unknown'}:
            current.update(state=attempt['state'], charged=str(attempt['charged']))
            return False
        if release_unknown and not attempt['stale']:
            return False
        usage = current.get('usage') if not current.get('invalid') else None
        if usage is None and not release_unknown and not current.get('rejected'):
            current.update(state='unknown', charged='0.000000')
            cur.execute("UPDATE qd_ai_meter_attempts SET state = 'unknown', upstream_id = ?, updated_at = NOW() WHERE id = ?",
                        (current.get('upstream_id', ''), aid))
            db.commit()
            return
        snapshot = attempt['price_snapshot']
        if isinstance(snapshot, str):
            snapshot = json.loads(snapshot)
        try:
            quoted = price_usage(usage, snapshot['rates']) if usage else money(0)
        except MeteringError as exc:
            if str(exc) != 'unpriced_cache_usage':
                raise
            # A provider contradicting the configured cache capability must not
            # turn an unknown tariff into a free or estimated charge.
            if not release_unknown:
                current.update(state='unknown', charged='0.000000')
                cur.execute("UPDATE qd_ai_meter_attempts SET state='unknown', usage=?::jsonb, updated_at=NOW() WHERE id=?",
                            (json.dumps(usage), aid))
                db.commit()
                return
            quoted = money(0)
        reserved = money(attempt['reserved'])
        debit_on_settlement = snapshot.get('debit_on_settlement') is True
        balance = wallet['credits'] or money(0)
        limit = reserved
        if debit_on_settlement and not snapshot.get('agent_wrap_up'):
            remaining_budget = money(run['budget']) - money(run['spent']) - money(run['held'])
            limit = max(min(balance, remaining_budget), money(0))
        charged = min(quoted, limit) if success and run['mode'] == 'enforced' else money(0)
        returned = reserved if debit_on_settlement else reserved - charged
        if debit_on_settlement and charged:
            cur.execute('UPDATE qd_users SET credits = credits - ? WHERE id = ?', (charged, owner['user_id']))
            ledger(cur, owner['user_id'], 'ai_charge', -charged, balance - charged, aid, attempt['model'])
        if returned:
            cur.execute('UPDATE qd_users SET credits = credits + ? WHERE id = ?', (returned, owner['user_id']))
            ledger(cur, owner['user_id'], 'ai_release', returned, balance + returned, aid, 'AI token release')
        cur.execute('UPDATE qd_ai_meter_runs SET held = held - ?, spent = spent + ? WHERE id = ?',
                    (reserved, charged, run['id']))
        state = 'released' if release_unknown else ('settled' if success else 'failed')
        current.update(state=state, charged=str(charged))
        cur.execute('''UPDATE qd_ai_meter_attempts SET state = ?, charged = ?, quoted = ?, usage = ?::jsonb,
                       upstream_id = ?, response_model = ?, updated_at = NOW() WHERE id = ?''',
                    (state, charged, quoted, json.dumps(usage), current.get('upstream_id', ''), current.get('response_model', ''), aid))
        db.commit()
        who = _actor.get()
        if who and debit_on_settlement and charged and balance == charged:
            who['balance_depleted'] = True
        return True


def metered(protocol='openai'):
    def decorate(fn):
        signature = inspect.signature(fn)
        @contextmanager
        def invocation(args, kwargs):
            arguments = signature.bind(*args, **kwargs).arguments
            current = begin(args[0], arguments, protocol)
            if current is None:
                current = {'id': None, 'usage': None, 'upstream_id': '', 'response_model': '',
                           'invalid': False, 'snapshot': {'max_output': args[0].get_max_tokens()},
                           'state': 'unbilled', 'charged': '0.000000'}
            token = _attempt.set(current)
            success = False
            try:
                yield
                success = True
            except Exception as exc:
                status = getattr(exc, 'status_code', None)
                if status is None:
                    status = getattr(getattr(exc, 'response', None), 'status_code', None)
                if current and status in {400, 401, 403, 404, 405, 413, 415, 422, 429}:
                    # Explicit upstream rejection is not an ambiguous timeout.
                    current['rejected'] = True
                raise
            finally:
                _attempt.reset(token)
                if current.get('id'):
                    settle(current, success)
                _remember_receipt(current)
        if inspect.isgeneratorfunction(fn):
            @wraps(fn)
            def stream(*args, **kwargs):
                with invocation(args, kwargs):
                    yield from fn(*args, **kwargs)
            return stream
        @wraps(fn)
        def call(*args, **kwargs):
            with invocation(args, kwargs):
                result = fn(*args, **kwargs)
                validate = _output_validator.get()
                if validate is not None:
                    validate(result)
                return result
        return call
    return decorate


def _receipt_records():
    from flask import g, has_request_context
    if has_request_context():
        return g.setdefault('ai_usage_receipts', [])
    who = _actor.get()
    return who.setdefault('receipts', []) if who is not None else None


def _remember_receipt(current):
    records = _receipt_records()
    if records is not None:
        records.append({'usage': current.get('usage') if not current.get('invalid') else None,
                        'charged': current.get('charged', '0.000000'),
                        'state': current.get('state', 'unknown'),
                        'id': current.get('id')})


def current_receipt():
    """A task-local receipt: actual usage and settled debits, never holds."""
    records = _receipt_records()
    from flask import g, has_request_context
    routing = getattr(g, 'ai_routing_usage', None) if has_request_context() else None
    if not records:
        return routing
    known = [r['usage'] for r in records if r.get('usage') is not None]
    complete = len(known) == len(records)
    receipt = {'total_tokens': sum(u['total'] for u in known) if complete else None,
            'known_tokens': sum(u['total'] for u in known),
            **{key + '_tokens': sum(u[key] for u in known) for key in RATE_KEYS},
            'charged_credits': str(money(sum((money(r['charged']) for r in records), money(0)))),
            'calls': len(records),
            'pending': any(r['state'] in {'running', 'unknown'} for r in records),
            'usage_complete': complete,
            'attempt_ids': [str(r['id']) for r in records if r.get('id')]}
    return combine_receipts(routing, receipt)


def combine_receipts(*receipts):
    selected, ids = [], set()
    for receipt in sorted((r for r in receipts if r), key=lambda r: len(r.get('attempt_ids', [])), reverse=True):
        attempt_ids = set(receipt.get('attempt_ids') or [])
        if attempt_ids and attempt_ids <= ids:
            continue
        if attempt_ids & ids:
            raise ValueError('overlapping_receipt_groups')
        selected.append(receipt)
        ids.update(attempt_ids)
    if not selected:
        return None
    complete = all(r.get('usage_complete') for r in selected)
    known = sum(r.get('known_tokens', r.get('total_tokens') or 0) for r in selected)
    return {'total_tokens': known if complete else None, 'known_tokens': known,
            **{key + '_tokens': sum(r.get(key + '_tokens', 0) or 0 for r in selected) for key in RATE_KEYS},
            'charged_credits': str(sum((money(r.get('charged_credits') or 0) for r in selected), money(0))),
            'calls': sum(r.get('calls', 0) for r in selected), 'attempt_ids': sorted(ids),
            'pending': any(r.get('pending') for r in selected), 'usage_complete': complete}


def release_stale_holds():
    """Abandoned attempts expire after 30 minutes; refund any historical hold.

    Late completions cannot re-debit a released attempt. Keep usage for audit.
    The worker and the admin action share this bounded, idempotent operation.
    """
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""SELECT id, usage FROM qd_ai_meter_attempts WHERE state IN ('running','unknown')
                       AND updated_at < NOW() - INTERVAL '30 minutes' ORDER BY updated_at LIMIT 100""")
        rows = cur.fetchall()
    return sum(bool(settle({'id': str(row['id']), 'usage': row['usage']}, False, release_unknown=True))
               for row in rows)
