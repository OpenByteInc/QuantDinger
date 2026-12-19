"""Isolated PostgreSQL/Redis checks; never construct an exchange trading client."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest


STOCK_SYNC = ("alpaca", "forthright", "webull", "tiger")
EXCHANGE_SYNC = ("ibkr", "binance", "okx", "bybit", "bitget", "gate", "htx")


@pytest.fixture
def queue_db(monkeypatch):
    dsn = os.getenv("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("QD_TEST_POSTGRES_DSN is required")
    import psycopg2
    from psycopg2 import sql
    from psycopg2.pool import ThreadedConnectionPool
    from app.utils import db_postgres as pg

    schema = "qd_latency_" + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    pool = None
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            for table in (
                "pending_orders", "strategy_runtime_state", "qd_strategy_runtime_leases", "strategy_order_intents",
                "qd_strategies_trading", "strategy_runs", "qd_strategy_virtual_orders", "qd_strategy_trades",
            ):
                cur.execute(sql.SQL("CREATE TABLE {}.{} (LIKE public.{} INCLUDING DEFAULTS INCLUDING INDEXES)").format(
                    sql.Identifier(schema), sql.Identifier(table), sql.Identifier(table)))
        pool = ThreadedConnectionPool(1, 16, dsn, options=f"-c search_path={schema}")
        monkeypatch.setattr(pg, "_get_connection_pool", lambda: pool)
        monkeypatch.setattr(pg, "_acquire_conn_with_wait", lambda p: p.getconn())
        def query(statement, params=()):
            with pg.get_pg_connection() as db:
                cur = db.cursor()
                cur.execute(statement, params)
                rows = cur.fetchall() if cur._cursor.description else []
                db.commit()
                cur.close()
                return rows
        yield query
    finally:
        if pool:
            pool.closeall()
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def insert_order(query, order_id, credential, *, fence=0):
    query("""INSERT INTO pending_orders
        (id,user_id,strategy_id,credential_id,symbol,signal_type,market_type,execution_mode,
         status,amount,price,idempotency_key,runtime_fencing_token,payload_json)
        VALUES (%s,1,1,%s,'BTC/USDT','open_long','swap','live','pending',1,100,%s,%s,'{}')""",
        (order_id, credential, f"latency-{order_id}", fence))


def test_database_claim_is_exclusive_under_simultaneous_dispatch(queue_db):
    from app.services.pending_orders.claims import claim_pending_order
    insert_order(queue_db, 1, 1)
    start = threading.Barrier(12)
    def claim(_):
        start.wait(timeout=3)
        return claim_pending_order(1)
    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(claim, range(12)))
    assert sum(results) == 1
    row = queue_db("SELECT status, attempts FROM pending_orders WHERE id=1")[0]
    assert row["status"] == "processing" and row["attempts"] == 1


def test_account_backlog_does_not_hide_other_accounts_and_stale_fence_is_rejected(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.claims import claim_pending_order
    for order in range(1, 15):
        insert_order(queue_db, order, 1)
    insert_order(queue_db, 15, 2)
    insert_order(queue_db, 16, 3, fence=9)
    worker = SimpleNamespace(_stale_processing_sec=0)
    rows = PendingOrderWorker._fetch_pending_orders(worker, limit=3, live=True)
    assert [row["id"] for row in rows] == [1, 15, 16]
    assert not claim_pending_order(16)
    assert queue_db("SELECT last_error FROM pending_orders WHERE id=16")[0]["last_error"] == 'strategyRuntime.staleFencingToken'


def test_stop_jumps_other_symbols_but_preserves_same_symbol_dependencies(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    worker = SimpleNamespace(_stale_processing_sec=0)
    for order_id in range(1, 5):
        insert_order(queue_db, order_id, 1)
    queue_db("UPDATE pending_orders SET symbol='AAA' WHERE id IN (2,4)")
    queue_db("UPDATE pending_orders SET priority=30,signal_type='close_long' WHERE id IN (3,4)")
    def head():
        return PendingOrderWorker._fetch_pending_orders(worker, limit=1, live=True)[0]["id"]
    assert head() == 1
    queue_db("UPDATE pending_orders SET symbol='BBB' WHERE id=3")
    assert head() == 3
    queue_db("UPDATE pending_orders SET status='filled' WHERE id IN (2,3)")
    assert head() == 4


@pytest.mark.parametrize("venue", STOCK_SYNC + EXCHANGE_SYNC)
def test_batch_stop_takes_next_free_slot_without_preempting_inflight_order(queue_db, venue):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.claims import claim_pending_order
    from app.services.strategy_v2.live_execution import dispatch_priority

    worker = SimpleNamespace(_stale_processing_sec=0)
    symbols = [f"TEST{i}" for i in range(7)]
    for oid, symbol in enumerate(symbols, 1):
        insert_order(queue_db, oid, 1)
        action = "close_long" if oid in {1, 7} else "open_long"
        request = SimpleNamespace(execution_mode="live", action=action, client_order_id="",
                                  reason="stop_loss" if oid == 7 else "rebalance")
        queue_db("UPDATE pending_orders SET exchange_id=%s, symbol=%s, signal_type=%s, priority=%s WHERE id=%s",
                 (venue, symbol, action, dispatch_priority(request), oid))
        if oid == 1:
            assert claim_pending_order(1)
    assert queue_db("SELECT status FROM pending_orders WHERE id=1")[0]["status"] == "processing"
    queue_db("UPDATE pending_orders SET status='sent' WHERE id=1")
    dispatched = []
    for _ in range(6):
        row, = PendingOrderWorker._fetch_pending_orders(worker, limit=50, live=True)
        assert claim_pending_order(row["id"])
        dispatched.append(row["symbol"])
        queue_db("UPDATE pending_orders SET status='sent' WHERE id=%s", (row["id"],))
    assert dispatched == [symbols[-1], *symbols[1:-1]]


def test_reconciliation_partition_and_failed_read_fencing(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec, worker._fee_sync_retry_sec = 90, 300
    for order_id, venue in enumerate(STOCK_SYNC + EXCHANGE_SYNC, 1):
        insert_order(queue_db, order_id, order_id)
        queue_db("""UPDATE pending_orders SET status='sent', exchange_order_id='test', exchange_id=%s
                    WHERE id=%s""", (venue, order_id))
    assert {r["exchange_id"] for r in worker._fetch_live_sent_orders()} == set(EXCHANGE_SYNC)
    assert {r["exchange_id"] for r in worker._fetch_alpaca_sent_orders()} == set(STOCK_SYNC)
    assert not worker._claim_live_sent_order(2)
    assert not worker._claim_alpaca_sent_order(5)
    claimed = worker._claim_alpaca_sent_order(2)
    assert claimed and not worker._claim_alpaca_sent_order(2)
    worker._release_broker_read(claimed)
    assert not worker._claim_alpaca_sent_order(2)
    queue_db("UPDATE pending_orders SET updated_at=now()-interval '10 seconds' WHERE id=2")
    assert worker._claim_alpaca_sent_order(2)
    worker._release_broker_read(claimed)
    row = queue_db("SELECT status,attempts FROM pending_orders WHERE id=2")[0]
    assert row["status"] == "syncing" and row["attempts"] == 0


@pytest.mark.parametrize("venue", STOCK_SYNC + EXCHANGE_SYNC)
def test_slow_rest_response_cannot_undo_stream_fill(queue_db, venue):
    from app.services.pending_order_worker import PendingOrderWorker
    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec, worker._fee_sync_retry_sec = 90, 300
    insert_order(queue_db, 1, 1)
    queue_db("UPDATE pending_orders SET status='sent', exchange_order_id='test', exchange_id=%s", (venue,))
    args = dict(order_id=1, status="sent", exchange_status="open", filled=0, avg_price=0,
                exchange_response_json="{}")
    if venue in STOCK_SYNC:
        assert worker._claim_alpaca_sent_order(1)
        update = worker._update_alpaca_sent_order_snapshot
        args["final"] = False
    else:
        assert worker._claim_live_sent_order(1)
        update = worker._update_live_sent_order_snapshot
    queue_db("UPDATE pending_orders SET status='filled',filled=1,avg_price=100 WHERE id=1")
    update(**args)
    current = queue_db("SELECT status,filled,avg_price FROM pending_orders WHERE id=1")[0]
    assert current == {"status": "filled", "filled": 1, "avg_price": 100}


@pytest.mark.parametrize("status", ["filled", "cancelled"])
@pytest.mark.parametrize("venue", EXCHANGE_SYNC)
def test_exchange_read_failure_and_stale_claim_preserve_terminal_state(queue_db, status, venue):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.live_sync_recovery import restore_live_sent_order_after_sync_error

    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec, worker._fee_sync_retry_sec = 90, 300
    insert_order(queue_db, 1, 1)
    queue_db("""UPDATE pending_orders SET status=%s, exchange_id=%s, exchange_order_id='test',
                filled=1,avg_price=100 WHERE id=1""", (status, venue))
    claim = worker._claim_live_sent_order(1)
    with pytest.raises(ValueError, match="stale_snapshot"):
        worker._update_live_sent_order_snapshot(
            order_id=1, status="sent", exchange_status="unknown", filled=1, avg_price=100,
            exchange_response_json="{}",
        )
    old = {"id": 1, "sync_claimed_at": claim["updated_at"]}
    restore_live_sent_order_after_sync_error(old, TimeoutError())
    assert queue_db("SELECT status FROM pending_orders")[0]["status"] == status
    assert not worker._claim_live_sent_order(1)
    queue_db("UPDATE pending_orders SET updated_at=now()-interval '120 seconds'")
    assert worker._claim_live_sent_order(1)
    restore_live_sent_order_after_sync_error(old, TimeoutError())
    assert queue_db("SELECT status FROM pending_orders")[0]["status"] == "syncing"
    queue_db("UPDATE pending_orders SET updated_at=now()-interval '120 seconds'")
    assert worker._fetch_live_sent_orders()[0]["status"] == status


@pytest.mark.parametrize("venue", STOCK_SYNC)
@pytest.mark.parametrize("status", ["filled", "cancelled"])
@pytest.mark.parametrize("old_quantity", [0, 1])
def test_delayed_broker_read_cannot_replace_a_new_terminal_claim(queue_db, venue, status, old_quantity):
    from app.services.pending_order_worker import PendingOrderWorker
    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec, worker._fee_sync_retry_sec = 90, 300
    insert_order(queue_db, 1, 1)
    queue_db("UPDATE pending_orders SET status='sent', exchange_id=%s, exchange_order_id='test'", (venue,))
    first = worker._claim_alpaca_sent_order(1)
    assert first
    queue_db("UPDATE pending_orders SET status=%s, filled=1, avg_price=100, updated_at=now()", (status,))
    current = worker._claim_alpaca_sent_order(1)
    assert current
    with pytest.raises(ValueError, match="stale_snapshot"):
        worker._update_alpaca_sent_order_snapshot(
            order_id=1, status="sent", exchange_status="open", filled=old_quantity,
            avg_price=100, exchange_response_json="{}", final=False,
        )
    worker._release_broker_read(first)
    assert queue_db("SELECT status, updated_at FROM pending_orders")[0] == {
        "status": "syncing", "updated_at": current["updated_at"],
    }
    worker._release_broker_read(current)
    assert queue_db("SELECT status, filled FROM pending_orders")[0] == {"status": status, "filled": 1}


@pytest.mark.parametrize("status", ["filled", "cancelled"])
def test_broker_read_failure_preserves_prior_terminal_state(queue_db, status):
    from app.services.pending_order_worker import PendingOrderWorker
    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec, worker._fee_sync_retry_sec = 90, 300
    insert_order(queue_db, 1, 1)
    queue_db("""UPDATE pending_orders SET status=%s,exchange_id='webull',exchange_order_id='test',
                filled=1,avg_price=100 WHERE id=1""", (status,))
    claim = worker._claim_alpaca_sent_order(1)
    worker._release_broker_read(claim)
    assert queue_db("SELECT status FROM pending_orders")[0]["status"] == status
    assert not worker._claim_alpaca_sent_order(1)
    queue_db("UPDATE pending_orders SET updated_at=now()-interval '10 seconds'")
    assert worker._claim_alpaca_sent_order(1)
    queue_db("UPDATE pending_orders SET updated_at=now()-interval '120 seconds'")
    assert worker._fetch_alpaca_sent_orders()[0]["status"] == status


def _signal_order(query, *, strategy_status="running", epoch=3, resting=False):
    query("""INSERT INTO qd_strategies_trading
        (id,user_id,strategy_name,execution_mode,status,desired_runtime_epoch,market_type)
        VALUES (1,1,'queue-test','signal',%s,%s,'spot')""", (strategy_status, epoch))
    query("""INSERT INTO strategy_runs (id,strategy_id,user_id,runtime_epoch,runtime_status)
             VALUES (19,1,1,3,'running')""")
    query("""INSERT INTO strategy_order_intents
        (id,strategy_id,strategy_run_id,idempotency_key,symbol,side,status)
        VALUES (31,1,19,'queued','BTC/USDT','buy','submitted')""")
    query("""INSERT INTO pending_orders
        (id,user_id,strategy_id,strategy_run_id,order_intent_id,execution_mode,symbol,signal_type,
         market_type,amount,price,status,idempotency_key,payload_json)
        VALUES (81,1,1,19,31,'signal','BTC/USDT','open_long','spot',1,100,'processing','queued','{}')""")
    if resting:
        query("""INSERT INTO qd_strategy_virtual_orders
            (id,user_id,strategy_id,strategy_run_id,pending_order_id,order_intent_id,symbol,action,status)
            VALUES (91,1,1,19,81,31,'BTC/USDT','open_long','open')""")
    return dict(query("SELECT * FROM pending_orders WHERE id=81")[0])


@pytest.mark.parametrize("status,epoch,resting", [
    ("stopped", 3, False), ("running", 4, False), ("stopped", 3, True), ("running", 4, True),
])
def test_stale_signal_cannot_open_or_match_after_stop_or_restart(queue_db, status, epoch, resting):
    from app.services.virtual_trading import execute_virtual_signal_order

    row = _signal_order(queue_db, strategy_status=status, epoch=epoch, resting=resting)
    result = execute_virtual_signal_order(row, {"_virtual_fill_price": 95, "reason": "user_stop_and_close"})
    assert result["status"] == "cancelled"
    assert queue_db("SELECT status FROM pending_orders WHERE id=81")[0]["status"] == "cancelled"
    assert queue_db("SELECT status FROM strategy_order_intents WHERE id=31")[0]["status"] == "cancelled"
    assert not queue_db("SELECT id FROM qd_strategy_virtual_orders WHERE status <> 'cancelled'")


@pytest.mark.parametrize("resting", [False, True])
def test_stop_drains_only_signal_orders_and_late_delivery_cannot_revive_them(queue_db, resting):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.virtual_trading import cancel_virtual_limit_orders, execute_virtual_signal_order

    row = _signal_order(queue_db, strategy_status="stopped", resting=resting)
    insert_order(queue_db, 82, 2)
    assert cancel_virtual_limit_orders(1) == int(resting)
    assert cancel_virtual_limit_orders(1) == 0
    assert execute_virtual_signal_order(row, {})["status"] == "cancelled"
    PendingOrderWorker._mark_sent(SimpleNamespace(), order_id=81, preserve_intent_terminal=True)
    assert queue_db("SELECT status FROM pending_orders WHERE id=81")[0]["status"] == "cancelled"
    assert queue_db("SELECT status FROM strategy_order_intents WHERE id=31")[0]["status"] == "cancelled"
    assert queue_db("SELECT status FROM pending_orders WHERE id=82")[0]["status"] == "pending"


def test_quote_snapshots_share_demand_and_stream_limits_are_atomic():
    url = os.getenv("QD_TEST_REDIS_URL")
    if not url:
        pytest.skip("QD_TEST_REDIS_URL is required")
    import redis
    from app.services.market.quote_stream import QuoteSnapshotStore
    client = redis.Redis.from_url(url, decode_responses=True)
    first, second = QuoteSnapshotStore(client), QuoteSnapshotStore(client)
    first.prefix = second.prefix = "qd-latency-test:" + uuid4().hex + ":"
    rows = [{"asset_id": 1, "market": "Crypto", "symbol": "BTC/USDT"}]
    try:
        first.touch(rows)
        second.touch(rows)
        assert len(first.active()) == 1
        first.write(first.key(rows[0]), {"asset_id": 1, "price": 123, "received_at_ms": int(time.time() * 1000)})
        assert second.read(rows)[0]["price"] == 123
        assert not second.read(rows)[0]["stale"]
        assert second.read([{**rows[0], "asset_id": 2}]) == []
        with ThreadPoolExecutor(12) as pool:
            leases = [lease for lease in pool.map(lambda _: second.acquire_stream(1), range(12)) if lease]
        assert len(leases) == 3
        first.release_stream(leases.pop())
        assert second.acquire_stream(1)
        key = first.prefix + "sessions:1"
        for token in client.zrange(key, 0, -1):
            client.zadd(key, {token: time.time() - 1})
        assert first.acquire_stream(1)
        client.zadd(first.prefix + "active", {first.key(rows[0]): time.time() - 1})
        assert second.active() == {}
    finally:
        keys = list(client.scan_iter(match=first.prefix + "*"))
        if keys:
            client.delete(*keys)
        client.close()


def test_order_wakeup_crosses_real_kafka_and_stops_cleanly(monkeypatch):
    bootstrap = os.getenv("QD_TEST_KAFKA_BOOTSTRAP")
    if not bootstrap:
        pytest.skip("QD_TEST_KAFKA_BOOTSTRAP is required")
    from confluent_kafka.admin import AdminClient, NewTopic
    from app.services.pending_orders import wakeup

    topic = "qd.latency.test." + uuid4().hex
    admin = AdminClient({"bootstrap.servers": bootstrap})
    admin.create_topics([NewTopic(topic, 1, 1)])[topic].result(timeout=15)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", bootstrap)
    monkeypatch.setenv("KAFKA_TOPIC_ORDER_INTENT", topic)
    monkeypatch.setenv("KAFKA_AUTO_OFFSET_RESET", "earliest")
    monkeypatch.setenv("PENDING_ORDER_EVENTS_ENABLED", "true")
    monkeypatch.delenv("SKIP_STARTUP_HOOKS", raising=False)
    monkeypatch.setattr(wakeup, "_producer", None)
    monkeypatch.setattr(wakeup, "_retry_after", 0)
    consumer_class = wakeup.KafkaEventConsumer
    monkeypatch.setattr(wakeup, "KafkaEventConsumer", lambda **kwargs: consumer_class(
        **{**kwargs, "group_id": topic + ".consumer"}))
    stop, ready = threading.Event(), threading.Event()
    thread = threading.Thread(target=wakeup.consume_order_wakeups, args=(stop, ready.set), daemon=True)
    request = SimpleNamespace(exchange_id="binance", credential_id=1, market_type="swap", strategy_id=1, execution_mode="live")
    try:
        thread.start()
        wakeup.notify_order_enqueued(request, 100)
        assert ready.wait(10), "Durable enqueue notification never reached the worker"
        ready.clear()
        started = time.monotonic()
        wakeup.notify_order_enqueued(request, 101)
        assert ready.wait(2), "Warm consumer did not wake within two seconds"
        print(f"Kafka dispatch wakeup: {(time.monotonic() - started) * 1000:.1f} ms")
    finally:
        stop.set()
        thread.join(timeout=10)
        if wakeup._producer:
            wakeup._producer.close()
        admin.delete_topics([topic])[topic].result(timeout=15)
    assert not thread.is_alive()
