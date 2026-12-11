"""Shared, evictable watchlist snapshots and expiring demand, never trading state."""

import hashlib
import json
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


class QuoteSnapshotStore:
    def __init__(self, client=None):
        if client is None:
            import redis
            client = redis.Redis.from_url(cache_redis_url(), decode_responses=True,
                                          socket_timeout=0.5, socket_connect_timeout=0.5)
        self.client = client
        self.prefix = cache_key("watchlist-stream:v1:")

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
        identity = [row.get("asset_id"), row.get("market"), row.get("symbol"), default_crypto_exchange_id()]
        if market_data.namespace:
            identity.append(market_data.namespace)
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:32]

    def touch(self, rows):
        now = time.time()
        pipe = self.client.pipeline(transaction=False)
        for row in rows[:500]:
            key = self.key(row)
            descriptor = {field: row.get(field) for field in ("asset_id", "market", "symbol")}
            descriptor["preferred_exchange_id"] = default_crypto_exchange_id()
            pipe.setex(self.prefix + "demand:" + key, 60, json.dumps(descriptor))
            pipe.zadd(self.prefix + "active", {key: now + 60})
        pipe.execute()

    def active(self):
        now = time.time()
        self.client.zremrangebyscore(self.prefix + "active", "-inf", now)
        keys = self.client.zrangebyscore(self.prefix + "active", now, "+inf", start=0, num=2000)
        if not keys:
            return {}
        values = self.client.mget([self.prefix + "demand:" + key for key in keys])
        return {key: json.loads(value) for key, value in zip(keys, values) if value}

    def write(self, key, value):
        self.client.setex(self.prefix + "quote:" + key, 120, json.dumps(value, allow_nan=False))

    def read(self, rows):
        if not rows:
            return []
        values = self.client.mget([self.prefix + "quote:" + self.key(row) for row in rows[:500]])
        now = time.time() * 1000
        result = []
        for value in values:
            if not value:
                continue
            quote = json.loads(value)
            quote["age_ms"] = max(0, int(now - quote.get("received_at_ms", 0)))
            if quote.get("source") == "public_websocket" and quote.get("event_at_ms"):
                quote["age_ms"] = max(quote["age_ms"], int(now - quote["event_at_ms"]))
            quote["stale"] = bool(quote.get("stale") or quote["age_ms"] > 15000)
            result.append(quote)
        return result


def stream_watchlist_quotes(rows, store, *, lifetime=25, interval=0.5):
    """A bounded authenticated HTTP stream; reconnect revalidates identity."""
    started = time.monotonic()
    previous = {}
    touch_at = heartbeat_at = 0.0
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
            signature = json.dumps({k: v for k, v in quote.items() if k != "age_ms"}, sort_keys=True)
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
