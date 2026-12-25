"""Short-lived, public trading rules for disposable strategy clients."""

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
import threading
import time


_enabled = ContextVar("strategy_public_specs", default=False)
_entries = OrderedDict()
_lock = threading.Lock()
_TTL = 45


@contextmanager
def strategy_specs():
    token = _enabled.set(True)
    try:
        yield
    finally:
        _enabled.reset(token)


def entry_specs(dispatch):
    @wraps(dispatch)
    def run(worker, *, order_row, payload, **kwargs):
        signal = order_row.get("signal_type") or payload.get("signal_type")
        if signal in {"open_long", "open_short", "add_long", "add_short"}:
            with strategy_specs():
                return dispatch(worker, order_row=order_row, payload=payload, **kwargs)
        return dispatch(worker, order_row=order_row, payload=payload, **kwargs)
    return run


def _compact(value):
    return str(value or "").replace("/", "").replace("_", "").replace("-", "").upper()


def _usable(result, identity, native):
    if not isinstance(result, dict) or not native:
        return False
    meta = result.get("_meta", result)
    if not isinstance(meta, dict) or _compact(meta.get(identity)) != native:
        return False
    if "_meta" in result:
        return (meta.get("status") == "TRADING" and bool(result.get("LOT_SIZE"))
                and meta.get("isSpotTradingAllowed") is not False)
    return any(result.get(field) not in (None, "") for field in (
        "quantityPrecision", "quantityStep", "quantityPlace", "lotSizeFilter", "amount_precision",
        "quanto_multiplier", "contract_size", "amount-precision", "ap",
    ))


def public_spec(identity):
    """Cache positive, exact-symbol public metadata only. No account reads or prices."""
    def decorate(read):
        @wraps(read)
        def cached(client, **params):
            endpoint = getattr(client, "base_url", "")
            if not _enabled.get() or not endpoint:
                return read(client, **params)
            native = _compact(params.get("symbol") or params.get("contract"))
            key = (type(client), read.__name__, endpoint, getattr(client, "spot_base_url", ""),
                   getattr(client, "futures_base_url", ""), getattr(client, "simulated_trading", False),
                   getattr(client, "enable_demo_trading", False), params.get("category"),
                   getattr(client, "market_type", ""), getattr(client, "api_family", ""), native)
            now = time.monotonic()
            with _lock:
                entry = _entries.get(key)
                if entry and entry[0] > now:
                    _entries.move_to_end(key)
                    return deepcopy(entry[1])
            # Never queue a live exit behind a slow warmup request.
            result = read(client, **params)
            if not _usable(result, identity, native):
                return result
            with _lock:
                previous = _entries.get(key)
                if not previous or previous[0] <= now + _TTL:
                    _entries[key] = (now + _TTL, deepcopy(result))
                    _entries.move_to_end(key)
                    if len(_entries) > 1024:
                        _entries.popitem(last=False)
            return result
        return cached
    return decorate
