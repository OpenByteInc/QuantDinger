import threading
import sqlite3
from types import SimpleNamespace

from app.services.pending_orders.dispatch_scheduler import AccountDispatchScheduler
from app.services.pending_order_loops import PendingOrderLoops
from app.services.pending_orders.claims import PENDING_ACCOUNT_HEADS_SQL


def test_pending_heads_prioritize_stops_preserving_symbol_order_and_mode():
    db = sqlite3.connect(":memory:")
    db.create_function("BTRIM", 1, str.strip)
    db.execute("""CREATE TABLE pending_orders (id INTEGER, credential_id, symbol, priority,
        execution_mode DEFAULT 'live', status DEFAULT 'pending', attempts DEFAULT 0,
        max_attempts DEFAULT 10, last_error, updated_at)""")
    db.executemany("INSERT INTO pending_orders(id,credential_id,symbol,priority) VALUES (?,?,?,?)", [
        (1, 7, "A", 0), (2, 7, "B", 0), (3, 7, "C", 30), (4, 7, "C", 40),
        (5, 8, "C", 20), (6, 7, "D", 30), (7, 8, "E", 0),
    ])
    db.execute("INSERT INTO pending_orders VALUES (8,7,'A',0,'signal','pending',0,10,'',0)")
    sql = PENDING_ACCOUNT_HEADS_SQL.replace("%s", "?").replace("NOW() - INTERVAL '5 seconds'", "0")

    def heads(live=True):
        return [row[0] for row in db.execute(sql, (live, live, 50))]

    assert heads() == [3, 5]
    db.execute("UPDATE pending_orders SET last_error='positionOwnership.ordersPending', updated_at=1 WHERE id=3")
    assert heads() == [6, 5]
    db.execute("UPDATE pending_orders SET last_error='' WHERE id=3")
    assert heads(False) == [8]
    db.execute("UPDATE pending_orders SET status='sent' WHERE id=3")
    assert heads() == [4, 5]
    db.execute("UPDATE pending_orders SET attempts=10 WHERE id IN (4,6)")
    assert heads() == [5, 1]
    db.executemany("INSERT INTO pending_orders(id,credential_id,symbol,priority) VALUES (?,?,?,?)", [
        (9, None, "A", 0), (10, 0, "A", 35),
    ])
    assert heads() == [10, 5, 1]
    db.close()


def test_broker_pass_wakes_during_slow_maintenance_and_stops_with_lease():
    worker = PendingOrderLoops()
    worker._init_dispatch()
    worker._stop_event = threading.Event()
    worker.lease_guard = lambda: True
    worker.poll_interval_sec = 10
    passes = []

    def sync():
        passes.append(True)
        if len(passes) == 1:
            worker._broker_sync_wake.set()
        else:
            worker._stop_event.set()
            worker._broker_sync_wake.set()

    worker._sync_alpaca_sent_orders = sync
    thread = threading.Thread(target=worker._run_broker_sync_loop, daemon=True)
    thread.start()
    thread.join(1)
    assert not thread.is_alive() and len(passes) == 2
    worker._stop_event.clear()
    worker.lease_guard = lambda: worker._stop_event.set() or False
    worker.poll_interval_sec = 0.001
    worker._run_broker_sync_loop()
    assert len(passes) == 2


def test_new_acknowledgement_interrupts_fee_backlog_without_dropping_later_work():
    from app.services.pending_order_worker import PendingOrderWorker

    worker = object.__new__(PendingOrderWorker)
    worker._init_dispatch()
    worker._stop_event = threading.Event()
    worker.lease_guard = None
    worker.poll_interval_sec = 20
    seen = []
    rows = [{"id": 1, "status": "filled"}, {"id": 2, "status": "cancelled"}]
    worker._fetch_alpaca_sent_orders = lambda **kw: list(rows)

    def reconcile(row, **kw):
        rows.remove(row)
        seen.append(row["id"])
        if row["id"] == 1:
            rows.insert(0, {"id": 3, "status": "sent"})
            worker._broker_sync_wake.set()
        if not rows:
            worker._stop_event.set()

    worker._sync_one_alpaca_sent_order = reconcile
    thread = threading.Thread(target=worker._run_broker_sync_loop, daemon=True)
    thread.start()
    thread.join(2)
    assert not thread.is_alive()
    assert seen == [1, 3, 2]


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
