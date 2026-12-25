"""Bounded IBKR connections, each with a single owner for its asyncio socket."""

import asyncio
import atexit
import queue
import threading
import time
from concurrent.futures import Future
from functools import wraps
from itertools import count

from app.utils.local_brokers import require_local_desktop_brokers_allowed
from app.utils.logger import get_logger
from app.utils.request_priority import Priority, current_priority

logger = get_logger(__name__)


class OwnedSession:
    def __init__(self, config, client_class):
        self.config = config
        self._client_class = client_class
        self._queue = queue.PriorityQueue(maxsize=32)
        self._sequence = count()
        self._closed = False
        self._busy = False
        self._last_used = time.monotonic()
        self._thread = threading.Thread(target=self._serve, name="IBKROwner", daemon=True)
        self._thread.start()

    def _serve(self):
        loop = None
        client = None
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            client = self._client_class(self.config)
            while not self._closed or not self._queue.empty():
                try:
                    _, _, name, args, kwargs, future = self._queue.get(timeout=0.02)
                except queue.Empty:
                    if client.connected:
                        try:
                            client._ib.sleep(0.01)
                        except Exception:
                            client.disconnect()
                    continue
                self._busy = True
                try:
                    value = getattr(client, name)
                    future.set_result(value(*args, **kwargs) if callable(value) else value)
                except Exception as exc:
                    future.set_exception(exc)
                finally:
                    self._last_used = time.monotonic()
                    self._busy = False
        except Exception:
            logger.warning("IBKR connection owner stopped; queued submissions were rejected")
        finally:
            # Fail queued calls if initialization or the event pump terminates.
            # Never leave an HTTP request waiting on a dead owner thread.
            with _lock:
                self._closed = True
                while not self._queue.empty():
                    *_, future = self._queue.get_nowait()
                    future.set_exception(ConnectionError("IBKR connection owner stopped before submission"))
            try:
                if client is not None:
                    client.disconnect()
            finally:
                if loop is not None:
                    loop.close()

    def _call(self, name, *args, **kwargs):
        require_local_desktop_brokers_allowed(self.config.owner_user_id)
        future = Future()
        with _lock:
            if self._closed:
                raise ConnectionError("IBKR session closed before submission")
            try:
                # Reorder only ordinary quotes. Keep order, cancel and session
                # operations in submission order on the owning socket thread.
                quote = name == "get_quote" and current_priority() == Priority.NORMAL
                if quote and self._queue.qsize() >= self._queue.maxsize - 2:
                    raise queue.Full
                rank = time.monotonic() + (2.0 if quote else 0.0)
                self._queue.put_nowait((rank, next(self._sequence), name, args, kwargs, future))
                self._last_used = time.monotonic()
            except queue.Full:
                raise RuntimeError("IBKR session busy before submission") from None
        return future.result()

    @property
    def connected(self):
        return self._call("connected")

    def __getattr__(self, name):
        method = getattr(self._client_class, name)
        if name.startswith("_") or not callable(method):
            raise AttributeError(name)

        @wraps(method)
        def call(*args, **kwargs):
            return self._call(name, *args, **kwargs)
        return call


_sessions = {}
_lock = threading.Lock()


def prepared_session(config, client_class):
    config.owner_user_id = require_local_desktop_brokers_allowed(config.owner_user_id)
    key = (config.owner_user_id, config.host, config.port, config.client_id,
           config.account, config.readonly)
    with _lock:
        for old_key, session in list(_sessions.items()):
            if session._closed or (not session._busy and session._queue.empty() and time.monotonic() - session._last_used > 900):
                session._closed = True
                del _sessions[old_key]
        if key not in _sessions:
            if any(old[1:4] == key[1:4] for old in _sessions):
                raise ConnectionError("IBKR client ID is already assigned to another account context")
            if len(_sessions) >= 16:
                raise ConnectionError("IBKR connection capacity reached before submission")
            _sessions[key] = OwnedSession(config, client_class)
        return _sessions[key]


@atexit.register
def close_sessions():
    with _lock:
        for session in _sessions.values():
            session._closed = True
        _sessions.clear()
