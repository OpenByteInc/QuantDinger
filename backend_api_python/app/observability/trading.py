"""Bounded, process-local instrumentation. No payloads or identifiers in metric labels."""
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
from time import perf_counter

from prometheus_client import Histogram

from app.utils.logger import get_logger

logger = get_logger(__name__)
_active = ContextVar("order_timing", default=None)
ORDER_SECONDS = Histogram(
    "quantdinger_order_stage_seconds", "Order path elapsed time, including unsuccessful attempts.",
    ("path", "stage"), buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 30, 60, 120),
)


def _age(stamp):
    if not isinstance(stamp, datetime):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())


def _emit(path, ref, values):
    try:
        for stage, seconds in values.items():
            if seconds is not None:
                ORDER_SECONDS.labels(path, stage).observe(seconds)
        if (values.get("total") or 0) >= 1 or (values.get("queue") or 0) >= 1:
            details = " ".join(f"{key}_ms={value * 1000:.1f}" for key, value in values.items() if value is not None)
            logger.info("Order timing path=%s ref=%s %s", path, ref, details)
    except Exception:
        # Metrics storage must never alter the outcome of a submission.
        pass


def order_path(path):
    def wrap(fn):
        @wraps(fn)
        def measured(*args, **kwargs):
            start = perf_counter()
            trace = {}
            token = _active.set(trace)
            row = kwargs.get("order_row") or (args[1] if path == "strategy" and len(args) > 1 else {})
            try:
                return fn(*args, **kwargs)
            finally:
                _active.reset(token)
                end = perf_counter()
                try:
                    values = {"total": end - start}
                    if path == "strategy":
                        values["queue"] = _age(row.get("created_at"))
                        if values["queue"] is not None:
                            values["queue"] = max(0, values["queue"] - values["total"])
                    if "first" in trace:
                        values.update(prepare=trace["first"] - start, submit=trace["submit"],
                                      between=max(0, trace["last"] - trace["first"] - trace["submit"]),
                                      post=end - trace["last"])
                    _emit(path, row.get("id", "-"), values)
                except Exception:
                    pass
        return measured
    return wrap


def timed_submission(fn):
    @wraps(fn)
    def submit(*args, **kwargs):
        trace = _active.get()
        if trace is None or trace.get("inside"):
            return fn(*args, **kwargs)
        start = perf_counter()
        trace.setdefault("first", start)
        trace["inside"] = True
        try:
            return fn(*args, **kwargs)
        finally:
            trace["inside"] = False
            trace["last"] = perf_counter()
            trace["submit"] = trace.get("submit", 0.0) + trace["last"] - start
    return submit


def observe_projection(event, start, *, unbound=False):
    try:
        elapsed = perf_counter() - start
        age = _age(event.get("received_at"))
        _emit("execution_unbound" if unbound else "execution_event", event.get("id"), {
            "total": elapsed, "queue": max(0, age - elapsed) if age is not None else None,
        })
    except Exception:
        pass
