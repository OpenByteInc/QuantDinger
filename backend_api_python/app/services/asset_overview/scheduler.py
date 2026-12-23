"""Independent from position management and order execution."""
import logging
import threading
import time

from app.utils.db import get_db_connection
from .storage import refresh

log = logging.getLogger(__name__)
_thread = None


def _loop(stop):
    while not stop.wait(8):
        try:
            now = int(time.time())
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute("""SELECT user_id FROM qd_asset_books
                               WHERE lease<=%s AND next_refresh<=%s
                               AND EXISTS(SELECT 1 FROM qd_users u WHERE u.id=qd_asset_books.user_id AND u.status='active')
                               AND (next_refresh=0 OR jsonb_array_length(snapshot->'accounts')>0 OR
                                    (config->>'legacy'='true' AND EXISTS(
                                        SELECT 1 FROM qd_manual_positions p WHERE p.user_id=qd_asset_books.user_id)))
                               ORDER BY next_refresh,user_id LIMIT 12""", (now, now))
                users = cur.fetchall()
            for row in users:
                if stop.is_set():
                    return
                try:
                    refresh(row["user_id"])
                except Exception as exc:
                    log.warning("Portfolio refresh failed: %s", type(exc).__name__)
        except Exception as exc:
            log.warning("Portfolio scheduler unavailable: %s", type(exc).__name__)
            stop.wait(60)


def start(stop):
    global _thread
    if _thread is None or not _thread.is_alive():
        _thread = threading.Thread(target=_loop, args=(stop,), name="AssetOverview", daemon=True)
        _thread.start()
