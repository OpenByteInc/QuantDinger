"""Preview historical storage by run. Applying requires verified per-item backup files."""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
from pathlib import Path

from app.services.backtest_job_storage import reference_result
from app.services.strategy_v2.curve_sampling import CURVE_LIMIT, sample_equity_curve
from app.utils.db import get_db_connection


def _backup(directory, name, payload):
    raw = json.dumps(payload, default=str, allow_nan=False, ensure_ascii=False, sort_keys=True).encode()
    path = directory / (name + ".json.gz")
    if not path.exists():
        with path.open("xb") as stream:
            os.chmod(path, 0o600)
            stream.write(gzip.compress(raw))
            stream.flush()
            os.fsync(stream.fileno())
    with gzip.open(path, "rb") as saved:
        if saved.read() != raw:
            raise ValueError("Backup verification failed")


def plan(run, rows):
    if not rows:
        return []
    points = [{"time": r["point_time"], "value": float(r["point_value"]), "id": r["id"]} for r in rows]
    if any(not math.isfinite(p["value"]) for p in points):
        raise ValueError("Non-finite observation")
    if len({r["point_index"] for r in rows}) != len(points):
        raise ValueError("Ambiguous point order")
    sampled = sample_equity_curve(points, CURVE_LIMIT, float(run["initial_capital"] or 0))
    if not sampled or sampled[0] != points[0] or sampled[-1] != points[-1] or len(sampled) > CURVE_LIMIT:
        raise ValueError("Invalid curve boundaries")
    if run["result_compacted"]:
        saved = json.loads(run["result_json"])["equityCurve"]
        # Only discard the duplicate table if every retained observation is already available.
        if not saved or saved[0]["time"] != points[0]["time"] or saved[-1]["time"] != points[-1]["time"]:
            raise ValueError("Stored curve has different boundaries")
        pairs = iter((p["time"], float(p["value"])) for p in saved)
        if not all((p["time"], p["value"]) in pairs for p in sampled):
            raise ValueError("Stored curve does not cover sampled observations")
        return []
    return [p["id"] for p in sampled]


def _curve(cur, item, backup):
    run_id = item["id"]
    cur.execute("""SELECT * FROM qd_backtest_equity_points WHERE run_id = %s
                   ORDER BY point_index, id""" + (" FOR UPDATE" if backup else ""), (run_id,))
    rows = cur.fetchall()
    keep = plan(item, rows)
    removed = len(rows) - len(keep)
    if backup and removed:
        _backup(backup, f"curve-{run_id}", {"run": dict(item), "points": [dict(row) for row in rows]})
        cur.execute("""DELETE FROM qd_backtest_equity_points
                       WHERE run_id = %s AND NOT (id = ANY(%s::integer[]))""", (run_id, keep))
        if cur.rowcount != removed:
            raise ValueError("Changed point count")
        cur.execute("SELECT id FROM qd_backtest_equity_points WHERE run_id = %s ORDER BY point_index", (run_id,))
        if [r["id"] for r in cur.fetchall()] != keep:
            raise ValueError("Retained point verification failed")
    return removed


def _job(cur, item, backup):
    linked = reference_result(cur, item["user_id"], item["result"])
    if linked == item["result"]:
        return 0
    if backup:
        _backup(backup, f"job-{item['id']}", dict(item))
        cur.execute("UPDATE qd_agent_jobs SET result = %s::jsonb WHERE id = %s",
                    (json.dumps(linked), item["id"]))
        from app.services.backtest_job_storage import hydrate_job
        if hydrate_job(cur, {**item, "result": linked})["result"] != item["result"]:
            raise ValueError("Restored job does not match original")
    return 1


def compact_one(after, jobs=False, backup=None):
    with get_db_connection() as db:
        cur = db.cursor()
        if not backup:
            cur.execute("SET TRANSACTION READ ONLY")
        cur.execute("SET LOCAL lock_timeout = '1s'")
        cur.execute("SET LOCAL statement_timeout = '30s'")
        query = ("""SELECT id, job_id, user_id, kind, result FROM qd_agent_jobs
                    WHERE id > %s AND kind = 'backtest' AND status = 'succeeded'
                      AND result->>'runId' IS NOT NULL AND NOT jsonb_exists(result, '__qd_run_fields_v1')"""
                 if jobs else
                 """SELECT id, user_id, result_compacted, result_json, initial_capital FROM qd_backtest_runs r
                    WHERE id > %s AND EXISTS (SELECT 1 FROM qd_backtest_equity_points p WHERE p.run_id = r.id)""")
        cur.execute(query + " ORDER BY id LIMIT 1" + (" FOR UPDATE" if backup else ""), (after,))
        item = cur.fetchone()
        if not item:
            cur.close()
            return None
        try:
            count = (_job if jobs else _curve)(cur, item, backup)
            db.commit()
            return {"id": item["id"], "eligible": count}
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            db.rollback()
            return {"id": item["id"], "skipped": type(exc).__name__}
        finally:
            cur.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--after", type=int, default=0)
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--jobs", action="store_true", help="Deduplicate verified linked jobs instead of curves")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup-dir", type=Path)
    args = parser.parse_args()
    if args.apply and (not args.backup_dir or not args.backup_dir.is_absolute()):
        parser.error("--apply requires an absolute --backup-dir on durable storage")
    if not 1 <= args.limit <= 1000 or args.after < 0:
        parser.error("Invalid range")
    backup = args.backup_dir if args.apply else None
    if backup:
        backup.mkdir(mode=0o700, parents=True, exist_ok=True)
    cursor = args.after
    for _ in range(args.limit):
        result = compact_one(cursor, args.jobs, backup)
        if not result:
            break
        cursor = result["id"]
        print(json.dumps({"apply": args.apply, **result, "resume_after": cursor}), flush=True)


if __name__ == "__main__":
    main()
