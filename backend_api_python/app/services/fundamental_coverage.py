"""Field-level coverage at a user-selected observation date."""
import json
import math
from datetime import date

from app.services.fundamental_data import FUNDAMENTAL_FIELDS, get_fundamental_data_service, normalize_stored_observation
from app.services.fundamental_sync import fields_for, members_for, query
from app.services.market.data_scope import canonical_equity_symbol

STALE_REPORT_AGE_DAYS = 200


def member_coverage(members, fields, as_of, source=None):
    get_fundamental_data_service().ensure_schema()
    fields = fields_for(fields)
    as_of = date.fromisoformat(str(as_of)[:10])
    rows = query('''SELECT DISTINCT ON (market,qd_equity_symbol(market,symbol)) * FROM (
        SELECT r.*, CASE WHEN v.sequence>1 THEN
            GREATEST(r.available_at,(v.observed_at AT TIME ZONE 'UTC')::date+1)
            ELSE r.available_at END AS effective_at, v.id AS revision_id
        FROM qd_fundamental_snapshots s
        LEFT JOIN LATERAL (
            SELECT id,payload,observed_at,row_number() OVER(ORDER BY id) AS sequence
            FROM qd_fundamental_revisions WHERE snapshot_id=s.id
        ) v ON TRUE
        CROSS JOIN LATERAL jsonb_populate_record(NULL::qd_fundamental_snapshots,
            COALESCE(v.payload,to_jsonb(s))) r
        WHERE qd_equity_symbol(s.market,s.symbol)=ANY(%s)
        ) observations
        WHERE effective_at<=%s AND (%s IS NULL OR source=%s)
        ORDER BY market,qd_equity_symbol(market,symbol),period_end DESC,effective_at DESC,ingested_at DESC,revision_id DESC''',
        ([canonical_equity_symbol(item['market'],item['symbol']) for item in members], as_of, source, source), True)
    found = {(r['market'], canonical_equity_symbol(r['market'],r['symbol'])): normalize_stored_observation(r) for r in rows}
    result = []
    for member in members:
        row = found.get((member['market'], canonical_equity_symbol(member['market'],member['symbol']))) or {}
        missing = []
        for field in fields:
            value = row.get(field)
            valid = isinstance(value, (float, int)) and math.isfinite(value)
            if field in {'market_cap', 'shares_outstanding'}:
                valid = valid and value > 0
            if not valid:
                missing.append(field)
        period_end = row.get('period_end')
        age_days = (as_of - period_end).days if period_end else None
        stale = age_days is not None and age_days > STALE_REPORT_AGE_DAYS
        state = 'no_data' if not row else 'stale' if stale else 'partial' if missing else 'ready'
        metadata = row.get('metadata_json') or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except (TypeError, ValueError):
                metadata = {}
        result.append(dict(market=member['market'], symbol=member['symbol'], name=member.get('name'), asset_id=member.get('asset_id'), missing=missing, stale=stale,
            age_days=age_days, stale_after_days=STALE_REPORT_AGE_DAYS, state=state,
            available_at=row.get('effective_at', row.get('available_at')), period_end=period_end, source=row.get('source'),
            availability_basis=metadata.get('availabilitySource') or 'provider_snapshot' if row else None,
            ingested_at=row.get('ingested_at'), ready=state == 'ready'))
    return result


def coverage_for(user_id, universe_id, fields=None, as_of=None, mode=None):
    fields = fields_for(fields)
    members = members_for(user_id, universe_id)
    source = 'yfinance_quarterly' if mode == 'history' else None
    rows = member_coverage(members, fields, as_of or date.today(), source=source)
    return dict(as_of=str(as_of or date.today()), fields=fields, acceptance_fields=fields,
        collected_fields=list(FUNDAMENTAL_FIELDS), available_fields=list(FUNDAMENTAL_FIELDS),
        stale_after_days=STALE_REPORT_AGE_DAYS, total=len(rows),
        ready=sum(item['ready'] for item in rows), items=rows)
