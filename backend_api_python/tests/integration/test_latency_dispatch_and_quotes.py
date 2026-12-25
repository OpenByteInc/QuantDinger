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
                "pending_orders", "qd_quick_trades", "strategy_runtime_state", "qd_strategy_runtime_leases", "strategy_order_intents",
                "qd_strategies_trading", "strategy_runs", "qd_strategy_virtual_orders", "qd_strategy_trades",
            ):
                cur.execute(sql.SQL("CREATE TABLE {}.{} (LIKE public.{} INCLUDING DEFAULTS INCLUDING INDEXES)").format(
                    sql.Identifier(schema), sql.Identifier(table), sql.Identifier(table)))
        pool = ThreadedConnectionPool(1, 16, dsn, options=f"-c search_path={schema} -c timezone=UTC")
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


@pytest.mark.parametrize("venue", STOCK_SYNC + EXCHANGE_SYNC)
def test_submission_and_repeated_ack_keep_one_binding_and_both_identifiers(queue_db, venue):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.claims import claim_pending_order

    for table in ("qd_live_order_bindings", "qd_live_order_binding_identifiers"):
        queue_db(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS INCLUDING INDEXES)")
    queue_db("""ALTER TABLE qd_live_order_binding_identifiers
                ADD FOREIGN KEY (binding_id) REFERENCES qd_live_order_bindings(id)""")
    insert_order(queue_db, 1, 73)
    market = "USStock" if venue in (*STOCK_SYNC, "ibkr") else "swap"
    symbol = "NVDA" if market == "USStock" else "BTC/USDT"
    queue_db("UPDATE pending_orders SET market_type=%s, symbol=%s", (market, symbol))
    assert claim_pending_order(1)
    worker = object.__new__(PendingOrderWorker)
    worker._prepare_submission(order_id=1, exchange_id=venue, market_type=market, client_order_id="cid")

    def identifiers():
        return queue_db("""SELECT b.id, b.exchange_id, b.credential_id, b.symbol, i.identifier_value, i.role
                           FROM qd_live_order_bindings b JOIN qd_live_order_binding_identifiers i
                           ON i.binding_id=b.id ORDER BY i.identifier_value""")

    first, = identifiers()
    assert first["identifier_value"] == "cid" and first["credential_id"] == 73
    assert first["exchange_id"] == venue and first["symbol"] == symbol and first["role"] == "entry"
    for _ in range(2):
        worker._mark_sent(1, exchange_id=venue, exchange_order_id="eid")
    assert identifiers() == [first, {**first, "identifier_value": "eid"}]
    assert queue_db("SELECT status, attempts FROM pending_orders") == [{"status": "sent", "attempts": 1}]


def test_dispatch_retains_opened_connections_without_preopening_or_raising_limit(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.utils import db_postgres as pg

    pool = pg._get_connection_pool()
    worker = SimpleNamespace(_stale_processing_sec=0, _dispatch_scheduler=SimpleNamespace(capacity=8))
    assert not PendingOrderWorker._fetch_pending_orders(worker, limit=8, live=True)
    assert pool.minconn == 11 and pool.maxconn == 16 and len(pool._pool) == 1
    worker._dispatch_scheduler.capacity = 80
    assert not PendingOrderWorker._fetch_pending_orders(worker, limit=80, live=True)
    assert pool.minconn == pool.maxconn == 16 and len(pool._pool) == 1


def test_order_session_commits_before_send_and_rolls_back_partial_ack(queue_db, monkeypatch):
    from psycopg2 import errors, extensions
    from app.services.live_trading.execution_lock import trade_execution_lock
    from app.services.pending_order_worker import PendingOrderWorker
    from app.utils import db_postgres as pg

    for table in ("qd_live_order_bindings", "qd_live_order_binding_identifiers"):
        queue_db(f"CREATE TABLE {table} (LIKE public.{table} INCLUDING DEFAULTS INCLUDING INDEXES)")
    insert_order(queue_db, 1, 73)
    queue_db("UPDATE pending_orders SET status='processing', order_intent_id=7, attempts=1")
    queue_db("""INSERT INTO strategy_order_intents (id,strategy_id,idempotency_key,symbol,side)
                VALUES (7,1,'test-ack','BTC/USDT','buy')""")
    queue_db("ALTER TABLE strategy_order_intents ADD CONSTRAINT reject_ack CHECK(status <> 'submitted')")
    worker = object.__new__(PendingOrderWorker)
    pool = pg._get_connection_pool()
    borrowed = []
    def checkout(p):
        borrowed.append(p.getconn())
        return borrowed[-1]

    monkeypatch.setattr(pg, "_acquire_conn_with_wait", checkout)
    with trade_execution_lock("test-lock"):
        worker._prepare_submission(order_id=1, exchange_id="binance", market_type="swap", client_order_id="cid")
        session, = borrowed
        assert session.get_transaction_status() == extensions.TRANSACTION_STATUS_IDLE
        assert queue_db("SELECT client_order_id FROM pending_orders") == [{"client_order_id": "cid"}]
        assert queue_db("SELECT client_order_id FROM qd_live_order_bindings") == [{"client_order_id": "cid"}]
        with pytest.raises(errors.CheckViolation):
            worker._mark_sent(1, exchange_id="binance", exchange_order_id="eid")
        assert session.get_transaction_status() == extensions.TRANSACTION_STATUS_IDLE
        assert queue_db("SELECT status FROM pending_orders") == [{"status": "processing"}]
        assert queue_db("SELECT exchange_order_id FROM qd_live_order_bindings") == [{"exchange_order_id": ""}]
        queue_db("ALTER TABLE strategy_order_intents DROP CONSTRAINT reject_ack")
        count = len(borrowed)
        worker._mark_sent(1, exchange_id="binance", exchange_order_id="eid")
        assert len(borrowed) == count
        assert queue_db("SELECT status FROM strategy_order_intents") == [{"status": "submitted"}]
        assert queue_db("SELECT exchange_order_id FROM qd_live_order_bindings") == [{"exchange_order_id": "eid"}]
        assert queue_db("SELECT pg_try_advisory_xact_lock(hashtextextended('test-lock',0)) AS free") == [{"free": False}]
    assert not session.autocommit and not pool._used
    assert queue_db("SELECT pg_try_advisory_xact_lock(hashtextextended('test-lock',0)) AS free") == [{"free": True}]


def test_unlock_failure_discards_locked_connection_and_releases_advisory_lock(queue_db, monkeypatch):
    from app.services.live_trading.execution_lock import trade_execution_lock
    from app.utils import db_postgres as pg

    execute = pg.PostgresCursor.execute

    def fail_unlock(cur, statement, *args, **kwargs):
        if "pg_advisory_unlock" in statement:
            raise RuntimeError("injected unlock failure")
        return execute(cur, statement, *args, **kwargs)

    monkeypatch.setattr(pg.PostgresCursor, "execute", fail_unlock)
    pool = pg._get_connection_pool()
    with trade_execution_lock("failed-release"):
        native, = pool._used.values()
        assert native.autocommit
    assert native.closed and not pool._used
    assert queue_db("SELECT pg_try_advisory_xact_lock(hashtextextended('failed-release',0)) AS free") == [{"free": True}]


def test_locked_order_session_respects_outer_accounting_and_thread_boundaries(queue_db):
    from app.services.live_trading.execution_lock import trade_execution_lock
    from app.utils import db_postgres as pg

    insert_order(queue_db, 1, 73)

    def pid():
        with pg.order_step_connection(pg.get_pg_connection, single_statement=True) as db:
            cur = db.cursor()
            cur.execute("SELECT pg_backend_pid() AS pid")
            return cur.fetchone()["pid"]

    with trade_execution_lock("outer"):
        outer = pid()
        with ThreadPoolExecutor(1) as executor:
            assert executor.submit(pid).result(timeout=3) != outer
        with trade_execution_lock("inner"):
            assert pid() != outer
        assert pid() == outer
        with pytest.raises(RuntimeError, match="abort"):
            with pg.get_pg_transaction() as transaction:
                with pg.order_step_connection(pg.get_pg_connection) as db:
                    assert db is transaction
                    db.cursor().execute("UPDATE pending_orders SET amount=99")
                    db.commit()
                raise RuntimeError("abort")
        assert pid() == outer
    assert queue_db("SELECT amount FROM pending_orders")[0]["amount"] == 1


def test_concurrent_intent_creators_share_one_id_and_preserve_review_result(queue_db):
    from app.services.strategy_runtime.order_intents import OrderIntentService

    queue_db("CREATE TABLE strategy_runtime_events (LIKE public.strategy_runtime_events INCLUDING ALL)")
    service = OrderIntentService(strategy_id=7, strategy_run_id=19)
    start = threading.Barrier(12)

    def create(_):
        start.wait(timeout=10)
        return service.create_intent(idempotency_key="same-order", symbol="BTC/USDT", side="buy")

    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(create, range(12)))
    assert len({result.id for result in results}) == 1 and results[0].id > 0
    assert sum(not result.existing for result in results) == 1
    queue_db("UPDATE strategy_order_intents SET status='ai_rejected'")
    replay = service.create_intent(idempotency_key="same-order", symbol="BTC/USDT", side="buy")
    assert replay.existing and replay.id == results[0].id and replay.status == "ai_rejected"
    assert queue_db("SELECT count(*) n FROM strategy_runtime_events") == [{"n": 1}]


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


def test_batch_claim_is_atomic_and_skips_updated_orders_and_stale_fences(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.claims import claim_pending_batch

    worker = SimpleNamespace(_stale_processing_sec=0, _dispatch_scheduler=object())
    for i in range(1, 13):
        insert_order(queue_db, i, i, fence=99 if i == 12 else 0)
    rows = PendingOrderWorker._fetch_pending_orders(worker, limit=12, live=True)
    queue_db("UPDATE pending_orders SET amount=22 WHERE id=11")
    barrier = threading.Barrier(4)

    def compete(_):
        barrier.wait(timeout=5)
        return set(claim_pending_batch(rows))

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(compete, range(4)))
    assert set.union(*results) == set(range(1, 11))
    assert sum(map(len, results)) == 10
    assert queue_db("SELECT count(*) n FROM pending_orders WHERE attempts=1 AND status='processing'")[0]["n"] == 10
    assert queue_db("SELECT status FROM pending_orders WHERE id=11")[0]["status"] == "pending"
    assert queue_db("SELECT last_error FROM pending_orders WHERE id=12")[0]["last_error"] == "strategyRuntime.staleFencingToken"


def test_unsent_release_cannot_overwrite_a_newer_claim(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.claims import claim_pending_batch, release_unsent_claim

    worker = SimpleNamespace(_stale_processing_sec=0, _dispatch_scheduler=object())
    insert_order(queue_db, 1, 1)

    def current():
        rows = PendingOrderWorker._fetch_pending_orders(worker, limit=1, live=True)
        return claim_pending_batch(rows)[1]

    original = current()
    release_unsent_claim(1, original)
    newer = current()
    assert newer != original
    release_unsent_claim(1, original)
    row = queue_db("SELECT status, attempts FROM pending_orders WHERE id=1")[0]
    assert row["status"] == "processing" and row["attempts"] == 1


def test_exit_refetches_changed_size_and_releases_if_dispatch_lease_expires(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker

    worker = object.__new__(PendingOrderWorker)
    worker._init_dispatch()
    worker._dispatch_scheduler = object()
    worker._stale_processing_sec = 0
    worker._stop_event = threading.Event()
    worker.lease_guard = None
    sent = []
    worker._dispatch_one = lambda row: sent.append(row["amount"])
    insert_order(queue_db, 1, 21)
    queue_db("UPDATE pending_orders SET exchange_id='gate', priority=35, signal_type='close_long'")
    old, = worker._fetch_pending_orders(limit=1, live=True)
    queue_db("UPDATE pending_orders SET amount=0.5 WHERE id=1")
    worker._dispatch_claimed(old)
    assert sent == []
    current, = worker._fetch_pending_orders(limit=1, live=True)
    checks = iter([True, False])
    worker.lease_guard = lambda: next(checks)
    worker._dispatch_claimed(current)
    assert sent == []
    worker.lease_guard = None
    current, = worker._fetch_pending_orders(limit=1, live=True)
    assert current["attempts"] == 0
    worker._dispatch_claimed(current)
    assert sent == [0.5]


def test_venue_balance_precedes_batch_limit_and_preserves_exit_priority(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker

    worker = SimpleNamespace(_stale_processing_sec=0, _dispatch_scheduler=object())
    venues = ("binance", "okx", "gate", "bitget", "bybit", "htx", "ibkr", *STOCK_SYNC)
    for i, venue in enumerate(["binance"] * 14 + list(venues[1:]) + ["forthright"], 1):
        insert_order(queue_db, i, i)
        queue_db("UPDATE pending_orders SET exchange_id=%s WHERE id=%s", (venue, i))
    queue_db("UPDATE pending_orders SET priority=35, signal_type='close_long' WHERE id=25")
    rows = PendingOrderWorker._fetch_pending_orders(worker, limit=12, live=True)
    assert rows[0]["id"] == 25
    assert {r["exchange_id"] for r in rows[1:]} == set(venues)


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


@pytest.mark.parametrize("parallel", [False, True])
def test_deferred_leverage_retries_do_not_hide_ready_accounts_or_reorder_symbols(queue_db, parallel):
    from app.services.pending_order_worker import PendingOrderWorker

    worker = SimpleNamespace(_stale_processing_sec=0, _dispatch_scheduler=object() if parallel else None)
    for order in range(1, 52):
        insert_order(queue_db, order, order)
    insert_order(queue_db, 52, 1)
    insert_order(queue_db, 53, 1)
    queue_db("UPDATE pending_orders SET exchange_id='okx'")
    queue_db("UPDATE pending_orders SET payload_json=%s WHERE id<=50",
             ('{"leverage_retry_not_before":4102444800}',))
    queue_db("UPDATE pending_orders SET symbol='ETH/USDT' WHERE id=53")

    def heads():
        return [r["id"] for r in PendingOrderWorker._fetch_pending_orders(worker, limit=50, live=True)]

    assert heads() == [51, 53]
    queue_db("UPDATE pending_orders SET payload_json=%s WHERE id=1",
             ('{"leverage_retry_not_before":1}',))
    assert heads() == [1, 51]


def test_parallel_exits_are_visible_and_same_symbol_remains_fifo(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    worker = SimpleNamespace(_stale_processing_sec=0, _dispatch_scheduler=object())
    for order in range(1, 6):
        insert_order(queue_db, order, 1)
    queue_db("UPDATE pending_orders SET exchange_id='binance'")
    queue_db("UPDATE pending_orders SET symbol='XAU/USDT' WHERE id IN (2,5)")
    queue_db("UPDATE pending_orders SET symbol='XAUT/USDT' WHERE id=3")
    queue_db("UPDATE pending_orders SET symbol='BTCUSDT' WHERE id=4")
    queue_db("UPDATE pending_orders SET priority=30, signal_type='close_long' WHERE id>1")
    rows = PendingOrderWorker._fetch_pending_orders(worker, limit=10, live=True)
    assert [r['id'] for r in rows] == [2, 3]


@pytest.mark.parametrize("venue", STOCK_SYNC + EXCHANGE_SYNC)
def test_missing_order_deadline_is_fenced_and_terminal(queue_db, venue):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.unresolved import expire_missing_submission

    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec = 60
    worker._fee_sync_retry_sec = 60
    stock = venue in STOCK_SYNC
    claim = worker._claim_alpaca_sent_order if stock else worker._claim_live_sent_order
    fetch = worker._fetch_alpaca_sent_orders if stock else worker._fetch_live_sent_orders
    insert_order(queue_db, 1, 1)
    queue_db("""INSERT INTO strategy_order_intents
        (id,strategy_id,strategy_run_id,idempotency_key,symbol,side,status,client_order_id)
        VALUES (7,1,5,'latency-1','CPRT','sell','submitted','qd-1')""")
    queue_db("""UPDATE pending_orders SET status='sent', exchange_id=%s, strategy_run_id=5,
        order_intent_id=7, client_order_id='qd-1', attempts=1, sent_at=NOW()-INTERVAL '23 hours'""", (venue,))
    fresh = claim(1)
    assert not expire_missing_submission(fresh)
    queue_db("""UPDATE pending_orders SET status='sent',sent_at=NOW()-INTERVAL '25 hours'""")
    old = claim(1)
    assert not expire_missing_submission(fresh)
    assert expire_missing_submission(old)
    assert not fetch() and not claim(1) and not worker._fetch_pending_orders(live=True)
    row = queue_db("SELECT * FROM pending_orders WHERE id=1")[0]
    assert row["status"] == "expired" and row["dispatch_note"] == "client_lookup_expired"
    assert row["attempts"] == 1 and row["client_order_id"] == "qd-1"
    assert queue_db("SELECT status FROM strategy_order_intents WHERE id=7")[0]["status"] == "expired"
    assert not queue_db("SELECT * FROM qd_strategy_trades")


def test_cprt_close_expires_only_after_negative_broker_lookup(queue_db, monkeypatch):
    from app.services import pending_order_worker as module
    from app.services.openapi_brokers import ForthrightClient
    from app.services.openapi_brokers.base import BrokerApiError

    worker = object.__new__(module.PendingOrderWorker)
    worker._fee_sync_retry_sec = 60
    worker._stale_processing_sec = 60
    insert_order(queue_db, 569168, 1)
    queue_db("""UPDATE pending_orders SET status='sent', exchange_id='forthright',
        symbol='CPRT', market_type='USStock', signal_type='close_long', amount=50.4316,
        client_order_id='qd-cprt', sent_at=NOW()-INTERVAL '13 days', attempts=1""")
    client = object.__new__(ForthrightClient)
    config = {"exchange_id": "forthright", "credential_id": 1}
    monkeypatch.setattr(module, "load_strategy_configs", lambda _: {"user_id": 1, "exchange_config": config})
    monkeypatch.setattr(module, "resolve_exchange_config", lambda cfg, user_id: cfg)
    monkeypatch.setattr(module, "create_client", lambda *_: client)
    def read(key):
        assert key == "qd-cprt"
        raise BrokerApiError("brokerAccounts.orderUnavailable")
    client.get_order_status_by_client_id = read
    worker._sync_one_alpaca_sent_order({"id": 569168})
    assert not worker._fetch_alpaca_sent_orders()
    row = queue_db("SELECT * FROM pending_orders WHERE id=569168")[0]
    assert row["status"] == "expired" and row["filled"] == 0 and row["attempts"] == 1


@pytest.mark.parametrize("late_change", [
    "filled=0.001", "avg_price=1", "exchange_order_id='real'", "executed_at=NOW()", "status='filled'",
])
def test_late_evidence_cannot_be_expired(queue_db, late_change):
    from app.services.pending_order_worker import PendingOrderWorker
    from app.services.pending_orders.unresolved import expire_missing_submission

    worker = object.__new__(PendingOrderWorker)
    worker._fee_sync_retry_sec = 60
    worker._stale_processing_sec = 60
    insert_order(queue_db, 1, 1)
    queue_db("""UPDATE pending_orders SET status='sent', exchange_id='binance',
        client_order_id='qt1', sent_at=NOW()-INTERVAL '25 hours'""")
    claim = worker._claim_live_sent_order(1)
    queue_db(f"UPDATE pending_orders SET {late_change} WHERE id=1")
    assert not expire_missing_submission(claim)
    assert queue_db("SELECT status FROM pending_orders WHERE id=1")[0]["status"] != "expired"


def test_quick_trade_lookup_rotation_and_late_protection(queue_db):
    from app.services.quick_trade.reconciliation import reconciliation_batch, recover_quick_order

    queue_db("""INSERT INTO qd_quick_trades
        (id,user_id,credential_id,exchange_id,client_order_id,symbol,status,created_at,raw_result)
        SELECT i,1,1,'bybit','qt'||i,'BTC/USDT','submitted', NOW()-INTERVAL '9 days',
          '{"_quick_trade":{"protection_status":"pending_fill"}}'::jsonb FROM generate_series(1,5) i""")
    client = SimpleNamespace(get_order=lambda **_: {})
    first = reconciliation_batch(0, 2, 1e-9)
    assert [r["id"] for r in first] == [1, 2]
    assert [r["id"] for r in reconciliation_batch(2, 2, 1e-9)] == [3, 4]
    assert not recover_quick_order(client, first[0], {})
    queue_db("""UPDATE qd_quick_trades SET filled_amount=0.01 WHERE id=2""")
    assert not recover_quick_order(client, first[1], {})
    rows = reconciliation_batch(2, 5, 1e-9)
    assert [r["id"] for r in rows] == [3, 4, 5, 2]
    queue_db("""UPDATE qd_quick_trades SET raw_result='{"_quick_trade":{"protection_status":"dispatching"}}'
                WHERE id=3""")
    assert not recover_quick_order(client, rows[0], {})
    assert queue_db("SELECT status FROM qd_quick_trades WHERE id=3")[0]["status"] == "submitted"
    client.get_order = lambda **_: {"orderId": "real-4", "orderLinkId": "qt4"}
    assert recover_quick_order(client, rows[1], {})
    assert queue_db("SELECT exchange_order_id FROM qd_quick_trades WHERE id=4")[0]["exchange_order_id"] == "real-4"


@pytest.mark.parametrize("venue", ["binance", "okx", "bitget", "bybit", "gate", "htx"])
def test_recovered_quick_trade_protects_each_increment_once(queue_db, monkeypatch, venue):
    from app.services import pending_order_worker as module
    from app.services.quick_trade import credentials, orders

    queue_db("""INSERT INTO qd_quick_trades
        (id,user_id,credential_id,exchange_id,client_order_id,symbol,side,market_type,tp_price,sl_price,
         status,created_at,raw_result)
        VALUES (1,1,1,%s,'qt1','BTC/USDT','buy','swap',110,90,'submitted',NOW()-INTERVAL '26 hours',
                '{"_quick_trade":{"protection_status":"pending_fill"}}')""", (venue,))
    worker = object.__new__(module.PendingOrderWorker)
    client = SimpleNamespace(get_order=lambda **_: {"orderId": "original", "clientOrderId": "qt1"})
    monkeypatch.setattr(credentials, "build_exchange_config", lambda *_: {"exchange_id": venue})
    monkeypatch.setattr(credentials, "create_exchange_client", lambda *a, **k: client)
    monkeypatch.setattr(module, "quick_trade_status_quantity", lambda *a, **k: (1, False))
    monkeypatch.setattr(module, "publish_account_change", lambda *_: None)
    monkeypatch.setattr("app.services.quick_trade.fee_reconciliation.fee_update_from_fill", lambda *a, **k: None)
    monkeypatch.setattr("app.services.live_trading.fee_quote.fee_to_quote", lambda *a, **k: 0)
    attached = []
    def protect(_, **params):
        assert params["tp_price"] == 110 and params["sl_price"] == 90
        attached.append(params["filled_qty"])
        return [{"orderId": str(len(attached))}]
    def fill(_, **params):
        assert params["order_id"] == "original"
        return {"filled": quantity, "avg_price": 100, "status": "partial" if quantity < 1 else "filled"}
    monkeypatch.setattr(orders, "attach_quick_trade_protection", protect)
    monkeypatch.setattr(orders, "enrich_fill", fill)
    for quantity in (0.25, 0.25, 1, 1):
        worker._sync_one_quick_trade_order(queue_db("SELECT * FROM qd_quick_trades WHERE id=1")[0])
    assert attached == [0.25, 0.75]
    row = queue_db("SELECT * FROM qd_quick_trades WHERE id=1")[0]
    assert row["status"] == "filled" and row["raw_result"]["_quick_trade"]["protected_filled_qty"] == 1


@pytest.mark.parametrize("venue", ["binance", "okx", "bitget", "bybit", "gate", "htx"])
def test_crypto_lookup_waits_for_final_read_but_never_resubmits(queue_db, monkeypatch, venue):
    from app.services import pending_order_worker as module

    worker = object.__new__(module.PendingOrderWorker)
    worker._fee_sync_retry_sec = 60
    worker._stale_processing_sec = 60
    insert_order(queue_db, 1, 1)
    queue_db("""UPDATE pending_orders SET status='sent', exchange_id=%s, client_order_id='qd1',
        sent_at=NOW()-INTERVAL '23 hours', attempts=1, signal_type='close_long'""", (venue,))
    cfg = {"exchange_id": venue, "credential_id": 1}
    monkeypatch.setattr(module, "load_strategy_configs", lambda _: {"user_id": 1, "exchange_config": cfg})
    monkeypatch.setattr(module, "resolve_exchange_config", lambda cfg, user_id: cfg)
    monkeypatch.setattr(module, "bind_instrument_product_contract", lambda cfg, *a, **k: cfg)
    client = SimpleNamespace(get_order=lambda **_: {})
    monkeypatch.setattr(module, "create_client", lambda *a, **k: client)
    worker._sync_one_live_sent_order({"id": 1})
    assert queue_db("SELECT status FROM pending_orders")[0]["status"] == "sent"
    assert not worker._fetch_live_sent_orders() and not worker._claim_live_sent_order(1)
    queue_db("""UPDATE pending_orders SET updated_at=NOW()-INTERVAL '3 minutes',
                sent_at=NOW()-INTERVAL '25 hours'""")
    worker._sync_one_live_sent_order({"id": 1})
    row = queue_db("SELECT * FROM pending_orders WHERE id=1")[0]
    assert row["status"] == "expired" and not worker._fetch_live_sent_orders()
    assert row["attempts"] == 1 and row["filled"] == 0


def test_transient_broker_failure_keeps_its_identity_and_only_retries_reads(queue_db):
    from app.services.pending_order_worker import PendingOrderWorker
    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec = 0
    worker._fee_sync_retry_sec = 60
    insert_order(queue_db, 1, 1)
    queue_db("""UPDATE pending_orders SET status='sent', exchange_id='forthright',
        symbol='CPRT', market_type='USStock', signal_type='close_long', amount=50.4316,
        client_order_id='qd-cprt', exchange_order_id='', sent_at=NOW()-INTERVAL '13 days', attempts=1""")
    first = worker._claim_alpaca_sent_order(1)
    worker._release_broker_read(first)
    row = queue_db("SELECT * FROM pending_orders WHERE id=1")[0]
    assert row["status"] == "sent" and row["dispatch_note"] == "broker_fill_sync:retry_900"
    assert row["client_order_id"] == "qd-cprt" and not row["exchange_order_id"] and row["attempts"] == 1
    queue_db("UPDATE pending_orders SET updated_at=NOW()-INTERVAL '120 seconds'")
    assert not worker._fetch_alpaca_sent_orders() and not worker._claim_alpaca_sent_order(1)
    queue_db("UPDATE pending_orders SET updated_at=NOW()-INTERVAL '901 seconds'")
    assert [r["id"] for r in worker._fetch_alpaca_sent_orders()] == [1]
    second = worker._claim_alpaca_sent_order(1)
    worker._release_broker_read(first)
    assert queue_db("SELECT status FROM pending_orders WHERE id=1")[0]["status"] == "syncing"
    registrations = []
    worker._register_pending_order_binding = lambda **kw: registrations.append(kw)
    def recover(claim):
        worker._bind_reconciled_exchange_order_id(
            order_id=1, exchange_id="forthright", market_type="USStock",
            client_order_id="qd-cprt", exchange_order_id="F42", broker_claimed_at=claim["updated_at"],
        )
    with pytest.raises(ValueError, match="staleOrderLookup"):
        recover(first)
    recover(second)
    assert len(registrations) == 1
    worker._release_broker_read(second)
    assert not worker._fetch_pending_orders(live=True)
    assert worker._fetch_alpaca_sent_orders()[0]["exchange_order_id"] == "F42"


def test_late_virtual_notification_preserves_newer_order_state(queue_db):
    from app.services.pending_orders.signal_execution import _record_delivery
    insert_order(queue_db, 1, 1)
    queue_db("UPDATE pending_orders SET execution_mode='signal', status='filled', dispatch_note='initial'")
    _record_delivery(1, "initial", "ok")
    _record_delivery(1, "initial", "stale")
    assert queue_db("SELECT dispatch_note FROM pending_orders")[0]["dispatch_note"] == "ok"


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
