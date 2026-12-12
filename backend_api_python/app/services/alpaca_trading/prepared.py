"""Bounded credential-scoped SDK reuse without sharing mutable HTTP sessions."""

import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar

from app.utils.security_fingerprint import opaque_fingerprint

_clients = OrderedDict()
_lock = threading.Lock()
reconciling = ContextVar("alpaca_reconciling", default=False)


class ReconciliationDeferred(Exception):
    """A previous authentication rejection is still within its retry window."""


@contextmanager
def reconciliation_scope(enabled):
    token = reconciling.set(enabled)
    try:
        yield
    finally:
        reconciling.reset(token)


class PooledSession:
    def request(self, method, url, **kwargs):
        from app.services.live_trading.http_transport import get_exchange_http_session

        kwargs.setdefault("timeout", (5, 15))
        return get_exchange_http_session().request(method, url, **kwargs)


def prepare_sdk_transport(sdk):
    # Authentication stays on each request; the shared adapter only owns sockets.
    session = getattr(sdk, "_session", None)
    if session is not None and not isinstance(session, PooledSession):
        session.close()
        sdk._session = PooledSession()
    if hasattr(sdk, "_retry"):
        sdk._retry = 0  # Order retries belong to durable reconciliation, not the SDK.


def prepared_client(config, *, scope, client_class):
    endpoint = config.base_url or ("https://paper-api.alpaca.markets" if config.paper else "https://api.alpaca.markets")
    key = opaque_fingerprint(scope, config.api_key, config.secret_key,
                             config.paper, endpoint, namespace="alpaca-prepared")
    with _lock:
        now = time.monotonic()
        entry = _clients.get(key)
        if entry and now - entry[0] < 900 and entry[2] is client_class:
            client = entry[1]
        else:
            client = client_class(config)
        _clients[key] = (now, client, client_class)
        _clients.move_to_end(key)
        while len(_clients) > 128:
            _clients.popitem(last=False)
    return client
