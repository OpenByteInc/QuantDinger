"""Inspect heavy tables. Optional maintenance never rewrites a table or drops indexes."""

import argparse
import json
import os

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

_TABLES = {
    "qd_strategy_logs": "(level, timestamp)",
    "qd_strategy_notifications": "(created_at) WHERE is_read = 1 AND signal_type IN "
                                  "('profile_test','portfolio','info','notice')",
    "qd_event_inbox": "(updated_at) WHERE status IN ('dead','completed') AND "
                      "event_type IN ('strategy.runtime.prepare.v1','strategy.evaluate.v1') AND "
                      "(result_json <> '{}'::jsonb OR partition_key <> '' OR claimed_by <> '')",
    "qd_backtest_equity_points": None,
    "qd_agent_jobs": None,
}


def inspect_table(cur, table):
    if table not in _TABLES:
        raise ValueError("Unsupported relation")
    cur.execute("""SELECT t.relid, t.relname, t.n_live_tup, t.n_dead_tup, t.last_autovacuum,
                          t.last_autoanalyze, pg_total_relation_size(t.relid) AS bytes, c.reloptions,
                          ARRAY(SELECT pg_get_indexdef(i.indexrelid) FROM pg_index i
                                WHERE i.indrelid=t.relid AND i.indisvalid) AS indexes
                   FROM pg_stat_user_tables t JOIN pg_class c ON c.oid=t.relid
                   WHERE t.schemaname=current_schema() AND t.relname=%s""", (table,))
    return cur.fetchone()


def maintain_table(cur, table, *, tune=False, index=False, vacuum=False):
    row = inspect_table(cur, table)
    if not row:
        return {"table": table, "skipped": True}
    relation = sql.Identifier(table)
    if tune:
        defaults = {"autovacuum_vacuum_scale_factor": "0.05", "autovacuum_analyze_scale_factor": "0.02"}
        options = dict(item.split("=", 1) for item in (row["reloptions"] or []))
        for option, value in defaults.items():
            if option in options:
                continue
            cur.execute(sql.SQL("SHOW {}").format(sql.Identifier(option)))
            if float(cur.fetchone()[option]) > float(value):
                cur.execute(sql.SQL("ALTER TABLE {} SET ({} = {})").format(
                    relation, sql.Identifier(option), sql.Literal(value)))
    expression = _TABLES[table]
    if index and expression:
        name = "idx_retention_" + table
        cur.execute(sql.SQL("CREATE INDEX CONCURRENTLY IF NOT EXISTS {} ON {} ").format(
            sql.Identifier(name), relation) + sql.SQL(expression))
        cur.execute("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(%s)", (name,))
        if not (cur.fetchone() or {}).get("indisvalid"):
            raise RuntimeError("Incomplete index build. Inspect " + name)
    if vacuum:
        cur.execute(sql.SQL("VACUUM (ANALYZE, SKIP_LOCKED, TRUNCATE FALSE) {}").format(relation))
    return inspect_table(cur, table) if tune or vacuum or index else row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--table", choices=sorted(_TABLES))
    parser.add_argument("--tune", action="store_true", help="Lower inherited autovacuum thresholds")
    parser.add_argument("--index", action="store_true", help="Build the retention index concurrently")
    parser.add_argument("--vacuum", action="store_true", help="Reclaim dead tuples for reuse")
    args = parser.parse_args()
    if not args.table and (args.tune or args.index or args.vacuum):
        parser.error("Select one --table for maintenance")
    db = psycopg2.connect(os.environ["DATABASE_URL"], cursor_factory=RealDictCursor, connect_timeout=5)
    try:
        db.autocommit = True
        with db.cursor() as cur:
            cur.execute("SET lock_timeout = '1s'")
            cur.execute("SET statement_timeout = '20min'")
            for table in [args.table] if args.table else _TABLES:
                result = maintain_table(cur, table, tune=args.tune, index=args.index, vacuum=args.vacuum)
                print(json.dumps(dict(result), default=str))
    finally:
        db.close()


if __name__ == "__main__":
    main()
