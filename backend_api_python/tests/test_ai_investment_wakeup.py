"""Notifications are hints. Claims, authorization, quotes and risk still decide execution."""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import ai_investment_wakeup as wake
from app.services.ai_investment_runtime import InvestmentMailbox
from app.utils import db_postgres as pg


def mailbox():
    return InvestmentMailbox(7, 12, {"market": "Crypto", "frequency": "adaptive"})


def test_request_is_published_once_after_commit_only(monkeypatch):
    connection = Mock()

    @contextmanager
    def database():
        yield connection

    monkeypatch.setattr(pg, "get_pg_connection", database)
    send = Mock()
    monkeypatch.setattr(wake, "enqueue", send)
    box = mailbox()
    with pg.get_pg_transaction():
        box._queued(SimpleNamespace(rowcount=1), "first")
        box._queued(SimpleNamespace(rowcount=0), "duplicate")
        send.assert_not_called()
        assert box._waiting is None
    connection.commit.assert_called_once()
    send.assert_called_once_with(7, "first")
    with pytest.raises(ValueError), pg.get_pg_transaction():
        box._queued(SimpleNamespace(rowcount=1), "rolled-back")
        raise ValueError()
    assert send.call_count == 1
    assert box._waiting == "first"


def test_listener_scopes_wakes_and_does_not_replace_newer_registration(monkeypatch):
    monkeypatch.setenv("CACHE_ENABLED", "true")
    scheduler = Mock()
    listener = wake.InvestmentWakeups(scheduler)
    monkeypatch.setattr(listener, "_listen", lambda: None)
    old, box = mailbox(), mailbox()
    box._waiting = "a" * 32
    listener.register(old)
    listener.register(box)
    listener.unregister(old)
    for value in (None, b"bad", "invalid", "7:12:old", "7:11:" + box._waiting, "8:12:" + box._waiting):
        listener._deliver(value)
    scheduler.wake_strategy.assert_not_called()
    for _ in range(2):
        listener._deliver("7:12:" + box._waiting)
    scheduler.wake_strategy.assert_called_once_with(7)
    assert box._ready.is_set()
    listener.unregister(box)
    box._ready.clear()
    listener._deliver("7:12:" + box._waiting)
    assert not box._ready.is_set()
    listener.close()


def test_recovery_batches_only_unexpired_waiters_and_checks_run_and_cycle(monkeypatch):
    from contextlib import nullcontext

    db = Mock()
    cursor = db.cursor.return_value
    monkeypatch.setattr(wake, "get_pg_connection", lambda: nullcontext(db))
    scheduler = Mock()
    listener = wake.InvestmentWakeups(scheduler)
    boxes = {sid: InvestmentMailbox(sid, 12, {"market": "Crypto", "frequency": "adaptive"})
             for sid in range(1, 6)}
    listener._boxes = boxes
    listener._recover()
    db.cursor.assert_not_called()
    for sid in (1, 2, 3):
        boxes[sid]._wait_for("current")
    boxes[4]._wait_for("expired", 301)
    cursor.fetchall.return_value = [
        dict(strategy_id=1, run_id=12, cycle_id="current"),
        dict(strategy_id=2, run_id=11, cycle_id="current"),
        dict(strategy_id=3, run_id=12, cycle_id="earlier"),
    ]
    listener._next_check = 0
    listener._recover()
    listener._recover()
    cursor.execute.assert_called_once()
    assert cursor.execute.call_args.args[1] == ([1, 2, 3],)
    scheduler.wake_strategy.assert_called_once_with(1)
    assert not boxes[1].awaiting_result()
    listener._next_check = 0
    cursor.execute.side_effect = OSError()
    listener._recover()
    assert boxes[2].awaiting_result()
    scheduler.wake_strategy.assert_called_once_with(1)
    listener.close()


@pytest.mark.parametrize("blocked", [False, True])
def test_ready_hint_skips_timer_only(blocked):
    box = mailbox()
    box._waiting = "a" * 32
    box.next_poll = 130
    key = "Crypto:BTC/USDT@okx:spot"
    tick = SimpleNamespace(price_clock=101, execution_session_open=True, equity_positions=[],
                           active_prices={key: 100}, equity_stop_reason="", protected=set(), pending_count=0,
                           positions_prices_fresh=True, current_equity=100, risk_timestamp=None)
    box._observe = Mock(return_value={"prices": tick.active_prices})
    box._check_headlines = Mock()
    box._exchange = Mock(return_value=[])
    if blocked:
        box.trade_account = (3, 9)
        box.trade_block = "authorization_required"
        box._trade_gate = Mock(return_value=box.trade_block)

    def run(fn, *args):
        yield from ()
        return fn(*args)

    def poll():
        mode = "live" if blocked else "signal"
        list(box.poll_tick(tick, SimpleNamespace(run=run, invalidated=False), [{"key": key}], None, {}, mode))

    poll()
    box._exchange.assert_not_called()
    assert box.flag_ready(box._waiting)
    for field, value in (("execution_session_open", False), ("equity_stop_reason", "stop"),
                         ("pending_count", 1), ("protected", {key}), ("positions_prices_fresh", False)):
        original = getattr(tick, field)
        setattr(tick, field, value)
        poll()
        setattr(tick, field, original)
    box._exchange.assert_not_called()
    assert box._ready.is_set()
    poll()
    poll()
    if blocked:
        box._trade_gate.assert_called_once()
        box._exchange.assert_not_called()
        assert not box._ready.is_set() and box.next_poll == 131
        return
    box._exchange.assert_called_once()
    box._check_headlines.assert_not_called()
    assert not box._ready.is_set()
    tick.price_clock = 132
    poll()
    assert box._exchange.call_count == 2
    box._check_headlines.assert_called_once()


def test_sender_never_waits_for_worker_capacity(monkeypatch):
    capacity, senders = Mock(), Mock()
    monkeypatch.setattr(wake, "_capacity", capacity)
    monkeypatch.setattr(wake, "_senders", senders)
    monkeypatch.setenv("CELERY_TASKS_ENABLED", "false")
    wake.enqueue(7, "disabled")
    capacity.acquire.assert_not_called()
    monkeypatch.setenv("CELERY_TASKS_ENABLED", "true")
    capacity.acquire.return_value = False
    wake.enqueue(7, "busy")
    capacity.acquire.assert_called_once_with(blocking=False)
    senders.submit.assert_not_called()
    capacity.acquire.return_value = True
    senders.submit.side_effect = RuntimeError("shutdown")
    wake.enqueue(7, "shutdown")
    capacity.release.assert_called_once()


def test_unavailable_broker_and_cache_leave_recovery_enabled(monkeypatch):
    from app.tasks.ai_investment import allocate

    send = Mock(side_effect=OSError())
    monkeypatch.setattr(allocate, "apply_async", send)
    capacity = Mock()
    monkeypatch.setattr(wake, "_capacity", capacity)
    wake._send(7, "test")
    send.assert_called_once_with(args=(7, "test"), expires=300, retry=False)
    capacity.release.assert_called_once()
    client = Mock()
    client.publish.side_effect = OSError()
    monkeypatch.setattr(wake, "CacheManager", lambda: SimpleNamespace(redis_client=client))
    wake.notify_ready(7, 12, "test")
    client.publish.assert_called_once_with(wake._channel(), "7:12:test")
