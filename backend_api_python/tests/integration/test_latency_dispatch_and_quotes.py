"""Isolated PostgreSQL/Redis checks; never construct an exchange trading client."""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest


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
                "qd_strategies_trading", "strategy_runs", "qd_strategy_virtual_orders",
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
