import threading
from types import SimpleNamespace

from app.services.pending_orders.dispatch_scheduler import AccountDispatchScheduler
from app.services.pending_order_loops import PendingOrderLoops


def test_slow_account_does_not_block_another_and_queue_is_bounded():
    release = threading.Event()
    first = threading.Event()
    second = threading.Event()
    def dispatch(row):
        (first if row["credential_id"] == 1 else second).set()
        release.wait(2)
    scheduler = AccountDispatchScheduler(dispatch, capacity=2)
    try:
        assert scheduler.submit({"id": 1, "credential_id": 1})
        assert first.wait(1)
        assert not scheduler.submit({"id": 2, "credential_id": 1})
        assert scheduler.submit({"id": 3, "credential_id": 2})
        assert second.wait(1)
        assert not scheduler.submit({"id": 4, "credential_id": 3})
    finally:
        release.set()
        scheduler.close()
    assert scheduler.idle
    assert not scheduler.submit({"id": 5, "credential_id": 4})


def test_failed_dispatch_releases_lane_and_notifies():
    notified = threading.Event()
    def dispatch(_row):
        raise RuntimeError("failure")
    scheduler = AccountDispatchScheduler(dispatch, on_ready=notified.set)
    try:
        assert scheduler.submit({"credential_id": 1})
        assert notified.wait(1)
        assert scheduler.idle
        assert scheduler.submit({"credential_id": 1})
    finally:
        scheduler.close()


def test_restart_waits_for_inflight_dispatch_and_closes_previous_pool():
    release, started = threading.Event(), threading.Event()
    def dispatch(_row):
        started.set()
        release.wait(2)
    worker = SimpleNamespace(_dispatch_claimed=dispatch)
    PendingOrderLoops._init_dispatch(worker)
    assert PendingOrderLoops._start_dispatch(worker)
    previous = worker._dispatch_scheduler
    try:
        assert previous.submit({"credential_id": 1})
        assert started.wait(1)
        assert not PendingOrderLoops._start_dispatch(worker)
        assert worker._dispatch_scheduler is previous
        release.set()
        assert worker._dispatch_wake[True].wait(1)
        assert PendingOrderLoops._start_dispatch(worker)
        assert not previous.submit({"credential_id": 2})
        assert worker._dispatch_scheduler.submit({"credential_id": 2})
    finally:
        release.set()
        previous.close()
        worker._dispatch_scheduler.close()


def test_same_account_race_claims_only_one_local_dispatch_lane():
    from concurrent.futures import ThreadPoolExecutor
    release = threading.Event()
    barrier = threading.Barrier(12)
    scheduler = AccountDispatchScheduler(lambda _: release.wait(3))
    def submit(index):
        barrier.wait(timeout=2)
        return scheduler.submit({"id": index, "user_id": 1, "credential_id": 7})
    try:
        with ThreadPoolExecutor(12) as pool:
            assert sum(pool.map(submit, range(12))) == 1
    finally:
        release.set()
        scheduler.close()


def test_dispatch_requires_claim_and_valid_lease():
    calls = []
    worker = SimpleNamespace(
        _stop_event=threading.Event(), _sync_wake=threading.Event(), lease_guard=lambda: False,
        _mark_processing=lambda **kw: calls.append("claim"),
        _dispatch_one=lambda row: calls.append("send"),
    )
    PendingOrderLoops._dispatch_claimed(worker, {"id": 1})
    assert calls == []
    worker.lease_guard = lambda: True
    PendingOrderLoops._dispatch_claimed(worker, {"id": 1})
    assert calls == ["claim"]
    worker._mark_processing = lambda **kw: True
    PendingOrderLoops._dispatch_claimed(worker, {"id": 1})
    assert calls == ["claim", "send"]
    assert worker._sync_wake.is_set()


def test_notification_failure_cannot_fail_durable_enqueue(monkeypatch):
    from app.services.pending_orders import wakeup
    monkeypatch.delenv("SKIP_STARTUP_HOOKS", raising=False)
    monkeypatch.setattr(wakeup, "_retry_after", 0)
    monkeypatch.setattr(wakeup, "_producer", SimpleNamespace(publish=lambda e: (_ for _ in ()).throw(RuntimeError())))
    request = SimpleNamespace(exchange_id="okx", credential_id=1, market_type="swap", strategy_id=2, execution_mode="live")
    wakeup.notify_order_enqueued(request, 3)
    assert wakeup._retry_after > 0


def test_notification_during_dispatch_is_not_lost_before_wait():
    stop = threading.Event()
    wake = threading.Event()
    ticks = []
    def tick(**kwargs):
        ticks.append(kwargs)
        if len(ticks) == 1:
            wake.set()
        else:
            stop.set()
            wake.set()
    worker = SimpleNamespace(_stop_event=stop, _dispatch_wake={True: wake},
                             _tick=tick, poll_interval_sec=10)
    thread = threading.Thread(target=PendingOrderLoops._run_loop, args=(worker, True), daemon=True)
    thread.start()
    try:
        thread.join(1)
        assert not thread.is_alive() and len(ticks) == 2
    finally:
        stop.set()
        wake.set()
        thread.join(1)


def test_polling_recovers_work_without_any_notification():
    stop = threading.Event()
    wake = threading.Event()
    ticks = []
    def tick(**kwargs):
        ticks.append(kwargs)
        if len(ticks) == 2:
            stop.set()
    worker = SimpleNamespace(_stop_event=stop, _dispatch_wake={True: wake},
                             _tick=tick, poll_interval_sec=0.01)
    thread = threading.Thread(target=PendingOrderLoops._run_loop, args=(worker, True), daemon=True)
    thread.start()
    try:
        thread.join(1)
        assert not thread.is_alive() and len(ticks) == 2
    finally:
        stop.set()
        wake.set()
        thread.join(1)
