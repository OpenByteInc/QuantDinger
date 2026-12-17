"""Shared, evictable watchlist snapshots and expiring demand, never trading state."""

from functools import lru_cache
import hashlib
import json
import math
import os
import threading
import time
import uuid

from app.config.redis_urls import cache_key, cache_redis_url
from app.services.market_context import default_crypto_exchange_id
from app.services.market_data_service import market_data

# Leave HTTP threads available for commands and account reads. Excess viewers
# receive one snapshot per request instead of holding another request thread.
_stream_slots = threading.BoundedSemaphore(max(0, min(
    int(os.getenv("WATCHLIST_SSE_CONNECTIONS_PER_WORKER", "1")),
    max(0, int(os.getenv("GUNICORN_THREADS", "4")) - 2),
)))


def acquire_stream_slot():
    return _stream_slots.acquire(blocking=False)


def release_stream_slot():
    _stream_slots.release()


@lru_cache(maxsize=8192)
def _snapshot_key(asset_id, market, symbol, exchange, namespace):
    identity = [asset_id, market, symbol, exchange]
    if namespace:
        identity.append(namespace)
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]


def _finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("Invalid snapshot number")
    return value


_decoder = json.JSONDecoder(parse_float=_finite_number, parse_constant=_finite_number)


def _read_record(value):
    if not isinstance(value, (str, bytes)) or not value:
        return None
    try:
        record = _decoder.decode(value if isinstance(value, str) else value.decode("utf-8"))
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(record, dict):
        return None
    return record


class QuoteSnapshotStore:
    def __init__(self, client=None):
        if client is None:
            import redis
            client = redis.Redis.from_url(cache_redis_url(), decode_responses=True,
                                          socket_timeout=0.5, socket_connect_timeout=0.5)
        self.client = client
        self.prefix = cache_key("watchlist-stream:v1:")
        self._offset = 0
        self._demand = {}

    def acquire_stream(self, user_id):
        token = uuid.uuid4().hex
        key = self.prefix + "sessions:" + str(int(user_id))
        acquired = self.client.eval("""
            redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
            if redis.call('ZCARD', KEYS[1]) >= 3 then return 0 end
            redis.call('ZADD', KEYS[1], ARGV[2], ARGV[3])
            redis.call('EXPIRE', KEYS[1], 35)
            return 1
        """, 1, key, time.time(), time.time() + 30, token)
        return (key, token) if acquired else None

    def release_stream(self, lease):
        self.client.zrem(lease[0], lease[1])

    def key(self, row):
        return _snapshot_key(row.get("asset_id"), row.get("market"), row.get("symbol"),
                             default_crypto_exchange_id(), market_data.namespace)

    def touch(self, rows):
        now = time.time()
        demand = {}
        for row in rows[:500]:
            key = self.key(row)
            descriptor = {field: row.get(field) for field in ("asset_id", "market", "symbol")}
            descriptor["preferred_exchange_id"] = default_crypto_exchange_id()
            demand[key] = json.dumps(descriptor)
        if not demand:
            return
        # A shared watchlist can reconnect many times within one renewal window.
        self.client.eval("""
            local changes = {}
            for i = 2, #KEYS do
                local member = ARGV[i]
                local expiry = tonumber(redis.call('ZSCORE', KEYS[1], member) or '0')
                if expiry <= tonumber(ARGV[1]) + 45 or redis.call('EXISTS', KEYS[i]) == 0 then
                    redis.call('SETEX', KEYS[i], 60, ARGV[i + #KEYS - 1])
                    table.insert(changes, tonumber(ARGV[1]) + 60)
                    table.insert(changes, member)
                end
            end
            if #changes > 0 then redis.call('ZADD', KEYS[1], unpack(changes)) end
            return #changes / 2
        """, len(demand) + 1, self.prefix + "active",
            *(self.prefix + "demand:" + k for k in demand), now, *demand, *demand.values())

    def active(self):
        now = time.time()
        self.client.zremrangebyscore(self.prefix + "active", "-inf", now)
        page = self.client.zrangebyscore(self.prefix + "active", now, "+inf",
                                        start=self._offset, num=2000, withscores=True)
        self._offset = self._offset + len(page) if len(page) == 2000 else 0
        # Keep live pages together so rotating a page never drops pending work or sockets.
        if page:
            values = self.client.mget([self.prefix + "demand:" + key for key, _ in page])
            for (key, expires), value in zip(page, values):
                row = _read_record(value)
                if (row and row.get("market") and row.get("symbol") and "asset_id" in row
                        and "preferred_exchange_id" in row):
                    self._demand[key] = (expires, row)
        self._demand = {k: v for k, v in self._demand.items() if v[0] > now}
        return {key: value[1] for key, value in self._demand.items()}

    def write(self, key, value):
        self.client.setex(self.prefix + "quote:" + key, 120, json.dumps(value, allow_nan=False))

    def write_many(self, updates):
        pipe = self.client.pipeline(transaction=False)
        for index, (key, value) in enumerate(updates.items(), 1):
            pipe.setex(self.prefix + "quote:" + key, 120, json.dumps(value, allow_nan=False))
            if index % 500 == 0:
                pipe.execute()
        if len(updates) % 500:
            pipe.execute()

    def read(self, rows):
        if not rows:
            return []
        values = self.client.mget([self.prefix + "quote:" + self.key(row) for row in rows[:500]])
        now = time.time() * 1000
        result = []
        for value in values:
            quote = _read_record(value)
            if not quote:
                continue
            try:
                if not 0 < float(quote.get("price", 0)) < math.inf:
                    continue
                if not all(math.isfinite(float(quote[k])) for k in ("change", "changePercent") if quote.get(k) is not None):
                    continue
                update_snapshot_age(quote, now)
            except (TypeError, ValueError, OverflowError):
                continue
            result.append(quote)
        return result


def update_snapshot_age(quote, now):
    received = int(quote.get("received_at_ms") or 0)
    event = int(quote.get("event_at_ms") or received)
    quote["age_ms"] = max(0, int(now - min(received, event)))
    quote["stale"] = bool(quote.get("stale") or quote["age_ms"] > 15000 or max(received, event) > now + 5000)


class AccountSnapshots:
    """Keep privileged reads out of the shared collector and public Redis stream."""
    def __init__(self, store, uid):
        self.store = store
        self.uid = uid
        self.next_read = 0
        self.quotes = []
        self.public = []

    def touch(self, rows):
        self.store.touch(self.public)

    def read(self, rows):
        from .entitlements import market_owner, binding
        from .quotes import get_price_map
        with market_owner(self.uid):
            if time.monotonic() >= self.next_read:
                scoped = [row for row in rows if binding(row.get("market"))]
                public = [row for row in rows if not binding(row.get("market"))]
                if public != self.public:
                    self.store.touch(public)
                    self.public = public
                self.quotes = get_price_map(scoped, timeout_sec=7) if scoped else []
                self.next_read = time.monotonic() + 5
            return self.store.read(self.public) + self.quotes


def stream_watchlist_quotes(rows, store, *, lifetime=25, interval=0.5, registered=False):
    """A bounded authenticated HTTP stream; reconnect revalidates identity."""
    started = time.monotonic()
    previous = {}
    touch_at = started + 15 if registered else 0.0
    heartbeat_at = 0.0
    first = True
    while first or time.monotonic() - started < lifetime:
        now = time.monotonic()
        if now >= touch_at:
            store.touch(rows)
            touch_at = now + 15
        snapshots = store.read(rows)
        changed = []
        for quote in snapshots:
            key = str(quote.get("asset_id") or f'{quote.get("market")}:{quote.get("symbol")}')
            signature = quote.copy()
            signature.pop("age_ms", None)
            if previous.get(key) != signature:
                previous[key] = signature
                changed.append(quote)
        if first or changed:
            event = "snapshot" if first else "quotes"
            yield f"event: {event}\ndata: {json.dumps(changed, allow_nan=False)}\n\n"
            first = False
        if lifetime <= 0:
            break
        if now >= heartbeat_at:
            yield ": heartbeat\n\n"
            heartbeat_at = now + 10
        time.sleep(interval)
