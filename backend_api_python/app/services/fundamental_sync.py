"""Persistent market fundamental jobs; external IO never holds a DB connection."""
import json
import uuid
from collections import Counter
from app.services.fundamental_data import FUNDAMENTAL_FIELDS, get_fundamental_data_service
from app.services.universe import get_universe_service
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.services.market.data_scope import MARKETS, eligible_sync_item, scope_members
from app.observability.market import market_read, failure_reason

logger = get_logger(__name__)
DEFAULT_FIELDS = list(FUNDAMENTAL_FIELDS)


def query(sql, params=(), many=False):
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(sql, params)
            returns_rows = sql.lstrip().upper().startswith('SELECT') or 'RETURNING' in sql.upper()
            rows = (cur.fetchall() if many else cur.fetchone()) if returns_rows else None
            db.commit()
            return rows
        finally:
            cur.close()


def fields_for(raw=None):
    values = raw if raw is not None else DEFAULT_FIELDS
    if not isinstance(values, list) or not values or any(value not in FUNDAMENTAL_FIELDS for value in values):
        raise ValueError('fundamentalSync.invalidFields')
    return sorted(set(values))


def members_for(user_id, universe_id):
    members = get_universe_service().resolve_members(user_id, universe_id)
    members = list({(m['market'], m['symbol']): m for m in members}.values())
    if not members or len(members) > 5000 or any(m['market'] not in {'USStock', 'HKStock', 'CNStock'} for m in members):
        raise ValueError('fundamentalSync.unsupportedUniverse')
    return members


def start_job(user_id, universe_id=None, mode='history', fields=None, retry_job=None, incremental=True, *, market=None, auto_update=False, stored_only=False, include_new=True):
    if not all(isinstance(value,bool) for value in (incremental,auto_update,include_new)):
        raise ValueError('fundamentalSync.invalidPolicy')
    fields = fields_for(fields)
    members = scope_members(user_id, universe_id, market)
    if market and not members:
        raise ValueError('fundamentalSync.emptyCatalogue')
    if stored_only and market:
        from app.services.market.data_scope import canonical_equity_symbol
        stored = query('SELECT DISTINCT symbol FROM qd_fundamental_snapshots WHERE market=%s', (market,), True)
        symbols = {canonical_equity_symbol(market,row['symbol']) for row in stored}
        members = [m for m in members if canonical_equity_symbol(market,m['symbol']) in symbols]
        if not members:
            return dict(started=False,job_id=None,empty=True)
    scope_column, scope_value = ('scope_market', market) if market else ('universe_id', universe_id)
    if retry_job:
        previous = query(f'SELECT * FROM qd_fundamental_sync_jobs WHERE id=%s AND {scope_column}=%s', (retry_job, scope_value))
        if not previous or previous['status'] in {'queued', 'running'}:
            raise ValueError('fundamentalSync.invalidRetry')
        mode, fields = previous['mode'], previous['fields_json']
        failed = query("SELECT market,symbol FROM qd_fundamental_sync_items WHERE job_id=%s AND status='failed'", (retry_job,), True)
        identities = {(item['market'], item['symbol']) for item in failed}
        members = [item for item in members if (item['market'], item['symbol']) in identities]
        if not members:
            raise ValueError('fundamentalSync.invalidRetry')
    if mode not in {'history', 'current'} or (mode == 'history' and (market == 'CNStock' or any(m['market'] not in {'USStock', 'HKStock'} for m in members))):
        raise ValueError('fundamentalSync.unsupportedMode')
    skipped = 0
    policy = 'retry' if retry_job else 'incremental' if incremental else 'full'
    if incremental and not retry_job:
        from app.services.fundamental_refresh import due_members
        selected = due_members(members, fields, mode)
        skipped = len(members) - len(selected)
        members = selected
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(f'''INSERT INTO qd_fundamental_sync_jobs({scope_column},user_id,mode,fields_json,refresh_policy,skipped_count)
                VALUES (%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT DO NOTHING RETURNING id''',
                (scope_value, user_id, mode, json.dumps(fields), policy, skipped))
            row = cur.fetchone()
            if not row:
                cur.execute(f"SELECT id FROM qd_fundamental_sync_jobs WHERE {scope_column}=%s AND status IN ('queued','running')", (scope_value,))
                return dict(started=False, job_id=cur.fetchone()['id'])
            cur.execute('''INSERT INTO qd_fundamental_sync_items(job_id,market,symbol)
                SELECT %s,m.market,m.symbol FROM jsonb_to_recordset(%s::jsonb) AS m(market text,symbol text)''',
                (row['id'], json.dumps([dict(market=m['market'], symbol=m['symbol']) for m in members])))
            if not members:
                cur.execute("UPDATE qd_fundamental_sync_jobs SET status='complete' WHERE id=%s", (row['id'],))
            if auto_update:
                cur.execute(f'''INSERT INTO qd_fundamental_sync_schedules({scope_column},user_id,enabled,mode,fields_json,next_at,include_new)
                    VALUES(%s,%s,true,%s,%s::jsonb,%s,%s) ON CONFLICT({scope_column}) DO UPDATE SET
                    enabled=true,user_id=EXCLUDED.user_id,mode=EXCLUDED.mode,fields_json=EXCLUDED.fields_json,
                    next_at=EXCLUDED.next_at,include_new=EXCLUDED.include_new''', (scope_value,user_id,mode,json.dumps(fields),next_update(market),include_new))
            db.commit()
            return dict(started=True, job_id=row['id'])
        finally:
            cur.close()


def next_update(market=None):
    from datetime import datetime, timezone, timedelta
    if market:
        from app.services.market_schedule import next_rebalance_run
        return next_rebalance_run(market,'daily',data_delay_minutes=60)
    return (datetime.now(timezone.utc)+timedelta(days=1)).replace(tzinfo=None)


def set_schedule(user_id, universe_id, enabled, mode='history', fields=None, *, market=None, include_new=False):
    members = scope_members(user_id, universe_id, market)
    scope_column, scope_value = ('scope_market', market) if market else ('universe_id', universe_id)
    if mode not in {'history', 'current'} or (mode == 'history' and (market == 'CNStock' or any(m['market'] not in {'USStock', 'HKStock'} for m in members))):
        raise ValueError('fundamentalSync.unsupportedMode')
    if not isinstance(enabled, bool) or not isinstance(include_new,bool):
        raise ValueError('fundamentalSync.invalidSchedule')
    query(f'''INSERT INTO qd_fundamental_sync_schedules({scope_column},user_id,enabled,mode,fields_json,next_at,include_new)
        VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s) ON CONFLICT({scope_column}) DO UPDATE SET
        user_id=EXCLUDED.user_id,enabled=EXCLUDED.enabled,mode=EXCLUDED.mode,fields_json=EXCLUDED.fields_json,
        next_at=EXCLUDED.next_at,include_new=EXCLUDED.include_new RETURNING id''', (scope_value, user_id, enabled, mode, json.dumps(fields_for(fields)),next_update(market),include_new))


def enqueue_scheduled():
    rows = query('''UPDATE qd_fundamental_sync_schedules SET next_at=NOW()+INTERVAL '10 minutes'
        WHERE enabled AND scope_market IS NOT NULL AND next_at <= NOW() RETURNING *''', many=True) or []
    for row in rows:
        try:
            result = start_job(row['user_id'], row['universe_id'], row['mode'], row['fields_json'], market=row.get('scope_market'),stored_only=not row.get('include_new',False))
            if result['started'] or result.get('empty'):
                query('UPDATE qd_fundamental_sync_schedules SET next_at=%s WHERE id=%s', (next_update(row.get('scope_market')),row['id']))
        except Exception:
            logger.exception('Fundamental market scheduled enqueue failed market=%s', row.get('scope_market'))
            query("UPDATE qd_fundamental_sync_schedules SET next_at=NOW()+INTERVAL '10 minutes' WHERE id=%s", (row['id'],))


def run_one():
    query("""UPDATE qd_fundamental_sync_items SET status=CASE WHEN attempts>=3 THEN 'failed' ELSE 'pending' END,
        token=NULL,error='fundamentalSync.interrupted',retry_at=NOW(),updated_at=NOW()
        WHERE status='running' AND lease_until < NOW()""")
    token = uuid.uuid4().hex
    row = query('''UPDATE qd_fundamental_sync_items SET status='running',attempts=attempts+1,
        token=%s,lease_until=NOW()+INTERVAL '5 minutes',updated_at=NOW()
        WHERE id=(SELECT i.id FROM qd_fundamental_sync_items i JOIN qd_fundamental_sync_jobs j ON j.id=i.job_id
            WHERE i.status='pending' AND i.retry_at<=NOW() AND j.status IN ('queued','running')
            ORDER BY j.updated_at,i.id FOR UPDATE OF i SKIP LOCKED LIMIT 1) RETURNING *''', (token,))
    if not row:
        finish_jobs()
        return False
    job = query("UPDATE qd_fundamental_sync_jobs SET status='running',updated_at=NOW() WHERE id=%s AND status IN ('queued','running') RETURNING *", (row['job_id'],))
    if not job:
        return False
    error = ''
    error_detail = ''
    if not eligible_sync_item(row['market'], row['symbol'], job.get('scope_market')):
        # Jobs created before the catalogue filter may still be queued.
        query("""UPDATE qd_fundamental_sync_items SET status='failed',error='fundamentalSync.marketMismatch',
            error_detail='',token=NULL,lease_until=NULL,updated_at=NOW() WHERE id=%s AND token=%s""",
            (row['id'], token))
        finish_jobs()
        return True
    try:
        service = get_fundamental_data_service()
        method = service.sync_history if job['mode'] == 'history' else service.sync_current
        market_read('yfinance' if job['mode'] == 'history' else row['market'], 'fundamental_sync',
                    lambda: method(market=row['market'], symbol=row['symbol']))
    except Exception as exc:
        logger.exception('Fundamental sync failed job=%s market=%s symbol=%s', row['job_id'], row['market'], row['symbol'])
        error = 'fundamentalSync.providerFailed'
        error_detail = f'{type(exc).__name__}: {exc}'[:500]
        if failure_reason(exc) == 'rate_limited':
            from app.services.market.provider_gate import defer
            defer()
    status = ('failed' if row['attempts'] >= 3 else 'pending') if error else 'success'
    query('''UPDATE qd_fundamental_sync_items SET status=%s,error=%s,error_detail=%s,token=NULL,lease_until=NULL,
        retry_at=NOW()+INTERVAL '60 seconds',updated_at=NOW() WHERE id=%s AND token=%s''',
        (status, error, error_detail, row['id'], token))
    finish_jobs()
    return True


def finish_jobs():
    query('''UPDATE qd_fundamental_sync_jobs j SET status=CASE
        WHEN NOT EXISTS(SELECT 1 FROM qd_fundamental_sync_items i WHERE i.job_id=j.id AND i.status='failed') THEN 'complete'
        WHEN EXISTS(SELECT 1 FROM qd_fundamental_sync_items i WHERE i.job_id=j.id AND i.status='success') THEN 'partial'
        ELSE 'failed' END,updated_at=NOW()
        WHERE j.status IN ('queued','running') AND NOT EXISTS(
            SELECT 1 FROM qd_fundamental_sync_items i WHERE i.job_id=j.id AND i.status IN ('pending','running'))''')


def status_for(user_id, universe_id):
    members_for(user_id, universe_id)
    job = query('SELECT * FROM qd_fundamental_sync_jobs WHERE universe_id=%s ORDER BY id DESC LIMIT 1', (universe_id,))
    if job:
        job['items'] = query('SELECT market,symbol,status,attempts,error,error_detail,updated_at FROM qd_fundamental_sync_items WHERE job_id=%s ORDER BY id', (job['id'],), True)
    schedule = query('SELECT enabled,mode,fields_json,next_at FROM qd_fundamental_sync_schedules WHERE universe_id=%s', (universe_id,))
    return dict(job=job, schedule=schedule)


def market_status(user_id, market, fields=None, as_of=None, mode=None, page=1, page_size=20, only_missing=False):
    from datetime import date
    from app.services.fundamental_coverage import member_coverage, STALE_REPORT_AGE_DAYS
    members = scope_members(user_id, market=market)
    fields = fields_for(fields)
    day = date.fromisoformat(str(as_of)) if as_of else date.today()
    rows = member_coverage(members, fields, day, source='yfinance_quarterly' if mode == 'history' else None)
    counts = {state: sum(r['state'] == state for r in rows) for state in ('ready', 'partial', 'stale', 'no_data')}
    missing_fields = Counter(field for row in rows if row['state'] == 'partial' for field in row['missing'])
    selected = [r for r in rows if not only_missing or not r['ready']]
    page, page_size = max(1, int(page)), min(100, max(1, int(page_size)))
    coverage = dict(as_of=str(day), total=len(rows), ready=counts['ready'], counts=counts,
                    partial_missing_fields=dict(missing_fields),
                    filtered_total=len(selected), page=page, page_size=page_size,
                    items=selected[(page-1)*page_size:page*page_size], collected_fields=DEFAULT_FIELDS,
                    stale_after_days=STALE_REPORT_AGE_DAYS)
    job = market_progress(market)
    if job and job['counts'].get('failed'):
        eligible = {item['symbol'] for item in members}
        failed = query("""SELECT symbol FROM qd_fundamental_sync_items
            WHERE job_id=%s AND status='failed'""", (job['id'],), True)
        job['retryable_failed'] = sum(row['symbol'] in eligible for row in failed)
        for item in job['items']:
            item['out_of_scope'] = item['symbol'] not in eligible
    schedule = query('SELECT enabled,mode,fields_json,next_at,include_new FROM qd_fundamental_sync_schedules WHERE scope_market=%s', (market,))
    return dict(job=job, schedule=schedule, coverage=coverage)


def market_progress(market):
    if market not in MARKETS:
        raise ValueError('marketData.unsupportedScope')
    job = query('SELECT * FROM qd_fundamental_sync_jobs WHERE scope_market=%s ORDER BY id DESC LIMIT 1', (market,))
    if job:
        totals = query('SELECT status,COUNT(*) AS count FROM qd_fundamental_sync_items WHERE job_id=%s GROUP BY status', (job['id'],), True)
        job['counts'] = {r['status']: r['count'] for r in totals}
        job['total'] = sum(job['counts'].values())
        job['items'] = query("SELECT market,symbol,status,attempts,error,error_detail FROM qd_fundamental_sync_items WHERE job_id=%s AND status='failed' ORDER BY id LIMIT 100", (job['id'],), True)
    return job


def cancel_market(market):
    if market not in MARKETS:
        raise ValueError('marketData.unsupportedScope')
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute("UPDATE qd_fundamental_sync_jobs SET status='cancelled',updated_at=NOW() WHERE scope_market=%s AND status IN ('queued','running') RETURNING id", (market,))
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE qd_fundamental_sync_items SET status='cancelled',token=NULL,lease_until=NULL WHERE job_id=%s AND status IN ('pending','running')", (row['id'],))
            db.commit()
        finally:
            cur.close()
