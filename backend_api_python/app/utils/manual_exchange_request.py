"""Request-local policy for explicit, authenticated manual trading commands."""

from contextlib import contextmanager
from contextvars import ContextVar


_manual_request = ContextVar("manual_exchange_request", default=False)


def is_manual_exchange_request() -> bool:
    return _manual_request.get()


@contextmanager
def manual_exchange_request():
    """Let the venue accept or reject commands, including their required reads.

    This scope does not bypass authentication, execution locks, position checks,
    or exchange response handling. Background tasks retain their REST budgets.
    """
    token = _manual_request.set(True)
    try:
        yield
    finally:
        _manual_request.reset(token)
