"""Read-only credit statement; the underlying wallet ledger remains immutable."""
from datetime import timezone

from app.utils.db import get_db_connection


def credit_statement(user_id, page=1, page_size=20, *, spending_only=False):
    page = max(1, int(page))
    page_size = min(100, max(1, int(page_size)))
    # Only complete, tenant-owned reservation lifecycles can be consolidated.
    # Orphaned or inconsistent historical entries remain visible individually.
    query = """
        WITH ledger AS (
            SELECT * FROM qd_credits_log WHERE user_id = ?
        ), merged AS (
            SELECT MIN(l.id) AS id, a.id::text AS reference_id,
                   SUM(l.amount) AS amount, a.model AS remark,
                   a.state, COALESCE(a.updated_at, MAX(l.created_at)) AS created_at
            FROM ledger l
            JOIN qd_ai_meter_attempts a ON a.id::text = l.reference_id
            JOIN qd_ai_meter_runs r ON r.id = a.run_id AND r.user_id = l.user_id
            WHERE l.feature = 'ai_tokens' AND l.action IN ('ai_hold', 'ai_release')
            GROUP BY a.id
            HAVING COUNT(*) FILTER (WHERE l.action = 'ai_hold') = 1
               AND COUNT(*) FILTER (WHERE l.action = 'ai_release') <= 1
               AND SUM(l.amount) FILTER (WHERE l.action = 'ai_hold') = -a.reserved
               AND (
                   (a.state IN ('running', 'unknown') AND SUM(l.amount) = -a.reserved)
                   OR (a.state IN ('settled', 'failed', 'released')
                       AND SUM(l.amount) = -a.charged)
               )
        ), statement_rows AS (
            SELECT id,
                   CASE WHEN state IN ('running', 'unknown') THEN 'ai_pending'
                        WHEN amount = 0 THEN 'ai_no_charge' ELSE 'ai_charge' END AS action,
                   amount, NULL::numeric AS balance_after, 'ai_tokens'::text AS feature,
                   reference_id, remark, created_at, state
            FROM merged
            UNION ALL
            SELECT l.id, l.action, l.amount, l.balance_after, l.feature,
                   l.reference_id, l.remark, l.created_at, NULL::text AS state
            FROM ledger l
            WHERE NOT (l.feature = 'ai_tokens' AND l.action IN ('ai_hold', 'ai_release')
                       AND EXISTS (SELECT 1 FROM merged m WHERE m.reference_id = l.reference_id))
               OR l.feature IS NULL OR l.action IS NULL
        ), entries AS (
            SELECT * FROM statement_rows
            WHERE NOT ? OR (amount < 0 AND action IN
                ('ai_charge', 'consume', 'indicator_purchase', 'membership_purchase'))
        ), totals AS (
            SELECT COUNT(*) AS total FROM entries
        ), bounds AS (
            SELECT total, LEAST(?, GREATEST(1, (total + ? - 1) / ?)) AS page FROM totals
        )
        SELECT e.*, b.total, b.page, run.feature AS usage_feature
        FROM bounds b LEFT JOIN LATERAL (
            SELECT * FROM entries ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ((b.page - 1) * ?)
        ) e ON TRUE
        LEFT JOIN qd_ai_meter_attempts attempt ON attempt.id = CASE
            WHEN ? AND e.action = 'ai_charge'
                AND e.reference_id ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
            THEN e.reference_id::uuid END
        LEFT JOIN qd_ai_meter_runs run ON run.id = attempt.run_id AND run.user_id = ?
        ORDER BY e.created_at DESC, e.id DESC
    """
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(query, (int(user_id), spending_only, page, page_size, page_size,
                                page_size, page_size, spending_only, int(user_id)))
            rows = cur.fetchall()
        finally:
            cur.close()
    total = int(rows[0]['total'])
    current = int(rows[0]['page'])
    items = []
    for row in rows:
        if row['id'] is None:
            continue
        item = {key: value for key, value in dict(row).items() if key not in ('total', 'page')}
        usage_feature = item.pop('usage_feature', None)
        if usage_feature:
            item['feature'] = usage_feature
        for key in ('amount', 'balance_after'):
            if item[key] is not None:
                item[key] = format(item[key], '.6f')
        date = item['created_at']
        if date is not None:
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            item['created_at'] = date.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')
        items.append(item)
    return {'items': items, 'total': total, 'page': current, 'page_size': page_size,
            'total_pages': (total + page_size - 1) // page_size}
