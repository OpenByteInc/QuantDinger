"""Per-owner diagnostics. Process heartbeats and AI availability have different clocks."""
import logging

from app.utils.db_postgres import get_pg_connection

logger = logging.getLogger(__name__)

# One batched, owner-scoped read. Historical gaps must remain visible after a worker restarts.
HEALTH_SQL = """
WITH owned AS (
    SELECT id, user_id FROM qd_strategies_trading
    WHERE id=ANY(%s) AND user_id=%s AND jsonb_typeof(trading_config->'ai_investment')='object'
), recent AS (
    SELECT t.id, e.* FROM owned t
    CROSS JOIN LATERAL (
        SELECT DISTINCT ON (payload_json->>'cycle') payload_json->>'state' AS state,
               payload_json->>'issue' AS issue, payload_json->'audit'->>'cohort' AS cohort,
               payload_json->'audit'->'sessions'->>'lagging' AS lagging,
               (payload_json->>'at')::timestamptz AS at
        FROM (
            SELECT e.payload_json FROM strategy_runtime_events e JOIN strategy_runs r
              ON r.id=e.strategy_run_id AND r.user_id=t.user_id AND r.strategy_id=t.id
            WHERE e.strategy_id=t.id AND e.event_type='ai_investment_review'
            ORDER BY e.id DESC LIMIT 100
        ) src ORDER BY payload_json->>'cycle',(payload_json->>'state'='discarded') DESC
    ) e
), history AS (
    SELECT *, max(at) FILTER (WHERE state='ready') OVER (PARTITION BY id) AS success
    FROM recent
), decisions AS (
    SELECT id,max(success) AS success,max(at) AS last_review,
           count(*) FILTER (WHERE state='failed' AND (success IS NULL OR at>success)) AS failures,
           (array_agg(issue ORDER BY at DESC) FILTER (WHERE state='failed'))[1] AS issue,
           (array_agg(cohort ORDER BY at DESC))[1] AS cohort,
           (array_agg(lagging ORDER BY at DESC))[1] AS lagging
    FROM history GROUP BY id
)
SELECT t.id,d.success,d.last_review,d.failures,d.issue,d.cohort,d.lagging,
       h.gap_start,h.gap_end,h.gap_minutes,l.lost,l.quote_warning,l.recovery,
       o.recent_failed,o.rate_limits,o.delayed
FROM owned t LEFT JOIN decisions d ON d.id=t.id
LEFT JOIN LATERAL (
    SELECT previous AS gap_start,captured_at AS gap_end,
           floor(extract(epoch FROM captured_at-previous)/60) AS gap_minutes
    FROM (SELECT captured_at,lag(captured_at) OVER (ORDER BY captured_at) AS previous
          FROM qd_strategy_equity_snapshots
          WHERE strategy_id=t.id AND user_id=t.user_id AND captured_at>now()-interval '48 hours') x
    WHERE captured_at-previous>interval '15 minutes'
    ORDER BY captured_at DESC LIMIT 1
) h ON TRUE
LEFT JOIN LATERAL (
    SELECT max(timestamp) FILTER (WHERE message='strategyRuntime.leaseLost') AS lost,
           max(timestamp) FILTER (WHERE starts_with(message,'Live price is stale')) AS quote_warning,
           max(timestamp) FILTER (WHERE starts_with(message,'Live price feed recovered')) AS recovery
    FROM qd_strategy_logs WHERE strategy_id=t.id AND timestamp>now()-interval '24 hours'
) l ON TRUE
LEFT JOIN LATERAL (
    SELECT count(*) FILTER (WHERE status IN ('failed','rejected')) AS recent_failed,
           count(*) FILTER (WHERE strpos(last_error,'429')>0) AS rate_limits,
           count(*) FILTER (WHERE coalesce(executed_at,now())-created_at>=interval '5 minutes'
             AND status IN ('sent','submitted','partial','partially_filled','syncing','reconciling','unknown','filled')) AS delayed
    FROM pending_orders WHERE strategy_id=t.id AND user_id=t.user_id AND created_at>now()-interval '24 hours'
) o ON TRUE
"""


def _stamp(t):
    if t is None:
        return None
    return t.isoformat() + ("" if t.tzinfo else "Z")


def summary(row):
    quote = row["quote_warning"]
    stale = bool(quote and (not row["recovery"] or row["recovery"] < quote))
    return {"lastSuccess": _stamp(row["success"]), "lastReview": _stamp(row["last_review"]),
            "failed": int(row["failures"] or 0), "issue": row["issue"] if row["failures"] else None,
            "gapStart": _stamp(row["gap_start"]), "gapEnd": _stamp(row["gap_end"]),
            "gapMinutes": int(row["gap_minutes"] or 0), "leaseLost": _stamp(row["lost"]),
            "quoteWarning": _stamp(quote) if stale else None, "lateBars": int(row["lagging"] or 0),
            "brokerFailed": row["recent_failed"], "brokerLimited": row["rate_limits"],
            "delayed": row["delayed"], "cohort": row["cohort"]}


def attach(items, uid):
    ids = [int(r["id"]) for r in items if isinstance(r.get("trading_config"), dict)
           and r["trading_config"].get("ai_investment") and r.get("status") == "running"]
    if not ids or not uid:
        return
    try:
        with get_pg_connection() as db:
            cur = db.cursor()
            cur.execute(HEALTH_SQL, (ids, uid))
            results = {row["id"]: summary(row) for row in cur.fetchall()}
    except Exception:
        logger.warning("AI investment diagnostics unavailable", exc_info=True)
        results = {}
    for item in items:
        sid = int(item.get("id") or 0)
        if sid in ids:
            check = results.get(sid, {"unavailable": True})
            health = item["runtime_health"]
            health["investment"] = check
            if health.get("health") == "healthy" and any(check.get(k) for k in
                    ("failed", "quoteWarning", "lateBars", "unavailable")):
                health["health"] = "degraded"
