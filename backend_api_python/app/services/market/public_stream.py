"""Public chart demand and authenticated read-only grants. No execution prices."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import logging
import math
import re
import secrets
import time

from app.config.redis_urls import cache_key
from .equity_quotes import EQUITIES
from .quote_stream import QuoteSnapshotStore

logger = logging.getLogger(__name__)
_INTERVALS = {"1m": 6, "3m": 6, "5m": 8, "15m": 10, "30m": 10,
              "1H": 10, "4H": 15, "1D": 30, "1W": 60}


def public_chart(market, symbol, timeframe, prefix, instrument_id=""):
    return (not prefix and not instrument_id and market in EQUITIES and timeframe in _INTERVALS
            and bool(re.fullmatch(r"[a-zA-Z0-9.\-]{1,24}", symbol)))


def _issue(client, uid, kind, keys):
    token = secrets.token_urlsafe(32)
    client.set(cache_key("chart:ticket:" + token),
               json.dumps({"kind": kind, "uid": int(uid), "keys": keys}), ex=15)
    return token


def watchlist_ticket(uid):
    from .entitlements import binding
    from .watchlist import get_user_watchlist_pairs
    rows = get_user_watchlist_pairs(uid)
    if not rows or len(rows) > 500 or any(binding(r["market"]) for r in rows):
        return None
    store = QuoteSnapshotStore()
    store.touch(rows)
    return _issue(store.client, uid, "quotes", sorted({store.key(row) for row in rows}))


def bar_ticket(uid, market, symbol, timeframe):
    store = QuoteSnapshotStore()
    store.touch([dict(market=market, symbol=symbol, asset_id=None)])
    descriptor = json.dumps([market, symbol, timeframe])
    key = hashlib.sha256(descriptor.encode()).hexdigest()[:32]
    client = store.client
    client.zadd(cache_key("public-bars:active"), {descriptor: time.time() + 65})
    return _issue(client, uid, "bars", [key])


_US_INTRADAY = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1H": 3600, "4H": 14400}


@lru_cache(maxsize=64)
def _us_session(day):
    from app.services.market_schedule import _calendar
    schedule = _calendar("USStock")
    if not schedule.is_session(day):
        return None
    return int(schedule.session_open(day).timestamp()), int(schedule.session_close(day).timestamp())


def chart_rows(rows, market, timeframe):
    """Coalesce a provider's trailing zero-volume tick into the current US display bar."""
    seconds = _US_INTRADAY.get(timeframe)
    if market != "USStock" or not seconds or not rows:
        return rows
    tick = rows[-1]
    if (tick.get("volume") != 0 or not tick.get("time")
            or not tick.get("close") or not tick["close"] == tick.get("open") == tick.get("high") == tick.get("low")):
        return rows
    stamp = int(tick["time"])
    if not 0 < stamp < 10**10:
        return rows
    try:
        session = _us_session(datetime.fromtimestamp(stamp, timezone.utc).date().isoformat())
    except (RuntimeError, ValueError, OverflowError, OSError):
        return rows
    if not session or not session[0] <= stamp <= session[1]:
        return rows
    start = session[0] + (min(stamp, session[1] - 1) - session[0]) // seconds * seconds
    if len(rows) > 1 and rows[-2].get("time") == start:
        previous = rows[-2]
        price = tick["close"]
        return [*rows[:-2], dict(previous, close=price, high=max(previous["high"], price),
                                 low=min(previous["low"], price))]
    return [*rows[:-1], dict(tick, time=start)]


def _load_bar(market, symbol, timeframe):
    from app.config import CacheConfig
    from app.services.kline import KlineService
    from app.services.market_data_service import market_data
    from app.utils.request_guard import cache_key as request_key, guarded_cached
    if not public_chart(market, symbol, timeframe, market_data.prefix(market)):
        return None
    ttl = CacheConfig.KLINE_CACHE_TTL.get(timeframe, 10)
    rows = guarded_cached(
        request_key("indicator_kline_history_v3", market, symbol, timeframe, 3, "", "", "", ""),
        lambda: KlineService().get_kline(market, symbol, timeframe, 3),
        ttl_sec=ttl, timeout_sec=8, namespace="indicator_kline", cache_if=bool,
        max_concurrent=10, allow_stale=False,
    )
    if not rows:
        return None
    bar = chart_rows(rows, market, timeframe)[-1]
    values = {k: float(bar[k]) for k in ("open", "high", "low", "close", "volume")}
    stamp = int(bar["time"] if "time" in bar else bar["timestamp"])
    if (stamp <= 0 or not all(map(math.isfinite, values.values())) or values["volume"] < 0
            or not 0 < values["low"] <= min(values["open"], values["close"])
            or values["high"] < max(values["open"], values["close"])):
        return None
    raw = int(rows[-1].get("time") or stamp)
    return dict(values, timestamp=stamp * 1000 if stamp < 10**10 else stamp,
                source_at=raw * 1000 if raw < 10**10 else raw,
                precision={"USStock": 4, "CNStock": 2, "HKStock": 3}[market],
                observed=int(time.time() * 1000), max_age_ms=max(15000, _INTERVALS[timeframe]*1500))


def _attach_quote(store, item, bar):
    market, symbol, _ = json.loads(item)
    rows = store.read([dict(market=market, symbol=symbol, asset_id=None)])
    if not rows:
        return
    quote = rows[0]
    when = int(quote.get("event_at_ms") or quote.get("received_at_ms") or 0)
    if (not quote.get("stale") and when >= bar.get("source_at", bar["timestamp"])
            and (quote.get("market"), quote.get("symbol")) == (market, symbol)):
        bar.update(display_price=quote["price"], display_at=when)


class PublicBarCollector:
    """Trading-support leader polls each active chart once, independent of viewer count."""
    def __init__(self, client):
        self.client = client
        self.store = QuoteSnapshotStore(client)
        self.pool = ThreadPoolExecutor(4, thread_name_prefix="PublicBar")
        self.pending = {}
        self.due = {}
        self.offset = 0

    def tick(self):
        now = time.time()
        name = cache_key("public-bars:active")
        self.client.zremrangebyscore(name, "-inf", now)
        page = self.client.zrangebyscore(name, now, "+inf", start=self.offset, num=500, withscores=True)
        self.offset = self.offset + len(page) if len(page) == 500 else 0
        for item, expiry in page:
            self.due[item] = (self.due.get(item, (0,))[0], expiry)
        for item, task in list(self.pending.items()):
            if task.done():
                del self.pending[item]
                try:
                    bar = task.result()
                    if bar:
                        key = hashlib.sha256(item.encode()).hexdigest()[:32]
                        _attach_quote(self.store, item, bar)
                        self.client.setex(cache_key("public-bars:" + key), 90, json.dumps(bar))
                except Exception as exc:
                    logger.debug("Public bar unavailable (%s)", type(exc).__name__)
        self.due = {k: v for k, v in self.due.items() if v[1] > now}
        for item, (due, expiry) in sorted(self.due.items(), key=lambda pair: pair[1][0]):
            if len(self.pending) >= 4 or due > now:
                break
            if item not in self.pending:
                market, symbol, timeframe = json.loads(item)
                self.pending[item] = self.pool.submit(_load_bar, market, symbol, timeframe)
                self.due[item] = (now + _INTERVALS[timeframe], expiry)

    def close(self):
        self.pool.shutdown(wait=False, cancel_futures=True)
