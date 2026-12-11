"""Shared atomic REST budgets; venue policy is kept in request guards."""

from __future__ import annotations

import logging
import math
import os
import threading
import time

from app.utils.request_priority import Priority, current_priority

logger = logging.getLogger(__name__)

# Hold the last and penultimate slots briefly, then lend unused capacity back.
_SLOT_HOLDS_MS = {
    Priority.NORMAL: (800, 350),
    Priority.LIVE_DATA: (600, 0),
    Priority.CRITICAL: (0, 0),
}


class ExchangeRateLimitError(RuntimeError):
    def __init__(self, retry_after: float, reason: str = "cooldown", *, exchange="exchange"):
        self.retry_after = max(0.0, retry_after)
        super().__init__(f"{exchange} rate limit: {reason}; retry after {math.ceil(self.retry_after)}s")


_RESERVE = """
local ban = redis.call('PTTL', KEYS[1])
if ban > 0 then return {ban, 1} end
if ARGV[1] == 'write' then return {0, 0} end
local pressure = redis.call('PTTL', KEYS[2])
if pressure > 0 then return {pressure, 1} end
if KEYS[4] and tonumber(redis.call('GET', KEYS[4]) or '0') >= tonumber(ARGV[5]) then
  return {math.max(1, redis.call('PTTL', KEYS[4])), 0}
end
local count = tonumber(redis.call('GET', KEYS[3]) or '0')
local left = tonumber(ARGV[2]) - count
if left <= 2 and count > 0 then
  local ttl = math.max(1, redis.call('PTTL', KEYS[3]))
  if left <= 0 then return {ttl, 0} end
  local hold = tonumber(ARGV[2 + left])
  if ttl > 1000 - hold then return {ttl - (1000 - hold), 0} end
end
redis.call('INCR', KEYS[3])
if count == 0 then redis.call('PEXPIRE', KEYS[3], 1000) end
if KEYS[4] and redis.call('INCR', KEYS[4]) == 1 then
  redis.call('PEXPIRE', KEYS[4], 1000)
end
return {0, 0}
"""
_EXTEND = """
local remaining = redis.call('PTTL', KEYS[1])
if remaining < tonumber(ARGV[1]) then
  redis.call('SET', KEYS[1], '1', 'PX', ARGV[1])
end
return 1
"""


class SharedRequestBudget:
    def __init__(self, *, exchange="exchange", env_prefix="EXCHANGE"):
        self.exchange = exchange
        self.env_prefix = env_prefix
        self._lock = threading.Lock()
        self._deadlines = {}
        self._windows = {}
        self._redis = None
        self._redis_url = None
        self._unavailable_until = 0.0

    def _connection(self):
        if self._redis_url is None:
            with self._lock:
                if self._redis_url is None:
                    from app.config.redis_urls import celery_broker_url

                    configured = any(os.getenv(key, "").strip() for key in (
                        "CELERY_BROKER_URL", "CELERY_REDIS_HOST", "REDIS_HOST",
                    ))
                    redis_url = os.getenv(f"{self.env_prefix}_REST_REDIS_URL", "").strip() or (
                        celery_broker_url() if configured else ""
                    )
                    if redis_url:
                        import redis
                        from redis.backoff import NoBackoff
                        from redis.retry import Retry

                        self._redis = redis.Redis.from_url(
                            redis_url, socket_connect_timeout=0.5, socket_timeout=0.5,
                            retry=Retry(NoBackoff(), 0),
                        )
                    self._redis_url = redis_url
        return self._redis

    def _eval(self, script, keys, args):
        if time.monotonic() < self._unavailable_until:
            raise self._limit(5, "shared coordinator unavailable")
        try:
            connection = self._connection()
            if connection is None:
                return None
            return connection.eval(script, len(keys), *keys, *args)
        except ExchangeRateLimitError:
            raise
        except Exception as exc:
            self._unavailable_until = time.monotonic() + 5
            # Never replace a configured shared guard with unlimited local traffic.
            raise self._limit(5, "shared coordinator unavailable") from exc

    def _limit(self, seconds, reason="cooldown"):
        return ExchangeRateLimitError(seconds, reason, exchange=self.exchange)

    def _key(self, scope, suffix):
        namespace = os.getenv(f"{self.env_prefix}_REST_NAMESPACE", f"quantdinger:{self.env_prefix.lower()}:rest:v1").strip()
        return f"{namespace}:{{{scope}}}:{suffix}"

    def admit(self, scope, lane, limit, *, cooldown_scopes=(), sublimit=None):
        """Wait only for local capacity. Never replay HTTP or wait out a venue ban."""
        priority = current_priority()
        started = time.monotonic()
        deadline = started + (6.0 if priority == Priority.LIVE_DATA else 2.0)
        while True:
            for key in cooldown_scopes:
                if key:
                    delay, _ = self._reserve(key, "write", limit)
                    if delay:
                        raise self._limit(delay, "active endpoint cooldown")
            delay, cooldown = self._reserve(scope, lane, limit, priority=priority, sublimit=sublimit)
            if delay <= 0:
                return
            if cooldown:
                raise self._limit(delay, "active venue cooldown")
            now = time.monotonic()
            if now + delay > deadline:
                logger.warning(
                    "Local REST queue full: venue=%s lane=%s priority=%s limit=%s waited_ms=%s",
                    self.exchange, lane, priority.name, limit, round((now - started) * 1000),
                )
                raise self._limit(delay, "local read budget")
            time.sleep(delay)

    def _reserve(self, scope, lane, limit, *, priority=Priority.CRITICAL, sublimit=None):
        now = time.monotonic()
        with self._lock:
            remaining = self._deadlines.get((scope, "ban"), 0) - now
            if lane != "write":
                remaining = max(remaining, self._deadlines.get((scope, "pressure"), 0) - now)
            if remaining > 0:
                return remaining, True
        # Keep local and Redis admission identical, including one-slot windows.
        last_ms, second_ms = _SLOT_HOLDS_MS[priority]
        keys = [self._key(scope, name) for name in ("ban", "pressure", lane)]
        args = [lane, limit, last_ms, second_ms]
        if sublimit:
            keys.append(self._key(scope, sublimit[0]))
            args.append(sublimit[1])
        result = self._eval(_RESERVE, keys, args)
        if result is not None:
            return max(0, int(result[0])) / 1000.0, bool(result[1])
        if lane == "write":
            return 0.0, False
        with self._lock:
            now = time.monotonic()
            if sublimit:
                sub_start, sub_count = self._window(scope, sublimit[0], now)
                if sub_count >= sublimit[1]:
                    return sub_start + 1 - now, False
            start, count = self._window(scope, lane, now)
            if count >= limit:
                return start + 1 - now, False
            if count and limit - count <= 2:
                hold = last_ms if limit - count == 1 else second_ms
                delay = start + hold / 1000.0 - now
                if delay > 0:
                    return delay, False
            self._windows[(scope, lane)] = (start, count + 1)
            if sublimit:
                self._windows[(scope, sublimit[0])] = (sub_start, sub_count + 1)
        return 0.0, False

    def _window(self, scope, lane, now):
        start, count = self._windows.get((scope, lane), (now, 0))
        return (now, 0) if now >= start + 1 else (start, count)

    def _extend(self, scope, kind, seconds):
        seconds = max(0.001, seconds)
        with self._lock:
            now = time.monotonic()
            if len(self._deadlines) >= 256:
                self._deadlines = {key: until for key, until in self._deadlines.items() if until > now}
            key = (scope, kind)
            self._deadlines[key] = max(self._deadlines.get(key, 0), now + seconds)
        self._eval(_EXTEND, [self._key(scope, kind)], [math.ceil(seconds * 1000)])
