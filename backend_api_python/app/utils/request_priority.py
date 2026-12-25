"""Carry urgency through selected calls without propagating account context."""

from contextlib import contextmanager
from contextvars import ContextVar
from enum import IntEnum

from app.utils.manual_exchange_request import is_manual_exchange_request


class Priority(IntEnum):
    NORMAL = 0
    LIVE_DATA = 1
    CRITICAL = 2


_priority = ContextVar("exchange_request_priority", default=Priority.NORMAL)
_position_quotes = ContextVar("position_quotes", default=False)


def reading_positions() -> bool:
    return _position_quotes.get()


@contextmanager
def position_quotes():
    """Keep a held-quote request out of bulk scan queues, including fallbacks."""
    token = _position_quotes.set(True)
    try:
        yield
    finally:
        _position_quotes.reset(token)


def current_priority() -> Priority:
    return Priority.CRITICAL if is_manual_exchange_request() else _priority.get()


@contextmanager
def request_priority(priority: Priority = Priority.CRITICAL):
    token = _priority.set(max(_priority.get(), priority))
    try:
        yield
    finally:
        _priority.reset(token)
