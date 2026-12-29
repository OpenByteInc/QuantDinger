"""Typed, owner-only order outcomes. Never infer a fill from a proposed allocation."""
import json
import re

from app.services.strategy_runtime.events import append_runtime_event
from app.utils.strategy_runtime_logs import append_strategy_log

DEFERRED_REASONS = {
    "removed_from_pool", "no_live_quote", "direction_changed", "review_price_changed",
    "identityConflict", "tradeFloor", "feeReserve", "insufficient_history",
    "below_board_lot", "insufficient_cash", "position_cap", "lotUnavailable",
}
REJECTION_REASONS = {
    "authorization", "localCheck", "invalidated", "noIntent", "minNotional", "reductionsOnly",
    "inactive", "marketClosed", "direction", "ownership", "lotUnavailable", "lotChanged",
    "lotSize", "budget", "inflight", "circuit", "exitCooldown", "entryBlocked", "queueUnavailable",
}


def record_deferred(cur, sid, run, cycle, skipped):
    """Persist in the allocation transaction, including a partially executable plan."""
    cur.execute("""INSERT INTO strategy_runtime_events
                   (strategy_run_id,strategy_id,event_type,severity,message,payload_json,created_at)
                   SELECT %s,%s,'ai_order_deferred','info','',item,NOW()
                   FROM jsonb_array_elements(%s::jsonb) item""",
                (run, sid, json.dumps([dict(cycle=cycle, symbol=k, reason=reason) for k, reason in skipped])))


def rejection(sid, run, ref, symbol, reason):
    match = re.fullmatch(r"ai-([0-9a-f]{32})-[0-9]+", str(ref))
    if not match:
        return
    if reason not in REJECTION_REASONS:
        reason = "localCheck"
    append_runtime_event(strategy_id=sid, strategy_run_id=run, event_type="ai_order_rejected",
                         severity="warning", payload={"cycle": match[1], "ref": ref, "symbol": symbol, "reason": reason})
    append_strategy_log(sid, "warning", f"AI order not submitted: {symbol} ({reason}) #{match[1][-8:]}")


def failure_category(message):
    text = str(message or "")
    if "secondAuthRequired" in text or "unlockRequired" in text or "passwordRejected" in text:
        return "authorization"
    if "429" in text or "readThrottled" in text:
        return "rateLimit"
    if "belowBoardLot" in text:
        return "lotSize"
    if "positionOwnership" in text:
        return "ownership"
    return "rejected"


def outcomes(cur, uid, sid, cycles, *, legacy_cycles=()):
    keys = [key for key in cycles if re.fullmatch(r"[0-9a-f]{32}", str(key))]
    if not keys:
        return {}
    cur.execute("""
        WITH owned AS (
            SELECT id,user_id FROM strategy_runs WHERE strategy_id=%s AND user_id=%s
        ), orders AS (
            SELECT split_part(i.client_order_id,'-',2) AS cycle, i.symbol,
                   COALESCE(p.status,i.status) AS status,p.last_error,p.filled,p.avg_price,
                   EXTRACT(EPOCH FROM COALESCE(p.executed_at,p.updated_at)-p.created_at) AS seconds
              FROM strategy_order_intents i JOIN owned r ON r.id=i.strategy_run_id
              LEFT JOIN pending_orders p ON p.order_intent_id=i.id AND p.strategy_id=i.strategy_id
                   AND p.strategy_run_id=r.id AND p.user_id=%s
             WHERE i.strategy_id=%s AND i.client_order_id ~ '^ai-[0-9a-f]{32}-[0-9]+$'
               AND split_part(i.client_order_id,'-',2)=ANY(%s)
               AND (p.id IS NOT NULL OR NOT EXISTS (
                   SELECT 1 FROM strategy_runtime_events e WHERE e.strategy_run_id=r.id
                     AND e.strategy_id=i.strategy_id AND e.event_type='ai_order_rejected'
                     AND e.payload_json->>'ref'=i.client_order_id))
        )
        SELECT * FROM orders
        UNION ALL
        SELECT e.payload_json->>'cycle',e.payload_json->>'symbol',
               CASE WHEN e.event_type='ai_order_deferred' THEN 'deferred' ELSE 'notSubmitted' END,
               e.payload_json->>'reason',NULL,NULL,NULL
          FROM strategy_runtime_events e JOIN owned r ON r.id=e.strategy_run_id
         WHERE e.strategy_id=%s AND e.event_type IN ('ai_order_rejected','ai_order_deferred')
           AND e.payload_json->>'cycle'=ANY(%s)
           AND NOT EXISTS (SELECT 1 FROM strategy_order_intents i JOIN pending_orders p
                   ON p.order_intent_id=i.id AND p.strategy_id=i.strategy_id AND p.strategy_run_id=r.id
                WHERE i.strategy_run_id=r.id AND i.strategy_id=e.strategy_id AND p.user_id=r.user_id
                  AND i.client_order_id=e.payload_json->>'ref' AND e.event_type='ai_order_rejected')
        UNION ALL
        SELECT e.payload_json->>'cycle', leg.target->>0, 'notSubmitted',
               COALESCE(s.state_json->'orderStatuses'->('ai-'||(e.payload_json->>'cycle')||'-'||(leg.idx-1))
                        ->>'rejection_reason','localCheck'), NULL,NULL,NULL
          FROM strategy_runtime_events e JOIN owned r ON r.id=e.strategy_run_id
          JOIN strategy_runtime_state s ON s.strategy_run_id=r.id AND s.strategy_id=e.strategy_id
               AND s.state_key='strategy_v2_session'
          CROSS JOIN LATERAL jsonb_array_elements(
              CASE WHEN jsonb_typeof(e.payload_json->'targets')='array'
                   THEN e.payload_json->'targets' ELSE '[]'::jsonb END
          ) WITH ORDINALITY leg(target,idx)
         WHERE e.strategy_id=%s AND e.event_type='ai_investment_review'
           AND e.payload_json->>'cycle'=ANY(%s) AND e.payload_json->>'state'='ready'
           AND s.state_json->'orderStatuses'->('ai-'||(e.payload_json->>'cycle')||'-'||(leg.idx-1))
               ->>'status'='rejected'
           AND NOT EXISTS (SELECT 1 FROM strategy_order_intents i WHERE i.strategy_id=e.strategy_id
               AND i.strategy_run_id=r.id AND i.client_order_id='ai-'||(e.payload_json->>'cycle')||'-'||(leg.idx-1))
           AND NOT EXISTS (SELECT 1 FROM strategy_runtime_events x WHERE x.strategy_id=e.strategy_id
               AND x.strategy_run_id=r.id AND x.event_type='ai_order_rejected'
               AND x.payload_json->>'cycle'=e.payload_json->>'cycle'
               AND x.payload_json->>'symbol'=leg.target->>0)
    """, (sid, uid, uid, sid, keys, sid, keys, sid, keys))
    grouped, deferred = {}, {}
    for row in cur.fetchall():
        status = row["status"]
        if status == "deferred":
            deferred[row["cycle"], row["symbol"]] = row["last_error"]
            continue
        if status == "notSubmitted":
            reason = row["last_error"]
            if reason not in REJECTION_REASONS:
                reason = "localCheck"
        elif status == "ai_rejected":
            status, reason = "notSubmitted", "entryBlocked"
        elif status in ("rejected", "error", "failed", "cancelled", "canceled", "expired"):
            reason = failure_category(row["last_error"])
        else:
            reason = None
        item = dict(symbol=row["symbol"], status=status, reason=reason,
                    filled=float(row["filled"] or 0), price=float(row["avg_price"] or 0))
        if row["seconds"] is not None and row["seconds"] >= 300:
            item["delay_seconds"] = int(row["seconds"])
        grouped.setdefault(row["cycle"], []).append(item)
    legacy = [k for k in keys if k in legacy_cycles]
    if legacy:
        for cycle, symbol, reason in _legacy_deferrals(cur, sid, uid, legacy):
            if reason == "lotSize":
                for item in grouped.get(cycle, []):
                    if (item["symbol"] == symbol and item["status"] == "notSubmitted"
                            and item["reason"] == "localCheck"):
                        item["reason"] = reason
                continue
            deferred.setdefault((cycle, symbol), reason)
    for (cycle, symbol), reason in deferred.items():
        if reason not in DEFERRED_REASONS or not symbol:
            continue
        entries = grouped.setdefault(cycle, [])
        if not any(o["symbol"].split(":")[-1] == symbol.split(":")[-1] for o in entries):
            entries.append(dict(symbol=symbol, status="deferred", reason=reason, filled=0., price=0.))
    return grouped


def _legacy_deferrals(cur, sid, uid, keys):
    """Old logs had no cycle. Require a unique matching target within its five-minute validity."""
    cur.execute("""
        WITH reviews AS (
            SELECT e.payload_json->>'cycle' AS cycle, e.payload_json->'targets' AS targets,
                   (e.payload_json->>'at')::timestamptz AT TIME ZONE 'UTC' AS requested
              FROM strategy_runtime_events e JOIN strategy_runs r ON r.id=e.strategy_run_id
             WHERE e.strategy_id=%s AND r.strategy_id=e.strategy_id AND r.user_id=%s
               AND e.event_type='ai_investment_review' AND e.payload_json->>'state'='ready'
               AND jsonb_typeof(e.payload_json->'targets')='array'
               AND e.payload_json->>'at' IS NOT NULL
        ), logs AS (
            SELECT l.id, l.timestamp, split_part(part,'=',1) AS symbol, split_part(part,'=',2) AS reason
              FROM qd_strategy_logs l
             CROSS JOIN LATERAL unnest(string_to_array(substr(l.message,length('AI targets deferred: ')+1),', ')) part
             WHERE l.strategy_id=%s AND starts_with(l.message,'AI targets deferred: ')
               AND part NOT LIKE '%%=%%=%%' AND split_part(part,'=',2)<>'lotSize'
            UNION ALL
            SELECT id, timestamp, 'HKStock:' || split_part(split_part(message,'symbol=',2),',',1), 'lotSize'
              FROM qd_strategy_logs WHERE strategy_id=%s
               AND starts_with(message,'brokerAccounts.forthright.belowBoardLot:symbol=')
        ), matches AS (
            SELECT l.id, p.cycle, l.symbol, l.reason,
                   count(*) OVER (PARTITION BY l.id,l.symbol) AS possible
              FROM reviews p JOIN logs l ON l.timestamp>=p.requested AND l.timestamp<p.requested+INTERVAL '5 minutes'
             CROSS JOIN LATERAL jsonb_array_elements(p.targets) leg
             WHERE l.symbol=leg->>0
               AND EXISTS (SELECT 1 FROM reviews x WHERE x.cycle=ANY(%s)
                           AND l.timestamp>=x.requested AND l.timestamp<x.requested+INTERVAL '5 minutes')
        )
        SELECT cycle,symbol,min(reason) AS reason FROM matches WHERE possible=1 AND cycle=ANY(%s)
         GROUP BY cycle,symbol HAVING count(*)=1
    """, (sid, uid, sid, sid, keys, keys))
    return [(r["cycle"], r["symbol"], r["reason"]) for r in cur.fetchall()]


def needs_reassessment(cur, sid, run, cycle):
    """Only reconsider terminal outcomes. In-flight and unknown submissions stay fenced."""
    cur.execute("""
        SELECT 1 FROM strategy_order_intents i LEFT JOIN pending_orders p
          ON p.order_intent_id=i.id AND p.strategy_id=i.strategy_id AND p.strategy_run_id=i.strategy_run_id
         WHERE i.strategy_id=%s AND i.strategy_run_id=%s AND starts_with(i.client_order_id,%s)
           AND (COALESCE(p.status,i.status) IN ('failed','rejected','ai_rejected','cancelled','canceled','expired','error')
                OR (p.status='filled' AND p.executed_at-p.created_at>=INTERVAL '5 minutes'))
        UNION ALL
        SELECT 1 FROM strategy_runtime_events
         WHERE strategy_id=%s AND strategy_run_id=%s AND event_type='ai_order_rejected'
           AND payload_json->>'cycle'=%s LIMIT 1
    """, (sid, run, "ai-" + cycle + "-", sid, run, cycle))
    return bool(cur.fetchone())
