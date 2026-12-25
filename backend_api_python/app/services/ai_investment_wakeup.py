"""Advisory wakeups only. PostgreSQL owns every claim and decision."""
from __future__ import annotations

import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.config.database import CacheConfig
from app.config.redis_urls import cache_key
from app.utils.cache import CacheManager
from app.utils.db_postgres import get_pg_connection

logger = logging.getLogger(__name__)
_senders = ThreadPoolExecutor(max_workers=2, thread_name_prefix="investment-enqueue")
_capacity = threading.BoundedSemaphore(128)


def _tasks_enabled():
    return os.getenv("CELERY_TASKS_ENABLED", "false").strip().lower() in {"true", "1", "yes", "on"}


def enqueue(sid, cycle):
    """Never let a slow broker occupy a strategy or protection thread."""
    if not _tasks_enabled():
        return
    if not _capacity.acquire(blocking=False):
        return
    try:
        _senders.submit(_send, sid, cycle)
    except RuntimeError:
        _capacity.release()


def _send(sid, cycle):
    try:
        from app.tasks.ai_investment import allocate

        allocate.apply_async(args=(sid, cycle), expires=300, retry=False)
    except Exception:
        logger.warning("Investment enqueue unavailable for %s, scheduled scan will retry", sid)
    finally:
        _capacity.release()


def _channel():
    return cache_key("investment:ready:v1")


def notify_ready(sid, run_id, cycle):
    try:
        client = CacheManager().redis_client
        if client is not None:
            client.publish(_channel(), f"{sid}:{run_id}:{cycle}")
    except Exception:
        logger.warning("Investment wakeup unavailable for %s, retaining mailbox polling", sid)


class InvestmentWakeups:
    """One subscription per executor. A message can only expedite an existing poll."""

    def __init__(self, scheduler):
        self.scheduler = scheduler
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._boxes = {}
        self._next_check = 0

    def bind(self, sid, run_id, config, code):
        from app.services.ai_investment_runtime import InvestmentMailbox

        box = InvestmentMailbox.bind(sid, run_id, config, code)
        self.register(box)
        return box

    def register(self, box):
        if not CacheConfig.ENABLED and not _tasks_enabled():
            return
        with self._lock:
            if self._stop.is_set():
                return
            self._boxes[box.sid] = box
            if self._thread is None:
                self._thread = threading.Thread(target=self._listen, name="investment-ready", daemon=True)
                try:
                    self._thread.start()
                except RuntimeError:
                    self._thread = None
                    logger.warning("Investment listener unavailable, retaining mailbox polling")

    def unregister(self, box):
        with self._lock:
            if self._boxes.get(box.sid) is box:
                del self._boxes[box.sid]

    def close(self):
        with self._lock:
            self._stop.set()
            self._boxes.clear()
            thread = self._thread
        if thread:
            thread.join(timeout=1)

    def _deliver(self, payload):
        if not isinstance(payload, str) or len(payload) > 80:
            return
        try:
            sid, run, cycle = payload.split(":")
            sid, run = int(sid), int(run)
        except ValueError:
            return
        self._signal(sid, run, cycle)

    def _signal(self, sid, run, cycle):
        with self._lock:
            box = self._boxes.get(sid)
            if box is None or box.run_id != run or not box.flag_ready(cycle):
                return
        self.scheduler.wake_strategy(sid)

    def _recover(self):
        """One indexed read per executor for missing notifications, only while waiting."""
        now = time.monotonic()
        if now < self._next_check:
            return
        self._next_check = now + 3
        with self._lock:
            waiting = [sid for sid, box in self._boxes.items() if box.awaiting_result()]
        if not waiting:
            return
        try:
            with get_pg_connection() as db:
                cur = db.cursor()
                cur.execute("""SELECT strategy_id, run_id, cycle_id FROM qd_ai_investment_cycles
                               WHERE strategy_id=ANY(%s) AND state='ready'
                               AND requested_at>=NOW()-INTERVAL '5 minutes'""", (waiting,))
                rows = cur.fetchall()
            for row in rows:
                self._signal(row["strategy_id"], row["run_id"], row["cycle_id"])
        except Exception:
            logger.debug("Investment recovery unavailable, retaining mailbox polling")

    def _listen(self):
        while not self._stop.is_set():
            self._recover()
            try:
                client = CacheManager().redis_client
                if client is None:
                    self._stop.wait(3)
                    continue
                with client.pubsub(ignore_subscribe_messages=True) as stream:
                    stream.subscribe(_channel())
                    while not self._stop.is_set():
                        message = stream.get_message(timeout=0.5)
                        if message and message["type"] == "message":
                            self._deliver(message["data"])
                        self._recover()
            except Exception:
                logger.debug("Investment subscription disconnected, retaining mailbox polling")
                self._stop.wait(3)
