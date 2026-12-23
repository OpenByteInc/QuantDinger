"""Small request protection helpers for high-frequency read endpoints."""

from __future__ import annotations

from contextlib import nullcontext
import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Callable

from app.utils.cache import CacheManager
from app.utils.market_cache import CACHE_READS, FETCH_SECONDS, shared_fill
from app.utils.request_priority import current_priority, request_priority
from app.utils.logger import get_logger

logger = get_logger(__name__)

_cache = CacheManager()
_executor = ThreadPoolExecutor(
    max_workers=max(4, int(os.getenv("REQUEST_GUARD_WORKERS", "16"))),
    thread_name_prefix="request-guard",
)
_inflight: dict[str, Future] = {}
_account_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="account-read")
_inflight_lock = threading.Lock()
_semaphores: dict[str, threading.BoundedSemaphore] = {}
_semaphores_lock = threading.Lock()


class RequestGuardError(RuntimeError):
    """Raised when a protected endpoint is overloaded or times out."""

    def __init__(self, message: str, *, status_code: int = 503):
        super().__init__(message)
        self.status_code = int(status_code or 503)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except Exception:
        return default


def _semaphore(name: str, max_concurrent: int) -> threading.BoundedSemaphore:
    key = name or "default"
    with _semaphores_lock:
        sem = _semaphores.get(key)
        if sem is None:
            sem = threading.BoundedSemaphore(max(1, int(max_concurrent or 1)))
            _semaphores[key] = sem
        return sem


def cache_key(*parts: Any) -> str:
    return ":".join(str(p).strip().replace(" ", "_") for p in parts if p is not None)


def guarded_cached(
    key: str,
    compute: Callable[[], Any],
    *,
    ttl_sec: int,
    stale_ttl_sec: int | None = None,
    timeout_sec: float = 8.0,
    namespace: str = "default",
    max_concurrent: int | None = None,
    cache_if: Callable[[Any], bool] | None = None,
    allow_stale: bool = True,
    cache_status: dict | None = None,
) -> Any:
    """Return a cached value or compute it with per-key singleflight.

    ``singleflight`` makes concurrent requests for the same key share one
    upstream/database call.  A small semaphore limits total concurrent work per
    namespace.  When a fresh value cannot be produced quickly, stale cache is
    returned if available instead of piling more work onto the server.
    """

    ttl = max(1, int(ttl_sec or 1))
    stale_ttl = int(stale_ttl_sec or max(ttl * 12, ttl + 1))
    fresh_key = f"guard:fresh:{key}"
    stale_key = f"guard:stale:{key}"

    public = namespace in {"indicator_kline", "single_quote_fetch"}

    def report(result, value):
        if public:
            CACHE_READS.labels(namespace, result).inc()
        if cache_status is not None:
            cache_status.update(stale=result == "stale", cache=result)
        return value

    cached = _cache.get(fresh_key)
    if cached is not None:
        return report("hit", cached)

    stale = _cache.get(stale_key) if allow_stale else None
    work_key = f"{namespace}:{key}"

    created = False
    with _inflight_lock:
        fut = _inflight.get(work_key)
        if fut is None:
            sem = _semaphore(namespace, max_concurrent or _env_int("REQUEST_GUARD_MAX_CONCURRENT", 16))
            if not sem.acquire(blocking=False):
                if stale is not None:
                    return report("stale", stale)
                raise RequestGuardError("Server is busy, please retry shortly.", status_code=429)

            priority = current_priority()

            def _run():
                try:
                    fill = shared_fill(
                        getattr(_cache, "redis_client", None), work_key, lambda: _cache.get(fresh_key),
                        timeout=timeout_sec, path=namespace,
                    ) if public else nullcontext()
                    with fill as ready:
                        if ready is not None:
                            return "shared", ready
                        timer = FETCH_SECONDS.labels(namespace).time() if public else nullcontext()
                        with request_priority(priority), timer:
                            value = compute()
                        should_cache = cache_if(value) if cache_if is not None else True
                        if should_cache:
                            _cache.set(fresh_key, value, ttl)
                            if allow_stale:
                                _cache.set(stale_key, value, stale_ttl)
                        return "miss", value
                finally:
                    try:
                        sem.release()
                    except Exception:
                        pass

            pool = _account_executor if namespace in {"quick_trade_balance", "quick_trade_position"} else _executor
            if public or namespace == "watchlist_prices":
                from app.services.market.entitlements import submit_market
                fut = submit_market(pool, _run)
            else:
                fut = pool.submit(_run)
            _inflight[work_key] = fut
            created = True

    if created:
        def _cleanup(done: Future) -> None:
            with _inflight_lock:
                if _inflight.get(work_key) is done:
                    _inflight.pop(work_key, None)

        fut.add_done_callback(_cleanup)

    try:
        outcome, result = fut.result(timeout=max(0.1, float(timeout_sec or 0.1)))
        if namespace == "indicator_kline" and not result and stale is not None:
            return report("stale", stale)
        return report(outcome if created else "joined", result)
    except FuturesTimeoutError:
        if stale is not None:
            logger.info("request guard timeout; serving stale cache for %s", work_key)
            return report("stale", stale)
        raise RequestGuardError("Request timed out, please retry shortly.", status_code=504)
    except Exception:
        if stale is not None:
            logger.info("request guard failed; serving stale cache for %s", work_key, exc_info=True)
            return report("stale", stale)
        raise
