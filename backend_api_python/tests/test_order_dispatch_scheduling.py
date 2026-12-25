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
    sql = PENDING_ACCOUNT_HEADS_SQL.replace("id <> ALL(%s::bigint[])", "id NOT IN (SELECT value FROM json_each(%s))")
    sql = sql.replace("%s", "?")
    for seconds in (5, 10):
        sql = sql.replace(f"NOW() - INTERVAL '{seconds} seconds'", str(5 - seconds))

    def heads(live=True, delayed="[]"):
        return [row[0] for row in db.execute(sql, (live, live, delayed, 50))]

    assert heads() == [3, 5]
    assert heads(delayed="[3]") == [6, 5]
    db.execute("UPDATE pending_orders SET last_error='positionOwnership.ordersPending', updated_at=1 WHERE id=3")
    assert heads() == [6, 5]
    db.execute("UPDATE pending_orders SET last_error='forthright.readThrottled', updated_at=-4 WHERE id=3")
    assert heads() == [6, 5]
    db.execute("UPDATE pending_orders SET updated_at=-6 WHERE id=3")
    assert heads() == [3, 5]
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


def test_restart_waits_for_inflight_dispatch_and_closes_previous_pool(monkeypatch):
    from app.utils import db_postgres

    monkeypatch.setattr(db_postgres, "connection_pool_capacity", lambda: 32)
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


def test_default_worker_preserves_two_exit_slots_with_24_entries(monkeypatch):
    from app.utils import db_postgres

    monkeypatch.delenv("PENDING_ORDER_ACCOUNT_CONCURRENCY", raising=False)
    monkeypatch.delenv("PENDING_ORDER_VENUE_CONCURRENCY", raising=False)
    monkeypatch.setattr(db_postgres, "connection_pool_capacity", lambda: 32)
    release = threading.Event()
    exits = {"close_long": threading.Event(), "reduce_short": threading.Event()}

    def dispatch(row):
        if row["signal_type"] in exits:
            exits[row["signal_type"]].set()
        release.wait(5)

    worker = SimpleNamespace(_dispatch_claimed=dispatch)
    PendingOrderLoops._init_dispatch(worker)
    assert PendingOrderLoops._start_dispatch(worker)
    scheduler = worker._dispatch_scheduler
    try:
        assert (scheduler.capacity, scheduler.venue_capacity) == (24, 8)
        for i, venue in enumerate(("binance", "okx", "forthright")):
            for j in range(8):
                account = i * 8 + j + 1
                assert scheduler.submit(dict(user_id=account, credential_id=account, exchange_id=venue,
                                             signal_type="open_long", symbol="TEST"))
            assert not scheduler.submit(dict(user_id=25, credential_id=25, exchange_id=venue, signal_type="open_long"))
        assert not scheduler.submit(dict(user_id=25, credential_id=25, exchange_id="gate", signal_type="add_long"))
        assert scheduler.submit(dict(user_id=25, credential_id=25, exchange_id="forthright", signal_type="close_long"))
        assert scheduler.submit(dict(user_id=26, credential_id=26, exchange_id="binance", signal_type="reduce_short"))
        assert all(event.wait(2) for event in exits.values())
        assert scheduler.full
    finally:
        release.set()
        scheduler.close()


def test_worker_limits_concurrency_to_database_headroom(monkeypatch):
    from app.utils import db_postgres

    for configured, pool_size, expected in [
        ("", 16, 8), ("4", 32, 4), ("120", 16, 8), ("120", 32, 24), ("120", 112, 80),
    ]:
        worker = PendingOrderLoops()
        worker._init_dispatch()
        monkeypatch.setenv("PENDING_ORDER_ACCOUNT_CONCURRENCY", configured)
        monkeypatch.setattr(db_postgres, "connection_pool_capacity", lambda size=pool_size: size)
        assert worker._start_dispatch()
        try:
            assert worker._dispatch_scheduler.capacity == expected
        finally:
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


def test_batch_reserves_slots_before_claim_and_skips_unowned_rows():
    entered = threading.Event()
    sent = []
    batches = []
    scheduler = AccountDispatchScheduler(lambda _: None, capacity=3, venue_capacity=1)

    def claim(rows):
        assert sent == []
        batches.append([r["id"] for r in rows])
        return {3}

    def send(row):
        sent.append(row["id"])
        entered.set()

    orders = [dict(id=i, credential_id=i, user_id=i, exchange_id=v, signal_type="open_long",
                   dispatch_version="7") for i, v in enumerate(("webull", "webull", "bybit", "ibkr"), 1)]
    try:
        scheduler.submit_ready(orders, claim=claim, send=send, active=lambda: True)
        assert entered.wait(2)
    finally:
        scheduler.close()
    assert batches == [[1, 3, 4]]
    assert sent == [3]


def test_lease_loss_during_claim_releases_only_the_unsent_revision():
    running = threading.Event()
    running.set()
    released = threading.Event()
    sent = []
    scheduler = AccountDispatchScheduler(sent.append)

    def claim(rows):
        running.clear()
        return {1: "42"}

    try:
        scheduler.submit_ready([dict(id=1, dispatch_version="41")], claim=claim, send=sent.append,
                               active=running.is_set, release=lambda i, rev: released.set() if (i, rev) == (1, "42") else None)
        assert released.wait(2)
        assert not sent
    finally:
        scheduler.close()


def test_slow_broker_does_not_block_other_venues_or_reserve_exits():
    release, started, exited = threading.Event(), threading.Event(), threading.Event()
    scheduler = AccountDispatchScheduler(lambda row: exited.set(), capacity=2, venue_capacity=1)
    row = dict(id=1, user_id=1, credential_id=1, exchange_id="forthright", symbol="TSLA",
               signal_type="open_long", dispatch_version="5")
    try:
        scheduler.submit_ready([row], claim=lambda _: {1}, active=lambda: True,
                               send=lambda _: (started.set(), release.wait(5)))
        assert started.wait(2)
        other = dict(row, id=2, user_id=2, credential_id=2)
        assert not scheduler.submit(other)
        assert not scheduler.submit(dict(row, symbol="NVDA", signal_type="close_long"))
        assert scheduler.submit(dict(other, exchange_id="okx"), dispatch=lambda _: release.wait(5))
        assert scheduler.submit(dict(row, id=3, user_id=3, credential_id=3, signal_type="close_long"))
        assert exited.wait(2)
    finally:
        release.set()
        scheduler.close()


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
