"""Run slow signal work off the bounded runtime scheduler. Only the owner can submit."""

from concurrent.futures import wait
from time import monotonic
from typing import NamedTuple

from app.services.strategy_runtime.scheduler import RiskWake
from app.services.strategy_v2.runtime import LiveRiskSession
from app.utils.logger import get_logger

logger = get_logger(__name__)


class RiskTick(NamedTuple):
    snapshot: object
    quotes_started: float
    price_clock: float
    risk_timestamp: object
    active_prices: dict
    execution_session_error: str
    execution_session_open: bool
    price_feed_ready: bool
    equity_positions: list
    positions_prices_fresh: bool
    current_equity: float
    equity_stop_reason: str
    equity_submission_failed: bool
    protected: set
    pending_count: int
    held_quoted: bool


def position_signature(positions):
    return {key: (row.get("ledger_id"), row.get("amount"), row.get("side"), row.get("avg_cost"))
            for key, row in positions.items()}


def reject_stale_decisions(session, intents):
    session.context.update_order_statuses({
        intent.client_order_id: {
            "client_order_id": intent.client_order_id, "status": "rejected",
            "reason": "strategyV2.positionChangedDuringEvaluation",
        } for intent in intents if intent.client_order_id
    })


class RuntimeStopped(Exception):
    """A suspended evaluation lost its lease or was explicitly stopped."""


class SignalLane:
    def __init__(self, pool, interval, alive, tick, *, cooperative=True, clock=None):
        self.pool = pool
        self.clock = clock or monotonic
        self.cooperative = cooperative
        self.interval = interval
        self.alive = alive
        self.tick = tick
        self.reset()

    def reset(self):
        self.due = self.clock() + self.interval
        self.invalidated = False
        self.ticks = 0

    def check(self):
        if not self.alive():
            raise RuntimeStopped()

    def service(self):
        self.check()
        if self.clock() >= self.due:
            self.due = self.clock() + self.interval
            self.ticks += 1
            try:
                changed = self.tick()
            except RuntimeStopped:
                raise
            except Exception:
                # A transient read failure must not release the sandbox for a
                # second callback while the first one is still running.
                logger.exception("Position check failed, discarding pending signal decisions")
                changed = True
            if changed:
                self.invalidated = True
            self.check()

    def run(self, fn, /, *args, dispose=None, **kwargs):
        if self.pool is None:
            return fn(*args, **kwargs)
        self.check()
        future = self.pool.submit(fn, *args, **kwargs)
        try:
            # A queued signal must yield the scheduler to other strategies' risk ticks.
            # Only spend the rest of the cache-hit budget once the callback is running.
            deadline = min(self.due, self.clock() + 0.025)
            if self.cooperative:
                wait([future], timeout=min(0.002, max(0.0, deadline - self.clock())))
            if not self.cooperative or future.running():
                wait([future], timeout=max(0.0, deadline - self.clock()))
            while not future.done():
                self.service()
                delay = min(0.1, max(0.0, self.due - self.clock()))
                if self.cooperative:
                    yield RiskWake(delay)
                else:
                    wait([future], timeout=delay)
            self.service()
            return future.result()
        except BaseException:
            if not future.cancel() and dispose is not None:
                def cleanup(job):
                    if not job.cancelled() and job.exception() is None:
                        dispose(job.result())
                future.add_done_callback(cleanup)
            raise


class DetachedRisk(LiveRiskSession):
    """Run only built-in rules while the sandbox is busy or still warming up."""

    def __init__(self, snapshot, statuses, **options):
        super().__init__(**options)
        self.snapshot = snapshot
        self.restore_protection_snapshot(snapshot.get("protection"))
        self.context.update_order_statuses(statuses)

    def session_snapshot(self):
        state = {**self.snapshot, "protection": self.protection_snapshot()}
        if "orderStatuses" in state:
            state["orderStatuses"] = self.context.order_status_snapshot()
            state["exitReasons"] = {**state.get("exitReasons", {}), **self.context.exit_reason_snapshot()}
        return state

    def merge(self, session, accepted=()):
        # The callback may have declared new protection specs. Only accept specs
        # for surviving intents. Never roll back a trailing peak or exit latch.
        self._capture_protection_intents(order for order in accepted if getattr(order, "protection", None))
        session.restore_protection_snapshot(self.protection_snapshot())
        session.context.update_order_statuses(self.context.order_status_snapshot())
        reasons = self.context.exit_reason_snapshot()
        if reasons:
            session.record_exit_reasons(reasons)
