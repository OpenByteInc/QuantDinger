"""Owner-only AI investing receipts, including retries and reviews without trades."""
import json

from app.services.strategy_runtime.events import append_runtime_event
from app.utils.db_postgres import get_pg_connection

PAGE_SIZE = 10


def _issue(failure):
    """Expose categories only. Never publish exceptions, provider payloads or billing details."""
    if failure == "authorization_required":
        return "authorization"
    if failure == "output_limit":
        return "outputLimit"
    if failure == "below_board_lot":
        return "lotSize"
    if failure == "outside_universe":
        return "scope"
    if failure == "overallocated":
        return "budget"
    if failure == "meter_input_limit":
        return "inputLimit"
    if failure == "MeteringError" or str(failure).startswith("meter_"):
        return "meter"
    if failure == "LLMAPIError_429":
        return "modelRateLimit"
    if str(failure).startswith("LLMAPIError"):
        return "provider"
    if failure in ("review_expired", "TimeoutError"):
        return "timeout"
    if failure in ("duplicate_field", "research_budget", "ambiguous_action", "incomplete_plan",
                   "unknown_topic", "invalid_query", "invalid_queries",
                   "invalid_watch", "invalid_watch_value", "invalid_level", "unmatched_plan", "duplicate_target",
                   "invalid_target_pct", "invalid_review_minutes", "invalid_drawdown_pct",
                   "invalid_plan", "missing_plan", "invalid_number", "missing_rationale", "JSONDecodeError"):
        return "invalidPlan"
    return None


def _review_details(decision):
    return {
        "issue": _issue(decision.get("failure")),
        "watch": decision.get("watch") or {},
        "levels": decision.get("price_levels") or {},
        "lotSkipped": [key for key, reason in decision.get("deferred", []) if reason == "below_board_lot"],
        "blocked": [[key, reason] for key, reason in decision.get("deferred", [])
                    if reason in {"no_live_quote", "removed_from_pool", "insufficient_history"}],
    }


def review_payload(cycle, row, result, state):
    """Store a compact portfolio plan, independent of sharing and the rolling model memory."""
    observation = row["observation"]
    return {
        "cycle": cycle, "at": row["requested_at"].isoformat(), "state": state,
        "per_target_receipts": True, "mode": row.get("execution_mode") or result.get("learning_mode"),
        **({"audit": result["audit"]} if result.get("audit") else {}),
        **({"learning": result["learning"]} if result.get("learning") else {}),
        **({"input_receipts": result["input_receipts"]} if result.get("input_receipts") else {}),
        **({"previous_observation": result["previous_observation"]} if result.get("previous_observation") else {}),
        "trigger": str(observation.get("trigger") or "").split(":")[0],
        "action": result.get("action"), "outlook": result.get("outlook", "")[:900],
        "rationale": result.get("rationale", []), "review_minutes": result.get("review_minutes"),
        "targets": [[t["symbol"], t["pct"]] for t in result.get("targets", [])],
        "assessment": result.get("review_of_previous"),
        "insufficient": result.get("failure") == "insufficient_credits",
        **_review_details(result),
    }


def record_review(sid, cycle, row, result, state, *, cur=None):
    payload = review_payload(cycle, row, result, state)
    if cur is not None:
        cur.execute("""INSERT INTO strategy_runtime_events
                       (strategy_run_id, strategy_id, event_type, severity, message, payload_json, created_at)
                       VALUES (%s,%s,'ai_investment_review','info','',%s,NOW())""",
                    (row["run_id"], sid, json.dumps(payload, allow_nan=False)))
        return
    append_runtime_event(strategy_id=sid, strategy_run_id=row["run_id"],
                         event_type="ai_investment_review", payload=payload)


def _decisions(cur, uid, sid, page, *, query="", action="", page_size=PAGE_SIZE):
    cur.execute("""
        WITH owned AS (
            SELECT id, user_id FROM qd_strategies_trading
            WHERE id=%s AND user_id=%s AND jsonb_typeof(trading_config->'ai_investment')='object'
        ), runs AS (
            SELECT r.id FROM strategy_runs r JOIN owned t ON t.id=r.strategy_id AND t.user_id=r.user_id
        ), saved AS (
            SELECT e.strategy_run_id, e.payload_json->>'cycle' AS cycle
              FROM strategy_runtime_events e JOIN runs r ON r.id=e.strategy_run_id
              JOIN owned t ON t.id=e.strategy_id WHERE e.event_type='ai_investment_learning'
        ), records AS (
            SELECT e.payload_json || jsonb_build_object('recorded', s.cycle IS NOT NULL) ||
                   CASE WHEN NOT jsonb_exists(e.payload_json, 'audit') AND EXISTS (
                        SELECT 1 FROM qd_strategy_logs l WHERE l.strategy_id=e.strategy_id
                          AND l.timestamp BETWEEN e.created_at AND e.created_at + interval '1 second'
                          AND starts_with(l.message,'[AI ') AND strpos(l.message,'] corrected=')>0
                   ) THEN '{"nearCorrection":true}'::jsonb ELSE '{}'::jsonb END AS plan,
                   CASE WHEN e.payload_json->>'state'='discarded' THEN 0 ELSE 1 END
                AS priority FROM strategy_runtime_events e
            JOIN runs r ON r.id=e.strategy_run_id
            LEFT JOIN saved s ON s.strategy_run_id=r.id AND s.cycle=e.payload_json->>'cycle'
            WHERE e.strategy_id=%s AND e.event_type='ai_investment_review'
            UNION ALL
            SELECT p, 2 FROM strategy_runtime_state s JOIN runs r ON r.id=s.strategy_run_id
            CROSS JOIN LATERAL jsonb_array_elements(
                CASE WHEN jsonb_typeof(s.state_json->'plans')='array' THEN s.state_json->'plans' ELSE '[]' END
            ) p WHERE s.strategy_id=%s AND s.state_key='ai_manager_reviews'
        ), unique_plans AS (
            SELECT DISTINCT ON (plan->>'cycle')
                   COALESCE(max(CASE WHEN priority=2 THEN plan::text END)
                     OVER (PARTITION BY plan->>'cycle')::jsonb,'{}'::jsonb) || plan AS plan FROM records
            WHERE plan->>'cycle' IS NOT NULL ORDER BY plan->>'cycle', priority
        ), filtered AS (
            SELECT plan FROM unique_plans
             WHERE (%s='' OR (%s='learning' AND (jsonb_exists(plan, 'learning') OR plan->'assessment'->>'lesson' IS NOT NULL
                       OR plan->'review_of_previous'->>'lesson' IS NOT NULL))
                    OR CASE WHEN plan->>'state' IN ('failed','discarded') THEN plan->>'state'
                                  ELSE plan->>'action' END = %s)
               AND (%s='' OR strpos(lower(concat_ws(' ', '#' || right(plan->>'cycle',8),
                    right(plan->>'cycle',12),plan->>'learning',plan->>'outlook',plan->>'thesis',plan->>'targets',plan->>'rationale',
                    plan->'assessment'->>'test',plan->'assessment'->>'lesson',
                    plan->'review_of_previous'->>'test',plan->'review_of_previous'->>'lesson',
                    plan->'audit'->>'proposal',plan->'audit'->'revision'->>'proposal',
                    plan->'audit'->>'nextTest',plan->>'watch',plan->>'levels',plan->>'lotSkipped')),lower(%s)) > 0)
        )
        SELECT (SELECT COUNT(*) FROM filtered) AS count, (
            SELECT jsonb_build_object('cycle',c.cycle_id,'decision',c.decision)
            FROM qd_ai_investment_cycles c JOIN runs r ON r.id=c.run_id
            WHERE c.strategy_id=owned.id
        ) AS latest, (
            SELECT jsonb_agg(d.plan ORDER BY (d.plan->>'at')::timestamptz DESC, d.plan->>'cycle') FROM (
                SELECT plan FROM filtered ORDER BY (plan->>'at')::timestamptz DESC, plan->>'cycle'
                LIMIT %s OFFSET %s
            ) d
        ) AS items FROM owned
    """, (sid, uid, sid, sid, action, action, action, query, query, page_size, (page - 1) * page_size))
    row = cur.fetchone()
    if not row:
        return None
    items = []
    latest = row.get("latest") or {}
    from app.services.ai_investment_feedback import outcomes

    targeted = [p for p in row["items"] or [] if p.get("targets")]
    execution = outcomes(cur, uid, sid, [p["cycle"] for p in targeted],
                         legacy_cycles=[p["cycle"] for p in targeted if not p.get("per_target_receipts")])
    historical = [p for p in row["items"] or [] if not p.get("audit") and (p.get("targets") or p.get("rationale"))]
    catalog = {}
    if historical:
        from app.services.ai_investment_audit import names_for
        cur.execute("SELECT trading_config->'ai_investment' AS cfg FROM qd_strategies_trading WHERE id=%s AND user_id=%s",
                    (sid, uid))
        cfg = (cur.fetchone() or {}).get("cfg") or {}
        market = cfg.get("market")
        if market in ("HKStock", "USStock", "CNStock"):
            keys = set(cfg.get("instruments") or [])
            keys.update(k for p in historical for k, _ in p.get("targets", []))
            keys.update(k for p in historical for k, _ in p.get("rationale", []))
            catalog = names_for(cur, market, keys, include_hk_issuers=True)
    for plan in row["items"] or []:
        if latest.get("cycle") == plan["cycle"] and latest.get("decision"):
            plan.update(_review_details(latest["decision"]))
        receipts = list(execution.get(plan["cycle"], []))
        recorded = {item["symbol"] for item in receipts}
        for symbol, reason in plan.get("blocked", []):
            if symbol not in recorded:
                receipts.append(dict(symbol=symbol, status="deferred", reason=reason, filled=0., price=0.))
        deferred = {item["symbol"] for item in receipts if item["status"] == "deferred"}
        audit = plan.get("audit")
        if not audit:
            from app.services.ai_investment_audit import identity_conflicts, hypothesis
            from datetime import datetime

            assessment = plan.get("assessment") or plan.get("review_of_previous")
            keys = dict.fromkeys(k for k, _ in plan.get("targets", []) + plan.get("rationale", []))
            audit = {"policy": "legacy", "nearCorrection": bool(plan.get("nearCorrection")),
                     "evidence": plan.get("evidence_status", []),
                     "nextTest": plan.get("next_test"), "timing": hypothesis(
                         assessment, datetime.fromisoformat(plan["at"])) if assessment else {},
                     "conflicts": identity_conflicts(catalog, [{"symbol": k} for k in keys],
                                                     plan.get("rationale", []), plan.get("outlook", ""))}
        items.append({
            "execution": receipts, "audit": audit,
            **({"learning": dict(plan["learning"], recorded=bool(plan.get("recorded")))}
               if plan.get("learning") else {}),
            **({"inputReceipts": plan["input_receipts"]} if plan.get("input_receipts") else {}),
            **({"previousObservation": plan["previous_observation"]} if plan.get("previous_observation") else {}),
            "assessment": plan.get("assessment") or plan.get("review_of_previous"),
            "ref": plan["cycle"][-8:], "at": plan["at"], "state": plan.get("state", "consumed"),
            "trigger": plan.get("trigger"), "action": plan.get("action"),
            "outlook": plan.get("outlook") or plan.get("thesis") or "",
            "targets": plan.get("targets", []), "rationale": plan.get("rationale", []),
            "minutes": plan.get("review_minutes"), "insufficient": bool(plan.get("insufficient")),
            "issue": plan.get("issue"), "lotSkipped": [k for k in plan.get("lotSkipped", []) if k not in deferred],
            "watch": plan.get("watch", {}), "levels": plan.get("levels", {}),
        })
    return dict(count=row["count"], items=items, page=page, pageSize=page_size)


def read_usage(uid: int, sid: int, page: int, view="credits", *, query="", action=""):
    with get_pg_connection() as db:
        cur = db.cursor()
        if view == "decisions":
            return _decisions(cur, uid, sid, page, query=query, action=action)
        # Old meter keys did not contain a strategy id. Match only retained, exact cycle ids.
        # Never infer a deployment from overlapping timestamps, model names or account balances.
        cur.execute("""
            WITH owned AS (
                SELECT id, user_id FROM qd_strategies_trading
                WHERE id=%s AND user_id=%s AND jsonb_typeof(trading_config->'ai_investment')='object'
            ), legacy AS (
                SELECT c.cycle_id FROM qd_ai_investment_cycles c JOIN owned t ON t.id=c.strategy_id
                UNION
                SELECT p->>'cycle' FROM strategy_runtime_state s
                JOIN owned t ON t.id=s.strategy_id
                JOIN strategy_runs r ON r.id=s.strategy_run_id AND r.strategy_id=t.id AND r.user_id=t.user_id
                CROSS JOIN LATERAL jsonb_array_elements(
                    CASE WHEN jsonb_typeof(s.state_json->'plans')='array' THEN s.state_json->'plans' ELSE '[]' END
                ) p WHERE s.state_key='ai_manager_reviews'
            ), failed AS (
                SELECT DISTINCT e.payload_json->>'cycle' AS cycle
                FROM strategy_runtime_events e JOIN owned t ON t.id=e.strategy_id
                JOIN strategy_runs r ON r.id=e.strategy_run_id AND r.user_id=t.user_id AND r.strategy_id=t.id
                WHERE e.event_type='ai_investment_review' AND e.payload_json->>'state'='failed'
            ), calls AS (
                SELECT a.created_at, a.model, a.state,
                       CASE WHEN split_part(m.request_key,'-',3)=t.id::text
                            THEN split_part(m.request_key,'-',4) ELSE split_part(m.request_key,'-',3) END AS cycle,
                       CASE WHEN a.state='settled' THEN a.charged ELSE 0 END AS charged,
                       a.usage->>'total' AS tokens,
                       right(CASE WHEN split_part(m.request_key,'-',3)=t.id::text
                            THEN split_part(m.request_key,'-',4) ELSE split_part(m.request_key,'-',3) END,8) AS ref,
                       CASE WHEN split_part(m.request_key,'-',3)=t.id::text
                            THEN split_part(m.request_key,'-',5) ELSE split_part(m.request_key,'-',4) END AS stage,
                       row_number() OVER (ORDER BY a.created_at, a.id) AS seq
                FROM owned t JOIN qd_ai_meter_runs m ON m.user_id=t.user_id
                JOIN qd_ai_meter_attempts a ON a.run_id=m.id
                WHERE m.feature='ai_investment' AND m.mode='enforced'
                  AND (m.request_key LIKE %s OR
                       (m.request_key LIKE %s AND length(split_part(m.request_key,'-',3))=32
                        AND split_part(m.request_key,'-',3) IN (SELECT cycle_id FROM legacy)))
            ), totals AS (
                SELECT COUNT(*) AS calls, COALESCE(SUM(charged),0)::text AS credits,
                       COALESCE(SUM(charged) FILTER (WHERE cycle IN (SELECT cycle FROM failed)),0)::text AS "failedCredits",
                       COUNT(*) FILTER (WHERE state IN ('running','unknown')) AS pending FROM calls
            )
            SELECT totals.*, (
                SELECT jsonb_agg(detail ORDER BY detail.seq DESC) FROM (
                    SELECT seq, created_at AS at, model, ref, stage, state, charged::text AS credits, tokens
                    FROM calls ORDER BY seq DESC LIMIT %s OFFSET %s
                ) detail
            ) AS items FROM totals CROSS JOIN owned
        """, (sid, uid, f"ai-invest-{sid}-%", "ai-invest-%", PAGE_SIZE, (page - 1) * PAGE_SIZE))
        row = cur.fetchone()
    if row is None:
        return None
    return dict(row, items=row["items"] or [], page=page, pageSize=PAGE_SIZE)
