"""Bounded coordination for replaceable public market data only."""

from contextlib import contextmanager
import hashlib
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
