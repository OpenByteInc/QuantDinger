"""Build public returns from hourly marks, with a bounded, disposable history cache."""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from time import monotonic


@dataclass(frozen=True)
class _History:
    expires: float
    stamp: datetime
    row_id: int
    equity: float
    basis: float
    peak: float
    worst: float
    points: tuple


_cache: OrderedDict[tuple[int, int], _History] = OrderedDict()
_lock = Lock()
_MAX_CACHED_POINTS = 65536


def _remember(key, history):
    if len(history.points) > _MAX_CACHED_POINTS:
        return
    with _lock:
        _cache[key] = history
        _cache.move_to_end(key)
        size = sum(len(item.points) for item in _cache.values())
        while len(_cache) > 256 or size > _MAX_CACHED_POINTS:
            size -= len(_cache.popitem(last=False)[1].points)


def _utc(stamp):
    return stamp.astimezone(timezone.utc) if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _read_marks(cur, sid, uid, until):
    # Read the cached boundary again so removal or replacement invalidates the prefix.
    with _lock:
        prefix = _cache.get((sid, uid))
    query = """
        SELECT id, captured_at, equity, initial_capital FROM qd_strategy_equity_snapshots
        WHERE strategy_id=%s AND user_id=%s AND initial_capital>0 AND captured_at<%s
    """
    order = " ORDER BY captured_at, id"
    params = (sid, uid, until)
    if prefix and prefix.expires > monotonic() and prefix.stamp < until:
        cur.execute(query + " AND (captured_at, id) >= (%s, %s)" + order,
                    (*params, prefix.stamp, prefix.row_id))
        rows = cur.fetchall()
        if (rows and rows[0]["id"] == prefix.row_id
                and _utc(rows[0]["captured_at"]).replace(tzinfo=None) == prefix.stamp
                and float(rows[0]["equity"]) == prefix.equity
                and float(rows[0]["initial_capital"]) == prefix.basis):
            return prefix, rows[1:]
    cur.execute(query + order, params)
    return None, cur.fetchall()


def public_curve(cur, sid, uid, capital, current, now):
    prefix, rows = _read_marks(cur, sid, uid, _utc(now).replace(tzinfo=None))
    basis, peak, worst = (prefix.basis, prefix.peak, prefix.worst) if prefix else (None, 0, 0)
    previous_hour = prefix.stamp.replace(minute=0, second=0, microsecond=0) if prefix else None
    points = list(prefix.points) if prefix else []
    for row in rows:
        stamp = _utc(row["captured_at"])
        hour = stamp.replace(minute=0, second=0, microsecond=0, tzinfo=None)
        value, initial = float(row["equity"]), float(row["initial_capital"])
        if hour != previous_hour or initial != basis:
            points.append([stamp.isoformat(), round(100 * (value / initial - 1), 4)])
            previous_hour = hour
        # Include even hidden intra-hour observations from older deployments in drawdown.
        if initial != basis:
            basis = peak = initial
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    if rows:
        last = rows[-1]
        _remember((sid, uid), _History(
            prefix.expires if prefix else monotonic() + 3600,
            _utc(last["captured_at"]).replace(tzinfo=None), last["id"], float(last["equity"]),
            basis, peak, worst, tuple(points),
        ))

    # A frame's live estimate must never become part of the next frame's history.
    if capital != basis:
        peak = capital
    worst = max(worst, 1 - current / max(peak, current))
    points.append([_utc(now).isoformat(), round(100 * (current / capital - 1), 4)])
    return points, round(worst * 100, 3)
