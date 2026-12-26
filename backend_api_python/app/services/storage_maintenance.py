"""Bounded storage housekeeping. Live order ledgers and idempotency keys stay intact."""

from __future__ import annotations

import json
from datetime import date

from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)
DEFAULTS = {
    "enabled": False, "info": 7, "warning": 30, "error": 90, "signal": 90,
    "completed": 30, "dead": 90, "notifications": 90, "temporary": 0,
}
BATCH = 1000
# Only fixed table names and predicates are interpolated. Policy values are bind parameters.
RULES = {
    **{level: ("qd_strategy_logs", f"level = '{level}' AND timestamp < %s AND "
               "COALESCE(last_seen_at, timestamp) < %s AND message !~* "
               "'(audit|stop.loss|take.profit|protection|close_long|close_short|liquidation)'")
       for level in ("info", "warning", "error", "signal")},
    **{state: ("qd_event_inbox", f"status = '{state}' AND updated_at < %s AND "
               "event_type IN ('strategy.runtime.prepare.v1','strategy.evaluate.v1') AND "
               "(result_json <> '{}'::jsonb OR claimed_by <> '' OR partition_key <> '')")
       for state in ("completed", "dead")},
    "notifications": ("qd_strategy_notifications", "is_read = 1 AND created_at < %s "
                      "AND signal_type IN ('profile_test','portfolio','info','notice')"),
    "temporary": ("qd_agent_jobs", "kind = 'backtest' AND status = 'succeeded' AND finished_at < %s "
                  "AND request->'persist' = 'false'::jsonb AND result->>'runId' IS NULL "
                  "AND result IS NOT NULL AND NOT jsonb_exists(result, 'expired')"),
}


def validate_policy(payload):
    if not isinstance(payload, dict) or set(payload) != set(DEFAULTS) or type(payload["enabled"]) is not bool:
        raise ValueError("storage.invalidPolicy")
    for key in RULES:
        value = payload[key]
        if type(value) is not int or not (1 <= value <= 3650 or (key == "temporary" and value == 0)):
            raise ValueError("storage.invalidPolicy")
    return payload


def save_policy(payload, user_id):
    policy = validate_policy(payload)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""INSERT INTO qd_storage_policy (id, settings, updated_by) VALUES (1, %s::jsonb, %s)
                       ON CONFLICT (id) DO UPDATE SET settings = EXCLUDED.settings,
                       updated_by = EXCLUDED.updated_by, updated_at = NOW()""", (json.dumps(policy), user_id))
        db.commit()
        cur.close()
    return policy


def _policy(cur):
    cur.execute("SELECT settings FROM qd_storage_policy WHERE id = 1")
    return validate_policy({**DEFAULTS, **((cur.fetchone() or {}).get("settings") or {})})


def _where(key, days):
    table, condition = RULES[key]
    n = condition.count("%s")
    return table, condition.replace("%s", "(NOW() - %s * INTERVAL '1 day')"), (days,) * n


def clean_batch(cur, key, days):
    if not days:
        return 0
    table, condition, args = _where(key, days)
    if table == "qd_event_inbox":
        # Completed and dead keys fence Kafka replays even after broker retention changes.
        action = "UPDATE qd_event_inbox SET result_json = '{}'::jsonb, claimed_by = '', partition_key = ''"
    elif key == "temporary":
        action = """UPDATE qd_agent_jobs SET result = jsonb_build_object('expired', true)
                    || CASE WHEN jsonb_exists(result,'billing') THEN jsonb_build_object('billing',result->'billing')
                            ELSE '{}'::jsonb END"""
    else:
        action = f"DELETE FROM {table}"
    cur.execute(f"""WITH picked AS (
                       SELECT ctid FROM {table} WHERE {condition} LIMIT %s FOR UPDATE SKIP LOCKED
                    ) {action} WHERE ctid IN (SELECT ctid FROM picked)""", (*args, BATCH))
    return cur.rowcount


def _tables(cur):
    cur.execute("""SELECT relname AS name, pg_total_relation_size(relid) AS bytes,
                          pg_indexes_size(relid) AS indexes, n_live_tup AS rows, n_dead_tup AS dead,
                          last_autovacuum, last_autoanalyze
                   FROM pg_stat_user_tables WHERE schemaname = current_schema()
                   ORDER BY bytes DESC LIMIT 15""")
    return [dict(row) for row in cur.fetchall()]


def _estimates(cur, policy):
    estimates = {}
    for key in RULES:
        if not policy[key]:
            estimates[key] = 0
            continue
        table, condition, args = _where(key, policy[key])
        cur.execute("SELECT pg_relation_size(%s::regclass) AS bytes", (table,))
        size = int(cur.fetchone()["bytes"])
        # Sample at most about 4 MiB per rule, even on a long-running installation.
        percent = min(100.0, 419430400 / max(1, size))
        cur.execute(f"""SELECT COALESCE(sum(pg_column_size(t)),0) AS bytes
                        FROM {table} AS t TABLESAMPLE SYSTEM (%s) WHERE {condition}""", (percent, *args))
        estimates[key] = int(cur.fetchone()["bytes"] * 100 / percent)
    return estimates


def overview():
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        cur.execute("SET LOCAL statement_timeout = '4s'")
        cur.execute("SELECT pg_database_size(current_database()) AS bytes, CURRENT_DATE AS today")
        current = cur.fetchone()
        cur.execute("SELECT * FROM qd_storage_daily ORDER BY day DESC LIMIT 32")
        history = cur.fetchall()
        policy = _policy(cur)
        tables = _tables(cur)
        estimates = _estimates(cur, policy)
        cur.close()
    return {
        "policy": policy, "bytes": current["bytes"], "tables": tables, "estimates": estimates,
        "last": dict(history[0]) if history else None,
        "growth": {str(days): _change(history, current["today"], current["bytes"], days) for days in (7, 30)},
    }


def _change(history, today: date, size: int, days: int):
    return next((size - item["bytes"] for item in history if (today - item["day"]).days == days), None)


def maintain_storage():
    results = {}
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SET LOCAL TIME ZONE 'UTC'")
        cur.execute("SET LOCAL lock_timeout = '500ms'")
        cur.execute("SET LOCAL statement_timeout = '5s'")
        cur.execute("SELECT pg_try_advisory_xact_lock(78420061) AS acquired")
        if not cur.fetchone()["acquired"]:
            return {"status": "busy"}
        policy = _policy(cur)
        for key in RULES:
            if not policy["enabled"] or not policy[key]:
                continue
            cur.execute("SAVEPOINT retention_batch")
            try:
                results[key] = clean_batch(cur, key, policy[key])
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT retention_batch")
                logger.exception("Storage retention batch failed for %s", key)
                results[key] = -1
            cur.execute("RELEASE SAVEPOINT retention_batch")
        status = "partial" if -1 in results.values() else "completed" if policy["enabled"] else "preview"
        stats = {"status": status, "rows": results}
        cur.execute("""INSERT INTO qd_storage_daily(day, bytes, stats)
                       VALUES (CURRENT_DATE, pg_database_size(current_database()), %s::jsonb)
                       ON CONFLICT (day) DO UPDATE SET bytes = EXCLUDED.bytes,
                       stats = EXCLUDED.stats, recorded_at = NOW() RETURNING day""", (json.dumps(stats),))
        cur.execute("DELETE FROM qd_storage_daily WHERE day < CURRENT_DATE - 90")
        db.commit()
        cur.close()
    return stats
