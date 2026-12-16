"""
Cache utilities.
Local-first behavior: use in-memory cache by default.
Redis is only used when explicitly enabled via environment variables.
"""
import time
import threading
from typing import Optional, Any
import json

from app.utils.logger import get_logger
from app.config import CacheConfig
from app.config.redis_urls import cache_key, cache_redis_url

logger = get_logger(__name__)


class MemoryCache:
    """In-memory fallback for deployments without Redis."""
    
    def __init__(self):
        self._cache = {}
        self._lock = threading.Lock()
        self._sweep_at = 0.0

    def _expire(self):
        now = time.time()
        if len(self._cache) >= 512 and now >= self._sweep_at:
            self._sweep_at = now + 30
            self._cache = {k: row for k, row in self._cache.items() if row[1] > now}
    
    def get(self, key: str) -> Optional[str]:
        with self._lock:
            if key in self._cache:
                data, expiry = self._cache[key]
                if expiry > time.time():
                    return data
                else:
                    del self._cache[key]
            return None
    
    def setex(self, key: str, ttl: int, value: str):
        with self._lock:
            self._expire()
            expiry = time.time() + ttl
            self._cache[key] = (value, expiry)
    
    def set_newer_tick(self, key: str, ttl: int, value: str, event: int):
        with self._lock:
            self._expire()
            previous, expiry = self._cache.get(key, (None, 0))
            if previous and expiry > time.time() and json.loads(previous)["event_at_ms"] >= event:
                return
            self._cache[key] = (value, time.time() + ttl)

    def delete(self, key: str):
        with self._lock:
            if key in self._cache:
                del self._cache[key]
    
    def clear(self):
        with self._lock:
            self._cache.clear()


class CacheManager:
    """Manage the shared cache and its in-memory fallback."""
    
    _instance = None
    _lock = threading.Lock()
    
    def __new__(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance
    
    def __init__(self):
        if self._initialized:
            return
            
        self._initialized = True
        self._client = None
        self._use_redis = False

        # Local-first: do NOT touch Redis unless explicitly enabled.
        if not CacheConfig.ENABLED:
            self._client = MemoryCache()
            self._use_redis = False
            return

        # Try Redis only when enabled.
        try:
            import redis
            self._client = redis.Redis.from_url(
                cache_redis_url(),
                decode_responses=True,
                socket_connect_timeout=2,
                socket_timeout=2,
            )
            self._client.ping()
            self._use_redis = True
            logger.info("Redis cache connected")
        except Exception as e:
            # Fall back silently (keep startup logs clean in local mode).
            logger.info(f"Redis is enabled but unavailable; using in-memory cache instead: {e}")
            self._client = MemoryCache()
            self._use_redis = False
    
    def get(self, key: str) -> Optional[Any]:
        """Look up a cached value."""
        try:
            data = self._client.get(cache_key(key))
            if data:
                return json.loads(data)
            return None
        except Exception as e:
            logger.error(f"Cache read failed: {e}")
            return None
    
    def set(self, key: str, value: Any, ttl: int = 300):
        """Store a value in the cache."""
        try:
            self._client.setex(cache_key(key), ttl, json.dumps(value))
        except Exception as e:
            logger.error(f"Cache write failed: {e}")
    
    def get_many(self, keys):
        """Use one Redis round trip for an entire public quote batch."""
        keys = list(keys)
        if not keys or not self._use_redis:
            return {key: self.get(key) for key in keys}
        try:
            data = self._client.mget([cache_key(key) for key in keys])
            result = {}
            for key, raw in zip(keys, data):
                if raw:
                    try:
                        result[key] = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
            return result
        except Exception as exc:
            logger.warning("Cache batch read failed (%s)", type(exc).__name__)
            return {}

    def set_many(self, entries):
        """Each entry contains a value and its own expiration in seconds."""
        if not entries or not self._use_redis:
            for key, (value, ttl) in entries.items():
                self.set(key, value, ttl)
            return
        try:
            with self._client.pipeline(transaction=False) as batch:
                for key, (value, ttl) in entries.items():
                    batch.setex(cache_key(key), ttl, json.dumps(value, allow_nan=False))
                batch.execute()
        except Exception as exc:
            logger.warning("Cache batch write failed (%s)", type(exc).__name__)

    @property
    def redis_client(self):
        return self._client if self._use_redis else None

    def set_newer_tick(self, key: str, value: dict, ttl: int):
        """Compare provider event times atomically, including across worker processes."""
        try:
            event = int(value["event_at_ms"])
            payload = json.dumps({**value, "event_at_ms": event}, allow_nan=False)
            if self._use_redis:
                self._client.eval("""
                    local old = redis.call('GET', KEYS[1])
                    if old and tonumber(cjson.decode(old).event_at_ms) >= tonumber(ARGV[1]) then return 0 end
                    return redis.call('SETEX', KEYS[1], ARGV[2], ARGV[3])
                """, 1, cache_key(key), event, ttl, payload)
            else:
                self._client.set_newer_tick(cache_key(key), ttl, payload, event)
        except Exception:
            logger.debug("Public tick cache write failed", exc_info=True)

    def delete(self, key: str):
        """Remove a cached value."""
        try:
            self._client.delete(cache_key(key))
        except Exception as e:
            logger.error(f"Cache delete failed: {e}")
    
    @property
    def is_redis(self) -> bool:
        return self._use_redis

