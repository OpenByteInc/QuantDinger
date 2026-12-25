"""Build public frames independently of guest traffic and strategy execution."""
from app.celery_app import celery_app
from app.services.strategy_share import refresh_one
from app.utils.db_postgres import get_pg_transaction
from app.utils.logger import get_logger


@celery_app.task(name="quantdinger.tasks.publish_runs", ignore_result=True)
def publish_runs():
    with get_pg_transaction() as db:
        cur = db.cursor()
        cur.execute("""DELETE FROM qd_run_shares WHERE strategy_id IN (
                       SELECT strategy_id FROM qd_run_shares WHERE expires_at<=NOW()
                       ORDER BY expires_at LIMIT 25 FOR UPDATE SKIP LOCKED)""")
        cur.execute("""SELECT strategy_id FROM qd_run_shares WHERE (expires_at IS NULL OR expires_at>NOW())
                       AND (captured_at IS NULL OR captured_at<NOW()-INTERVAL '25 seconds')
                       ORDER BY captured_at NULLS FIRST""")
        ids = [r["strategy_id"] for r in cur.fetchall()]
    for sid in ids:
        try:
            refresh_one(sid)
        except Exception as exc:
            get_logger(__name__).warning("Run snapshot %s failed (%s)", sid, type(exc).__name__)
