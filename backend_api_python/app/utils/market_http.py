"""Keep public market-data connections separate from authenticated order traffic."""

import atexit
import os
import threading

import requests
from requests.adapters import HTTPAdapter


_pool_lock = threading.Lock()
_pool = None
_pool_pid = None
_local = threading.local()


def _adapter():
    global _pool, _pool_pid
    pid = os.getpid()
    if _pool_pid != pid:
        with _pool_lock:
            if _pool_pid != pid:
                _pool = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
                _pool_pid = pid
    return _pool


@atexit.register
def _close_pool():
    if _pool is not None:
        _pool.close()


def public_session() -> requests.Session:
    """Share sockets only. Headers and cookies must not travel between callers."""
    pool = _adapter()
    if getattr(_local, "pool", None) is not pool:
        client = requests.Session()
        client.mount("https://", pool)
        client.mount("http://", pool)
        _local.client = client
        _local.pool = pool
    _local.client.cookies.clear()
    return _local.client


def public_get(url, **kwargs):
    return public_session().get(url, **kwargs)
