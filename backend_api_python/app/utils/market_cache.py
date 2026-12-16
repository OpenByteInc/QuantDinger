"""Bounded coordination for replaceable public market data only."""

from contextlib import contextmanager
import hashlib
import json
import time
import uuid

from prometheus_client import Counter, Histogram

from app.config.redis_urls import cache_key
from app.utils.logger import get_logger

logger = get_logger(__name__)
CACHE_READS = Counter(
    "quantdinger_market_cache_reads_total", "Public market cache outcomes.", ("path", "result"),
)
FETCH_SECONDS = Histogram(
    "quantdinger_market_fetch_seconds", "Time spent filling public market cache entries.", ("path",),
)
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# Only callers that saw this exact lease can read its result. A later scan
# always starts a new generation, even if the previous result still exists.
_JOIN_BATCH = """
local owner = redis.call('GET', KEYS[1])
if owner then return owner end
redis.call('PSETEX', KEYS[1], ARGV[2], ARGV[1])
return ARGV[1]
"""
_COMPLETE_BATCH = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('SETEX', KEYS[2], 2, ARGV[2])
    redis.call('DEL', KEYS[1])
end
"""


def concurrent_equity_batch(client, identity, load, deadline):
    """Share only in-flight public stock quotes, without reusing a completed scan."""
    if client is None:
        return load()
    key = cache_key(f"equity-flight:v1:{identity}")
    token = uuid.uuid4().hex
    try:
        lease_ms = max(1000, int((deadline - time.monotonic()) * 1000) + 1000)
        owner = client.eval(_JOIN_BATCH, 1, key, token, lease_ms)
    except Exception:
        CACHE_READS.labels("equity_flight", "bypass").inc()
        return load()
    result_key = f"{key}:{owner}"
    if owner != token:
        return _await_equity_batch(client, key, owner, result_key, deadline, load)

    payload = "failed"
    try:
        try:
            value = load()
        except NotImplementedError:
            payload = "unsupported"
            raise
        try:
            encoded = json.dumps(value, allow_nan=False, separators=(",", ":"))
            payload = encoded if len(encoded) <= 1024 * 1024 else "local"
        except (TypeError, ValueError, OverflowError, RecursionError):
            payload = "local"
        return value
    finally:
        try:
            client.eval(_COMPLETE_BATCH, 2, key, result_key, token, payload)
        except Exception:
            logger.debug("Equity batch publication unavailable", exc_info=True)


def _await_equity_batch(client, key, owner, result_key, deadline, load):
    delay = 0.01
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            CACHE_READS.labels("equity_flight", "wait_timeout").inc()
            raise TimeoutError("Public equity batch timed out")
        time.sleep(min(delay, remaining))
        try:
            current, payload = client.mget([key, result_key])
        except Exception:
            CACHE_READS.labels("equity_flight", "bypass").inc()
            return load()
        if payload == "unsupported":
            raise NotImplementedError
        if payload == "local":
            return load()
        if payload == "failed":
            raise RuntimeError("Public equity batch failed")
        if payload is not None:
            value = json.loads(payload)
            if not isinstance(value, dict):
                raise ValueError("Invalid public equity batch")
            CACHE_READS.labels("equity_flight", "shared").inc()
            return value
        if current != owner:
            raise TimeoutError("Public equity batch lease expired")
        delay = min(0.08, delay * 1.6)


@contextmanager
def shared_fill(client, identity, read, *, timeout, path):
    """Wait for another process to publish a value. Never lock private reads or writes."""
    if client is None:
        yield None
        return
    key = cache_key("public-fill:v1:" + hashlib.sha256(identity.encode()).hexdigest())
    token = uuid.uuid4().hex
    deadline = time.monotonic() + timeout
    owned = False
    expired = False
    value = None
    try:
        try:
            delay = 0.01
            while True:
                owned = bool(client.set(key, token, nx=True, px=max(1000, int(timeout * 1000) + 1000)))
                value = read()
                if value is not None or owned:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    expired = True
                    CACHE_READS.labels(path, "wait_timeout").inc()
                    break
                time.sleep(min(delay, remaining))
                delay = min(0.08, delay * 1.6)
        except Exception as exc:
            logger.debug("Public cache coordination unavailable (%s)", type(exc).__name__)
            CACHE_READS.labels(path, "bypass").inc()
        if expired and path in {"indicator_kline", "single_quote_fetch"}:
            raise TimeoutError("Public market cache fill timed out")
        if value is not None and path not in {"indicator_kline", "single_quote_fetch"}:
            CACHE_READS.labels(path, "shared").inc()
        yield value
    finally:
        if owned:
            try:
                client.eval(_RELEASE, 1, key, token)
            except Exception:
                logger.debug("Public cache lease will expire", exc_info=True)
