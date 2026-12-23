"""Shared atomic REST budgets; venue policy is kept in request guards."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass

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
        self.reason = reason
        self.origin = "local" if reason.startswith(("local ", "shared coordinator")) else "exchange"
        super().__init__(f"{exchange} rate limit: {reason}; retry after {math.ceil(self.retry_after)}s")


@dataclass(frozen=True)
class RequestQuota:
    key: str
    limit: int
    window: float = 1.0
    cost: int = 1
    reserve: int = 0

    def __post_init__(self):
        if self.limit < 1 or not math.isfinite(self.window) or self.window <= 0 or not 0 < self.cost <= self.limit:
            raise ValueError("Invalid REST quota")
        if not 0 <= self.reserve < self.limit:
            raise ValueError("Invalid REST reserve")

    def limit_for(self, priority):
        if priority == Priority.CRITICAL:
            return self.limit
        return max(self.cost, self.limit - self.reserve)


# Admission across overlapping endpoint/IP quotas is all-or-nothing. Redis time
# and rolling windows prevent clock skew and bursts at fixed-window boundaries.
_RESERVE_QUOTAS = """
local ban = redis.call('PTTL', KEYS[1])
if ban > 0 then return {ban, 1, 0} end
if ARGV[1] ~= 'write' then
  local pressure = redis.call('PTTL', KEYS[2])
  if pressure > 0 then return {pressure, 2, 0} end
end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local wait, blocked = 0, 0
local counts = {}
for i = 3, #KEYS, 3 do
  local n = (i - 3) / 3
  local limit, window, cost = tonumber(ARGV[5+n*3]), tonumber(ARGV[6+n*3]), tonumber(ARGV[7+n*3])
  local expired = redis.call('ZRANGEBYSCORE', KEYS[i], '-inf', now-window)
  local cached = redis.call('GET', KEYS[i+1])
  local used = tonumber(cached or '0')
  if not cached then
    for _, member in ipairs(redis.call('ZRANGE', KEYS[i], 0, -1)) do
      used = used + tonumber(string.match(member, ':(%d+)$'))
    end
  end
  for _, member in ipairs(expired) do used = used - tonumber(string.match(member, ':(%d+)$')) end
  redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', now-window)
  used = math.max(0, used)
  counts[n+1] = used
  if redis.call('EXISTS', KEYS[i+1]) == 1 then redis.call('SET', KEYS[i+1], used, 'KEEPTTL') end
  local delay = 0
  if used + cost > limit then
    delay = math.max(1, redis.call('PTTL', KEYS[i+1]))
    -- Each event frees at least one unit, so only inspect the required prefix.
    local rows = redis.call('ZRANGE', KEYS[i], 0, used+cost-limit-1, 'WITHSCORES')
    local freed = 0
    for j = 1, #rows, 2 do
      freed = freed + tonumber(string.match(rows[j], ':(%d+)$'))
      if used-freed+cost <= limit then
        delay = math.max(1, tonumber(rows[j+1])+window-now)
        break
      end
    end
  elseif used > 0 and limit-used <= cost*2 then
    local rows = redis.call('ZRANGE', KEYS[i], 0, 0, 'WITHSCORES')
    local hold = tonumber(ARGV[limit-used < cost*2 and 2 or 3])
    if #rows > 0 then delay = math.max(0, tonumber(rows[2])+math.min(window,hold)-now) end
  end
  local remaining = redis.call('GET', KEYS[i+2])
  if remaining and tonumber(remaining) < cost then
    delay = math.max(delay, redis.call('PTTL', KEYS[i+2]))
  end
  if delay > wait then wait, blocked = delay, n+1 end
end
if wait > 0 then return {wait, 0, blocked} end
for i = 3, #KEYS, 3 do
  local n = (i - 3) / 3
  local window, cost = tonumber(ARGV[6+n*3]), tonumber(ARGV[7+n*3])
  redis.call('ZADD', KEYS[i], now, ARGV[4] .. ':' .. cost)
  redis.call('PEXPIRE', KEYS[i], window+1000)
  redis.call('SET', KEYS[i+1], counts[n+1]+cost, 'PX', window+1000)
  if redis.call('EXISTS', KEYS[i+2]) == 1 then redis.call('DECRBY', KEYS[i+2], cost) end
end
return {0, 0, 0}
"""
_QUOTA_FEEDBACK = """
local available = tonumber(ARGV[1])
local previous = redis.call('GET', KEYS[1])
if not previous or ARGV[3] == 'reset' then
  redis.call('SET', KEYS[1], available, 'PX', ARGV[2])
elseif available < tonumber(previous) then
  redis.call('SET', KEYS[1], available, 'KEEPTTL')
end
return 1
"""


_RESERVE = """
local ban = redis.call('PTTL', KEYS[1])
if ban > 0 then return {ban, 1} end
if ARGV[1] == 'write' then return {0, 0} end
local pressure = redis.call('PTTL', KEYS[2])
if pressure > 0 then return {pressure, 2} end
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
        self._rolling = {}
        self._feedback = {}
        self._next_prune = 0.0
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
                raise self._limit(delay, "local weight pressure" if cooldown == 2 else "active venue cooldown")
            now = time.monotonic()
            if now + delay > deadline:
                logger.warning(
                    "Local REST queue full: venue=%s lane=%s priority=%s limit=%s waited_ms=%s",
                    self.exchange, lane, priority.name, limit, round((now - started) * 1000),
                )
                raise self._limit(delay, "local read budget")
            time.sleep(delay)

    def _local_cooldown(self, scope, lane):
        now = time.monotonic()
        with self._lock:
            ban = self._deadlines.get((scope, "ban"), 0) - now
            pressure = self._deadlines.get((scope, "pressure"), 0) - now if lane != "write" else 0
            return max(ban, pressure), 1 if ban > 0 else 2

    def _reserve(self, scope, lane, limit, *, priority=Priority.CRITICAL, sublimit=None):
        remaining, cause = self._local_cooldown(scope, lane)
        if remaining > 0:
            return remaining, cause
        # Keep local and Redis admission identical, including one-slot windows.
        last_ms, second_ms = _SLOT_HOLDS_MS[priority]
        keys = [self._key(scope, name) for name in ("ban", "pressure", lane)]
        args = [lane, limit, last_ms, second_ms]
        if sublimit:
            keys.append(self._key(scope, sublimit[0]))
            args.append(sublimit[1])
        result = self._eval(_RESERVE, keys, args)
        if result is not None:
            return max(0, int(result[0])) / 1000.0, int(result[1])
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

    def admit_quotas(self, scope, lane, quotas, *, cooldown_scopes=()):
        priority = Priority.CRITICAL if lane == "write" else current_priority()
        started = time.monotonic()
        deadline = started + (6.0 if priority == Priority.LIVE_DATA else 2.0)
        while True:
            for endpoint in cooldown_scopes:
                if endpoint:
                    delay, _ = self._reserve(endpoint, "write", 1)
                    if delay:
                        raise self._limit(delay, "active endpoint cooldown")
            delay, cooldown, binding = self._reserve_quotas(scope, lane, quotas, priority=priority)
            waited = round((time.monotonic() - started) * 1000)
            if delay <= 0:
                if waited >= 100:
                    logger.info("Local REST admitted: venue=%s lane=%s priority=%s waited_ms=%s",
                                self.exchange, lane, priority.name, waited)
                return
            if cooldown:
                raise self._limit(delay, "local weight pressure" if cooldown == 2 else "active venue cooldown")
            if time.monotonic() + delay > deadline:
                quota = quotas[binding - 1]
                logger.warning(
                    "Local REST queue full: venue=%s lane=%s priority=%s quota=%s limit=%s window_sec=%s waited_ms=%s",
                    self.exchange, lane, priority.name, quota.key, quota.limit_for(priority), quota.window, waited,
                )
                raise self._limit(delay, "local IP budget" if lane == "write" else "local read budget")
            time.sleep(max(0.001, delay))

    def _quota_key(self, scope, quota, suffix):
        return self._key(scope, f"quota:v2:{quota.key}:{suffix}")

    def _reserve_quotas(self, scope, lane, quotas, *, priority=Priority.CRITICAL):
        delay, cause = self._local_cooldown(scope, lane)
        if delay > 0:
            return delay, cause, 0
        last, second = _SLOT_HOLDS_MS[priority]
        keys = [self._key(scope, kind) for kind in ("ban", "pressure")]
        args = [lane, last, second, uuid.uuid4().hex]
        for quota in quotas:
            keys.extend(self._quota_key(scope, quota, kind) for kind in ("events", "used", "feedback"))
            args.extend((quota.limit_for(priority), math.ceil(quota.window * 1000), quota.cost))
        result = self._eval(_RESERVE_QUOTAS, keys, args)
        if result is not None:
            return max(0, int(result[0])) / 1000.0, int(result[1]), int(result[2])
        return self._reserve_local_quotas(scope, quotas, priority)

    def _rolling_state(self, scope, quota, now):
        key = (scope, quota.key)
        _, events, used = self._rolling.get(key, (0, deque(), 0))
        while events and events[0][0] <= now - quota.window:
            used -= events.popleft()[1]
        self._rolling[key] = (now + quota.window, events, used)
        return key, events, used

    @staticmethod
    def _rolling_delay(quota, events, used, priority, now):
        limit = quota.limit_for(priority)
        if used + quota.cost > limit:
            freed = 0
            for stamp, cost in events:
                freed += cost
                if used - freed + quota.cost <= limit:
                    return stamp + quota.window - now
        if events and limit - used <= quota.cost * 2:
            last, second = _SLOT_HOLDS_MS[priority]
            hold = last if limit - used < quota.cost * 2 else second
            return max(0, events[0][0] + min(quota.window, hold / 1000) - now)
        return 0.0

    def _consume_local_quota(self, quota, state, now):
        key, events, used = state
        events.append((now, quota.cost))
        self._rolling[key] = (now + quota.window, events, used + quota.cost)
        until, available = self._feedback.get(key, (0, 0))
        if until > now:
            self._feedback[key] = (until, available - quota.cost)

    def _reserve_local_quotas(self, scope, quotas, priority):
        with self._lock:
            now = time.monotonic()
            if now >= self._next_prune:
                self._rolling = {key: state for key, state in self._rolling.items() if state[0] > now}
                self._feedback = {key: state for key, state in self._feedback.items() if state[0] > now}
                self._next_prune = now + 60
            wait, binding = 0.0, 0
            states = [self._rolling_state(scope, quota, now) for quota in quotas]
            for index, (quota, (key, events, used)) in enumerate(zip(quotas, states), 1):
                delay = self._rolling_delay(quota, events, used, priority, now)
                until, available = self._feedback.get(key, (0, 0))
                if until > now and available < quota.cost:
                    delay = max(delay, until - now)
                if delay > wait:
                    wait, binding = delay, index
            if wait > 0:
                return wait, False, binding
            for quota, state in zip(quotas, states):
                self._consume_local_quota(quota, state, now)
            return 0.0, False, 0

    def observe_remaining(self, scope, quota, remaining, *, reset_after=None):
        """Conservative feedback: late responses cannot replenish a live window."""
        remaining = max(0, min(quota.limit, int(remaining)))
        # A confirmed reset replaces the estimate only for an exhausted quota.
        reset = remaining == 0 and reset_after is not None and reset_after > 0
        ttl = reset_after if reset else quota.window
        result = self._eval(_QUOTA_FEEDBACK, [self._quota_key(scope, quota, "feedback")],
                            [remaining, math.ceil(ttl * 1000), "reset" if reset else "estimate"])
        if result is None:
            with self._lock:
                now = time.monotonic()
                key = (scope, quota.key)
                until, previous = self._feedback.get(key, (0, 0))
                if until > now and not reset:
                    self._feedback[key] = (until, min(previous, remaining))
                else:
                    self._feedback[key] = (now + ttl, remaining)

    def _extend(self, scope, kind, seconds):
        seconds = max(0.001, seconds)
        with self._lock:
            now = time.monotonic()
            if len(self._deadlines) >= 256:
                self._deadlines = {key: until for key, until in self._deadlines.items() if until > now}
            key = (scope, kind)
            self._deadlines[key] = max(self._deadlines.get(key, 0), now + seconds)
        self._eval(_EXTEND, [self._key(scope, kind)], [math.ceil(seconds * 1000)])
