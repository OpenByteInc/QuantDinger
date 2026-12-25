"""Opt-in PostgreSQL tests using an isolated schema and real fill writers.

Set QD_TEST_POSTGRES_DSN to a local PostgreSQL with the application schema.
Only table definitions are copied; account data and brokers are never used.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from uuid import uuid4

import pytest

from app.services.execution_streams import processor as module
from app.services.grid.resting_orders_repo import GridRestingOrderRepository
from app.services.live_trading import records
from app.services.live_trading.fill_accounting import posted_totals
from app.services.live_trading.leg_context import LegContext
from app.services.pending_order_worker import PendingOrderWorker
from app.services.pending_orders import fill_records
from app.utils import db_postgres as pg


@pytest.fixture
def projection(monkeypatch):
    dsn = os.environ.get("QD_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("QD_TEST_POSTGRES_DSN is required")
    import psycopg2
    from psycopg2 import sql
    from psycopg2.pool import ThreadedConnectionPool

    schema = "qd_projection_test_" + uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    tables = (
        "pending_orders",
        "qd_grid_resting_orders",
        "qd_live_order_bindings",
        "qd_live_order_binding_identifiers",
        "qd_quick_trades",
        "qd_execution_owner_projections",
        "qd_strategy_positions",
        "qd_strategy_trades",
        "strategy_order_fills",
        "strategy_order_intents",
    )
    pool = None
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            for table in tables:
                cur.execute(
                    sql.SQL("CREATE TABLE {}.{} (LIKE public.{} INCLUDING DEFAULTS INCLUDING INDEXES)").format(
                        sql.Identifier(schema), sql.Identifier(table), sql.Identifier(table)
                    )
                )
                # Do not consume production serial sequences through copied defaults.
                if table == "qd_execution_owner_projections":
                    continue
                cur.execute(
                    sql.SQL("CREATE SEQUENCE {}.{}").format(sql.Identifier(schema), sql.Identifier(table + "_test_id"))
                )
                cur.execute(
                    sql.SQL("ALTER TABLE {}.{} ALTER COLUMN id SET DEFAULT nextval(%s)").format(
                        sql.Identifier(schema), sql.Identifier(table)
                    ),
                    (schema + "." + table + "_test_id",),
                )
        pool = ThreadedConnectionPool(1, 4, dsn, options=f"-c search_path={schema}")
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

        query("""INSERT INTO pending_orders
            (id,user_id,strategy_id,symbol,signal_type,market_type,execution_mode,status,amount,price,idempotency_key)
            VALUES (1,1,1,'BTC/USDT','open_long','swap','live','sent',2,100,'projection-test')""")
        query("""INSERT INTO qd_live_order_bindings
            (id,credential_id,exchange_id,market_type,owner_type,owner_id,strategy_id,pending_order_id)
            VALUES (1,1,'binance','swap','pending_order',1,1,1)""")
        monkeypatch.setattr(module, "load_strategy_configs", lambda *a: {"user_id": 1})
        monkeypatch.setattr(
            module, "resolve_exchange_config", lambda *a, **kw: {"exchange_id": "binance", "credential_id": 1}
        )
        monkeypatch.setattr(module, "bind_instrument_product_contract", lambda cfg, *a, **kw: cfg)
        monkeypatch.setattr(module, "create_client", lambda *a, **kw: object())
        monkeypatch.setattr(module, "complete_snapshot", lambda event: event)
        monkeypatch.setattr(module, "append_strategy_log", lambda *a, **kw: None)
        monkeypatch.setattr(records, "_get_user_id_from_strategy", lambda *a: 1)
        monkeypatch.setattr(
            fill_records,
            "resolve_leg_context",
            lambda **kw: LegContext(credential_id=1, pending_order_id=1, fill_source="private_websocket"),
        )
        monkeypatch.setattr(fill_records, "invalidate_position_sync_snapshot_for_exchange", lambda **kw: None)
        processor = module.ExecutionEventProcessor()
        monkeypatch.setattr(processor.repository, "fee_components", lambda *a: [{"currency": "USDT", "amount": 0.1}])
        event = {
            "id": 11,
            "quantity": 1,
            "cumulative_quantity": 1,
            "is_cumulative": True,
            "price": 100,
            "order_status": "partial",
            "exchange_id": "binance",
            "exchange_order_id": "order-1",
            "exchange_fill_id": "fill-1",
            "fee_status": "actual",
        }
        binding = {"id": 1, "pending_order_id": 1, "strategy_id": 1, "strategy_run_id": 1}
        yield processor, event, binding, query
    finally:
        if pool is not None:
            pool.closeall()
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def test_robot_status_uses_quote_cost_and_isolates_identical_cycle_refs(projection):
    from app.services.strategy_runtime.order_intents import OrderIntentService

    _, _, _, query = projection
    ref = "martingale:1:levels:0-1:attempt:0"
    for idx, (sid, run) in enumerate(((1, 21), (1, 22), (2, 23)), start=1):
        query("""INSERT INTO strategy_order_intents
                 (id,strategy_id,strategy_run_id,idempotency_key,symbol,side,status,client_order_id)
                 VALUES (%s,%s,%s,%s,'BTC/USDT','buy','cancelled',%s)""", (idx, sid, run, str(idx), ref))
        query("""INSERT INTO strategy_order_fills
                 (order_intent_id,strategy_id,strategy_run_id,quantity,notional,fee,fee_ccy,commission_quote)
                 VALUES (%s,%s,%s,0.002,120,0.000002,'BTC',0.12)""", (idx, sid, run))
    service = OrderIntentService(strategy_id=1, strategy_run_id=21)
    actual = service.statuses_by_client_order_ids([ref])[ref]
    assert actual["status"] == "cancelled"
    assert actual["filled_notional"] == 120
    assert actual["fee"] == pytest.approx(0.12)


@pytest.mark.parametrize("missing_exit_id", [False, True])
def test_forthright_ai_rebalance_and_exit_with_shared_inventory(projection, monkeypatch, missing_exit_id):
    """Replay an unlock challenge and duplicate REST fills against real position and trade writers."""
    import json
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.services import ai_investment_runtime as runtime, ai_manager, market_schedule
    from app.services import pending_order_worker as worker_module
    from app.services.openapi_brokers import forthright
    from app.services.trading_executor import OrderIntent, TradingExecutor

    _, _, _, query = projection
    key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    client = forthright.ForthrightClient(forthright.ForthrightConfig(
        "OPA_test", "paper", pem, "fixture-only", environment="sandbox", gateway_environment="sandbox",
    ), strategy_units=True)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 25, 16, tzinfo=timezone.utc).astimezone(tz or timezone.utc)

    monkeypatch.setattr(market_schedule, "datetime", Clock)
    monkeypatch.setattr(forthright._RequestPacer, "wait", lambda self, **kwargs: None)
    config = {"exchange_id": "forthright", "credential_id": 1}
    monkeypatch.setattr(worker_module, "load_strategy_configs", lambda _: {
        "user_id": 1, "market_category": "USStock", "exchange_config": config})
    monkeypatch.setattr(worker_module, "resolve_exchange_config", lambda *a, **kw: config)
    monkeypatch.setattr(worker_module, "create_client", lambda _: client)
    monkeypatch.setattr(worker_module, "dispatch_requested_cancel", lambda *a: None)
    monkeypatch.setattr(worker_module, "append_strategy_log", lambda *a, **kw: None)
    monkeypatch.setattr(fill_records, "resolve_leg_context", lambda **kw: LegContext(
        market_type="USStock", credential_id=1, pending_order_id=kw["pending_order_id"]))
    worker = object.__new__(PendingOrderWorker)
    worker._mark_failed = lambda **kw: pytest.fail(str(kw))
    sent, attempts, accepted, unlocks = [], [], [], []
    checks = []
    worker._mark_sent = lambda **kw: sent.append(kw)

    def respond(url, **kwargs):
        body = json.loads(kwargs["data"])
        code, data = 0, {}
        if url.endswith("/stock/trade/account_status"):
            checks.append(body)
            if len(checks) == 3:
                return SimpleNamespace(ok=False, status_code=429, headers={})
            data = dict(trade_account="paper", client_status="A", en_exchange_code="US",
                        not_allow_buy=0, not_allow_sell=0)
        elif url.endswith("/account/unlock"):
            unlocks.append(body["password"])
        else:
            assert url.endswith("/place_order")
            attempts.append(body)
            if len(attempts) == 3:
                code = 10005
            else:
                accepted.append(body)
                data = {"order_id": f"F{len(accepted)}"}
        return SimpleNamespace(ok=True, status_code=200, json=lambda: {"status": code, "data": data})

    monkeypatch.setattr(client.session, "post", respond)
    query("""INSERT INTO qd_strategy_positions(strategy_id,user_id,symbol,side,size,entry_price,credential_id,market_type)
             VALUES (2,1,'AAPL','long',17,70,1,'USStock')""")
    cfg = dict(frequency=ai_manager.ADAPTIVE, cap=100, drawdown=10, instruments=["AAPL"])
    facts = {"AAPL": {"eligible": True, "history": True}}

    def inventory(sid):
        return query("SELECT symbol,side,size,entry_price FROM qd_strategy_positions WHERE strategy_id=%s AND size>0", (sid,))

    other = inventory(2)
    for index, (pct, price, expected, after) in enumerate([
        (10, 100, "open_long", 5), (15, 100, "add_long", 7.5),
        (5, 100, "reduce_long", 2.5), (0, 108, "close_long", 0),
    ], 1):
        state = runtime.observation(cfg, {"AAPL": price}, inventory(1), 5000)
        state.update(trigger="review", eligible=["AAPL"])
        plan = ai_manager.portfolio_plan(cfg, state, facts, dict(
            targets=[dict(symbol="AAPL", pct=pct, reason="test")], review_minutes=30, outlook="test"), "test")
        assert plan["action"] == ("exit" if not pct else "rebalance")
        target, = runtime.orders(dict(observation=state, decision=plan, cycle_id=index), state, cfg)
        intent = OrderIntent("AAPL", "target_percent", target["pct"] / 100)
        current = state["sizes"].get("AAPL", 0)
        size = TradingExecutor._target_amount(intent, current, state["equity"], price)
        (signal, amount), = TradingExecutor._order_plan(current, size)
        assert signal == expected
        order_id = index + 10
        payload = dict(signal_type=signal, symbol="AAPL", amount=amount, ref_price=price, order_type="market")
        query("""INSERT INTO pending_orders
                 (id,user_id,strategy_id,symbol,signal_type,market_type,execution_mode,status,amount,price,idempotency_key)
                 VALUES (%s,1,1,'AAPL',%s,'USStock','live','sent',%s,%s,%s)""",
              (order_id, signal, amount, price, target["ref"]))
        worker._execute_alpaca_order_locked(
            order_id=order_id, order_row={}, payload=payload, client=client, strategy_id=1, exchange_config=config,
            market_category="USStock", exchange_id="forthright", client_order_id=target["ref"],
            _notify_live_best_effort=lambda **kw: None, _console_print=lambda *a: None)
        assert len(sent) == len(accepted) == index
        body = accepted[-1]
        assert body["order_qty"] == abs(after - current)
        assert body["side"] == ("S" if after < current else "B")
        row = dict(id=order_id, strategy_id=1, exchange_id="forthright",
                   exchange_order_id=sent[-1]["exchange_order_id"], payload_json=json.dumps(payload))
        wire = dict(order_id=row["exchange_order_id"], exchange_code="US", product_code="AAPL",
                    order_status="8", order_qty=amount, last_qty=amount, last_amt=price * amount,
                    side=body["side"], fare_amt=0.25, ccy="USD")
        monkeypatch.setattr(client, "get_order_status", lambda _: client._result(client._order(wire)))
        if signal == "close_long" and missing_exit_id:
            wire["external_serial_no"] = body["external_serial_no"]
            row.update(exchange_order_id="", symbol="AAPL", signal_type=signal,
                       client_order_id=target["ref"], amount=amount)
            monkeypatch.setattr(client, "_query", lambda *a, **kw: [])
            monkeypatch.setattr(client, "_history", lambda: [wire])
            worker._register_pending_order_binding = lambda **kw: row.update(exchange_order_id=kw["exchange_order_id"])
        worker._claim_alpaca_sent_order = lambda _: row.copy()
        worker._update_alpaca_sent_order_snapshot = lambda **kw: row.update(kw)
        if signal == "reduce_long":
            wire.update(order_status="7", last_qty=2, last_amt=2 * price, fare_amt=0.10)
            worker._sync_one_alpaca_sent_order(row)
            worker._sync_one_alpaca_sent_order(row)
            assert float(inventory(1)[0]["size"]) == current - 2
            wire.update(order_status="8", last_qty=amount, last_amt=amount * price, fare_amt=0.25)
        worker._sync_one_alpaca_sent_order(row)
        worker._sync_one_alpaca_sent_order(row)
        assert row["exchange_order_id"] == wire["order_id"]
        assert sum(float(p["size"]) for p in inventory(1)) == after
        assert inventory(2) == other
    assert len(checks) == 5 and checks[2] == checks[3]
    assert unlocks == ["fixture-only"] and attempts[2] == attempts[3]
    totals = query("""SELECT count(*) AS trades, sum(commission_quote) AS fees, sum(profit) AS profit
                      FROM qd_strategy_trades WHERE strategy_id=1""")[0]
    assert (totals["trades"], totals["fees"], totals["profit"]) == (5, 1, 20)


def assert_ledger(query, amount):
    assert float(query("SELECT filled FROM pending_orders WHERE id=1")[0]["filled"]) == amount
    assert float(query("SELECT observed_filled FROM qd_live_order_bindings WHERE id=1")[0]["observed_filled"]) == amount
    positions = query("SELECT size FROM qd_strategy_positions")
    assert sum(float(r["size"]) for r in positions) == amount
    trades = query("SELECT id, amount, commission_quote FROM qd_strategy_trades")
    runtime = query("SELECT id, quantity, commission_quote FROM strategy_order_fills")
    assert len(trades) == (1 if amount else 0)
    assert len(runtime) == (1 if amount else 0)
    if amount:
        assert float(trades[0]["amount"]) == amount
        assert float(runtime[0]["quantity"]) == amount
        assert float(trades[0]["commission_quote"]) == pytest.approx(0.1)
        assert float(runtime[0]["commission_quote"]) == pytest.approx(0.1)


@pytest.mark.parametrize("failure_stage", ["config", "after_position", "after_trade", "runtime_sql"])
def test_failed_projection_rolls_back_all_writes_and_replays(projection, monkeypatch, failure_stage):
    processor, event, binding, query = projection

    def fail(*a, **kw):
        raise RuntimeError("injected projection failure")

    with monkeypatch.context() as patch:
        if failure_stage == "config":
            patch.setattr(module, "load_strategy_configs", fail)
        elif failure_stage == "after_position":
            patch.setattr(fill_records, "record_trade", fail)
        elif failure_stage == "after_trade":
            patch.setattr(fill_records, "_record_runtime_fill", fail)
        else:
            original = pg.PostgresCursor.execute

            def execute(cur, statement, params=None):
                if "INSERT INTO strategy_order_fills" in statement:
                    return original(cur, "SELECT 1 / 0")
                return original(cur, statement, params)

            patch.setattr(pg.PostgresCursor, "execute", execute)
        with pytest.raises(Exception):
            processor._process_pending_order(event, binding)
    assert_ledger(query, 0)
    processor._process_pending_order(event, binding)
    assert_ledger(query, 1)
    # Also covers a crash after commit but before marking the event processed.
    processor._process_pending_order(event, binding)
    assert_ledger(query, 1)


@pytest.mark.parametrize("cumulative", [True, False])
def test_concurrent_duplicate_event_is_applied_once(projection, cumulative):
    processor, event, binding, query = projection
    if not cumulative:
        event = {**event, "is_cumulative": False, "cumulative_quantity": 0}
    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: processor._process_pending_order(event, binding), range(2)))
    assert_ledger(query, 1)


def test_burst_projects_each_order_once_across_strategies(projection, monkeypatch):
    processor, event, binding, query = projection
    monkeypatch.setattr(fill_records, "resolve_leg_context", lambda **kw: LegContext(
        credential_id=1, pending_order_id=kw["pending_order_id"], fill_source="private_websocket",
    ))
    query("""INSERT INTO pending_orders
        (id,user_id,strategy_id,symbol,signal_type,market_type,execution_mode,status,amount,price,idempotency_key)
        SELECT i,1,i,'BTC/USDT','open_long','swap','live','sent',1,100,'burst-'||i
        FROM generate_series(2,33) AS i""")
    query("""INSERT INTO qd_live_order_bindings
        (id,credential_id,exchange_id,market_type,owner_type,owner_id,strategy_id,pending_order_id)
        SELECT i,1,'binance','swap','pending_order',i,i,i FROM generate_series(2,33) AS i""")

    def replay(i):
        fill = dict(event, id=i + 100, exchange_fill_id=f"fill-{i}",
                    exchange_order_id=f"order-{i}", order_status="filled")
        owner = dict(binding, id=i, pending_order_id=i, strategy_id=i, strategy_run_id=i)
        processor._process_pending_order(fill, owner)

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(replay, [i for i in range(2, 34) for _ in range(4)] * 2))
    assert query("SELECT count(*) AS n FROM pending_orders WHERE status='filled' AND filled=1")[0]["n"] == 32
    assert query("SELECT count(*) AS n FROM qd_live_order_bindings WHERE observed_filled=1")[0]["n"] == 32
    for table, field in (("qd_strategy_trades", "amount"), ("strategy_order_fills", "quantity")):
        row = query(f"SELECT COUNT(*) AS n, SUM({field}) AS qty, SUM(commission_quote) AS fee FROM {table}")[0]
        assert row["n"] == 32 and float(row["qty"]) == 32
        assert float(row["fee"]) == pytest.approx(3.2)
    assert query("SELECT count(*) AS n FROM qd_strategy_positions WHERE size=1")[0]["n"] == 32


def test_late_partial_fill_resumes_reconciliation_without_resubmitting(projection):
    processor, event, binding, query = projection
    query("UPDATE pending_orders SET status='expired', dispatch_note='client_lookup_expired' WHERE id=1")
    processor._process_pending_order(event, binding)
    processor._process_pending_order(event, binding)
    row = query("SELECT status,filled,exchange_order_id FROM pending_orders WHERE id=1")[0]
    assert row["status"] == "sent" and row["filled"] == 1 and row["exchange_order_id"] == "order-1"
    assert len(query("SELECT * FROM qd_strategy_trades")) == 1


@pytest.mark.parametrize("status", ["partial", "filled"])
def test_late_manual_fill_rearms_pending_protection(projection, monkeypatch, status):
    processor, event, _, query = projection
    monkeypatch.setattr(module, "prepare_event", lambda value, *a: value)
    query("""INSERT INTO qd_quick_trades
        (id,user_id,credential_id,exchange_id,symbol,side,market_type,tp_price,sl_price,status,raw_result)
        VALUES (1,1,1,'binance','BTC/USDT','buy','swap',110,90,'expired',
            '{"_quick_trade":{"lookup_expired":true,"protection_status":"not_requested"}}')""")
    event.update(credential_id=1, user_id=1, symbol="BTC/USDT", market_type="swap",
                 cumulative_average_price=100, order_status=status)
    processor._process_quick_trade(event, {"owner_id": 1})
    processor._process_quick_trade(event, {"owner_id": 1})
    row = query("SELECT * FROM qd_quick_trades WHERE id=1")[0]
    assert row["status"] == ("filled" if status == "filled" else "partially_filled")
    assert row["exchange_order_id"] == "order-1" and row["filled_amount"] == 1
    assert row["raw_result"]["_quick_trade"]["protection_status"] == "pending_fill"


def test_subsequent_partial_fill_keeps_quantity_and_fees_consistent(projection):
    processor, event, binding, query = projection
    processor._process_pending_order(event, binding)
    second = {
        **event,
        "id": 12,
        "cumulative_quantity": 2,
        "price": 110,
        "exchange_fill_id": "fill-2",
        "order_status": "filled",
    }
    processor._process_pending_order(second, binding)
    processor._process_pending_order(second, binding)
    order = query("SELECT filled, avg_price, status FROM pending_orders WHERE id=1")[0]
    assert float(order["filled"]) == 2
    assert float(order["avg_price"]) == 105
    assert order["status"] == "filled"
    position = query("SELECT size, entry_price FROM qd_strategy_positions")[0]
    assert float(position["size"]) == 2
    assert float(position["entry_price"]) == 105
    totals = query("SELECT SUM(amount) AS quantity, SUM(commission_quote) AS fee FROM qd_strategy_trades")[0]
    assert float(totals["quantity"]) == 2
    assert float(totals["fee"]) == pytest.approx(0.2)


@pytest.mark.parametrize("ws_first", [True, False])
def test_rest_writer_and_ws_share_the_posted_baseline(projection, ws_first):
    processor, event, binding, query = projection
    event = dict(event, cumulative_average_price=100)

    def rest():
        fill_records.persist_strategy_fill(
            strategy_id=1,
            symbol="BTC/USDT",
            signal_type="open_long",
            filled=1,
            cumulative_filled=1,
            avg_price=100,
            exchange_config={"credential_id": 1},
            market_type="swap",
            order_id=1,
            cumulative_fees={"USDT": 0.1},
            commission_quote=0.1,
            fee_status="actual",
            fee_source="rest",
        )

    def ws():
        processor._process_pending_order(event, binding)

    for action in (ws, rest) if ws_first else (rest, ws):
        action()
    assert float(query("SELECT SUM(amount) AS quantity FROM qd_strategy_trades")[0]["quantity"]) == 1
    assert float(query("SELECT SUM(commission_quote) AS fee FROM qd_strategy_trades")[0]["fee"]) == pytest.approx(0.1)
    assert float(query("SELECT size FROM qd_strategy_positions")[0]["size"]) == 1


def test_observed_fill_without_ledger_recovers_after_crash(projection):
    _, _, _, query = projection
    query("UPDATE pending_orders SET filled=1, avg_price=100, status='filled' WHERE id=1")
    kwargs = dict(
        strategy_id=1,
        symbol="BTC/USDT",
        signal_type="open_long",
        filled=0,
        cumulative_filled=1,
        avg_price=100,
        exchange_config={"credential_id": 1},
        market_type="swap",
        order_id=1,
        cumulative_fees={"USDT": 0.1},
        commission_quote=0.1,
        fee_status="actual",
        fee_source="rest",
    )
    fill_records.persist_strategy_fill(**kwargs)
    fill_records.persist_strategy_fill(**kwargs)
    assert float(query("SELECT size FROM qd_strategy_positions")[0]["size"]) == 1
    assert len(query("SELECT * FROM qd_strategy_trades")) == 1


def test_posted_totals_accumulate_fractional_quantity_and_notional(projection):
    _, _, _, query = projection
    query("""INSERT INTO qd_strategy_trades (pending_order_id, amount, price, fee_status)
        VALUES (1, 0.1, 101, 'actual_zero'), (1, 0.2, 103, 'actual_zero')""")

    assert posted_totals("pending_order_id", 1) == {
        "quantity": 0.3, "average": 102.33333333333333, "fees": {}, "quote": 0.0,
    }


@pytest.mark.parametrize(("exchange_id", "worker_path"), [("binance", "live"), ("alpaca", "alpaca")])
@pytest.mark.parametrize(("status", "filled", "posted", "fee_status", "eligible"), [
    ("filled", "0.4", "0.399999999999999960", "actual", False),
    ("filled", "10000.00000001", "10000", "actual", False),
    ("filled", "10000.00000002", "10000", "actual", True),
    ("cancelled", "0.41", "0.4", "actual", True),
    ("filled", "0.4", None, "actual", True),
    ("filled", "0.4", "0.4", "pending", True),
])
def test_terminal_fill_reconciliation_uses_ledger_quantity_tolerance(
    projection, exchange_id, worker_path, status, filled, posted, fee_status, eligible,
):
    _, _, _, query = projection
    query("""UPDATE pending_orders SET exchange_id=%s, exchange_order_id='test-order',
        status=%s, filled=%s, avg_price=100, updated_at=NOW() - INTERVAL '1 day' WHERE id=1""",
        (exchange_id, status, filled))
    if posted is not None:
        query("""INSERT INTO qd_strategy_trades (pending_order_id, amount, price, fee_status)
            VALUES (1, %s, 100, %s)""", (posted, fee_status))
    worker = object.__new__(PendingOrderWorker)
    worker._stale_processing_sec = 0
    worker._fee_sync_retry_sec = 60
    fetch = getattr(worker, f"_fetch_{worker_path}_sent_orders")
    claim = getattr(worker, f"_claim_{worker_path}_sent_order")

    assert [row["id"] for row in fetch()] == ([1] if eligible else [])
    claimed = claim(1)
    if eligible:
        assert claimed["status"] == "syncing"
    else:
        assert claimed is None
    assert claim(1) is None


def test_grid_reconciliation_skips_rounding_without_losing_late_fees(projection):
    _, _, _, query = projection
    query("""INSERT INTO qd_grid_resting_orders
        (id, strategy_id, symbol, purpose, side, price, status, filled_quantity, processed_fill_qty)
        VALUES (1, 1, 'BTC/USDT', 'entry', 'buy', 100, 'filled', 10000.00000001, 10000),
               (2, 1, 'BTC/USDT', 'entry', 'buy', 100, 'cancelled', 10000.00000002, 10000),
               (3, 1, 'BTC/USDT', 'entry', 'buy', 100, 'filled', 1, 1)""")
    query("""INSERT INTO qd_strategy_trades (grid_order_id, amount, price, fee_status)
        VALUES (1, 10000, 100, 'actual'), (3, 1, 100, 'pending')""")

    repository = GridRestingOrderRepository()

    assert [row.id for row in repository.list_unprocessed(1)] == [2]
    assert [row.id for row in repository.list_for_audit(1)] == [2]
    assert {row.id for row in repository.list_reconciliation()} == {2, 3}


def test_live_fetch_bypasses_signal_backlog_and_preserves_priority(projection):
    _, _, _, query = projection
    query("""
        INSERT INTO pending_orders
            (id, strategy_id, symbol, signal_type, execution_mode, status, idempotency_key)
        SELECT n, 1, 'BTC/USDT', 'open_long', 'signal', 'pending', 'signal-' || n
        FROM generate_series(2, 796) AS n
    """)
    query("""
        INSERT INTO pending_orders
            (id, strategy_id, symbol, signal_type, execution_mode, status, priority, idempotency_key)
        VALUES
            (797, 1, 'BTC/USDT', 'open_long', 'live', 'pending', 0, 'live-797'),
            (798, 1, 'BTC/USDT', 'close_long', ' LIVE ', 'pending', 10, 'live-798'),
            (799, 1, 'BTC/USDT', 'open_long', NULL, 'pending', 20, 'legacy-799')
    """)
    worker = PendingOrderWorker()
    # Missing credentials share the conservative fallback lane; drain its head first.
    assert [row["id"] for row in worker._fetch_pending_orders(limit=2, live=True)] == [798]
    query("UPDATE pending_orders SET status = 'sent' WHERE id = 798")
    assert [row["id"] for row in worker._fetch_pending_orders(limit=2, live=True)] == [797]
    assert [row["id"] for row in worker._fetch_pending_orders(limit=2, live=False)] == [799, 2]


def test_stale_order_recovery_preserves_work_in_the_other_queue(projection):
    _, _, _, query = projection
    query("""
        INSERT INTO pending_orders
            (id, strategy_id, symbol, signal_type, execution_mode, status,
             idempotency_key, client_order_id, updated_at)
        VALUES
            (2, 1, 'BTC/USDT', 'open_long', 'signal', 'processing', 'test-2', '', NOW() - interval '1 hour'),
            (3, 1, 'BTC/USDT', 'open_long', 'live', 'processing', 'test-3', '', NOW() - interval '1 hour'),
            (4, 1, 'BTC/USDT', 'open_long', 'live', 'processing', 'test-4', 'prepared-4', NOW() - interval '1 hour')
    """)
    worker = PendingOrderWorker()
    worker._stale_processing_sec = 90
    assert [row["id"] for row in worker._fetch_pending_orders(live=False)] == [2]
    assert [row["status"] for row in query("SELECT status FROM pending_orders WHERE id >= 3 ORDER BY id")] == [
        "processing", "processing",
    ]
    assert [row["id"] for row in worker._fetch_pending_orders(live=True)] == [3]
    assert query("SELECT status FROM pending_orders WHERE id = 4")[0]["status"] == "sent"


def test_quick_trade_reconciliation_uses_existing_protection_threshold(projection, monkeypatch):
    from app.services.live_trading import execution_lock

    _, _, _, query = projection
    query("""INSERT INTO qd_quick_trades
        (id, user_id, exchange_order_id, status, filled_amount, raw_result)
        VALUES (1, 1, 'test-1', 'filled', 0.40000000000000002,
            '{"_quick_trade":{"protection_status":"attached","protected_filled_qty":0.4,"fee_status":"actual"}}'),
               (2, 1, 'test-2', 'filled', 0.40000002,
            '{"_quick_trade":{"protection_status":"attached","protected_filled_qty":0.4,"fee_status":"actual"}}'),
               (3, 1, 'test-3', 'filled', 0.4,
            '{"_quick_trade":{"protection_status":"attached","protected_filled_qty":0.4,"fee_status":"pending"}}')""")
    monkeypatch.setattr(execution_lock, "trade_execution_lock", lambda *args, **kwargs: nullcontext())
    worker = object.__new__(PendingOrderWorker)
    selected = []
    monkeypatch.setattr(worker, "_sync_one_quick_trade_order", lambda row: selected.append(row["id"]))

    worker._sync_quick_trade_orders()

    assert selected == [2, 3]


def test_late_cumulative_fee_and_rebate_do_not_add_quantity(projection):
    _, _, _, query = projection
    kwargs = dict(
        strategy_id=1,
        symbol="BTC/USDT",
        signal_type="open_long",
        filled=1,
        cumulative_filled=1,
        avg_price=100,
        exchange_config={"credential_id": 1},
        market_type="swap",
        order_id=1,
        fee_source="rest",
    )
    fill_records.persist_strategy_fill(**kwargs, fee_status="pending")
    for fee in (0.3, 0.3, -0.1, -0.1):
        fill_records.persist_strategy_fill(
            **kwargs, cumulative_fees={"USDT": fee}, commission_quote=fee, fee_status="actual"
        )
    trades = query("SELECT * FROM qd_strategy_trades")
    assert len(trades) == 1
    assert float(trades[0]["commission_quote"]) == pytest.approx(-0.1)
    assert float(query("SELECT size FROM qd_strategy_positions")[0]["size"]) == 1


def test_compound_order_ws_does_not_compare_one_leg_to_total(projection):
    import json

    processor, event, binding, query = projection
    response = {
        "phases": {
            "executor": {
                "limit_summary": {
                    "exchange_order_id": "limit",
                    "filled_qty": 1,
                    "avg_price": 100,
                    "fees_by_ccy": {"USDT": 0.1},
                },
                "market_summary": {
                    "exchange_order_id": "market",
                    "filled_qty": 1,
                    "avg_price": 110,
                    "fees_by_ccy": {"USDT": 0.1},
                },
            }
        }
    }
    query(
        "UPDATE pending_orders SET filled=2, avg_price=105, exchange_response_json=%s WHERE id=1",
        (json.dumps(response),),
    )
    fill_records.persist_strategy_fill(
        strategy_id=1,
        symbol="BTC/USDT",
        signal_type="open_long",
        filled=2,
        cumulative_filled=2,
        avg_price=105,
        exchange_config={"credential_id": 1},
        market_type="swap",
        order_id=1,
        cumulative_fees={"USDT": 0.2},
        commission_quote=0.2,
        fee_status="actual",
    )
    event.update(
        exchange_order_id="market",
        cumulative_quantity=2,
        cumulative_average_price=110,
        price=110,
        quantity=1,
        fees_cumulative=True,
        _snapshot_fees={"USDT": 0.2},
        order_status="filled",
    )
    processor._process_pending_order(event, binding)
    processor._process_pending_order(event, binding)
    totals = query(
        "SELECT SUM(amount) AS quantity, SUM(value) AS value, SUM(commission_quote) AS fee FROM qd_strategy_trades"
    )[0]
    assert float(totals["quantity"]) == 3
    assert float(totals["value"]) == 320
    assert float(totals["fee"]) == pytest.approx(0.3)


def test_missing_execution_price_does_not_reuse_previous_fill_and_can_replay(projection):
    from app.services.live_trading.base import LiveTradingError
    processor, event, binding, query = projection
    processor._process_pending_order(event, binding)
    missing = dict(event, id=12, exchange_fill_id="fill-2", cumulative_quantity=2, price=0)
    with pytest.raises(LiveTradingError, match="fillSnapshotNotReady"):
        processor._process_pending_order(missing, binding)
    assert_ledger(query, 1)
    actual = dict(missing, price=110)
    processor._process_pending_order(actual, binding)
    processor._process_pending_order(actual, binding)
    rows = query("SELECT amount, price FROM qd_strategy_trades ORDER BY id")
    assert len(rows) == 2
    assert [float(r["price"]) for r in rows] == [100, 110]
    assert float(query("SELECT entry_price FROM qd_strategy_positions")[0]["entry_price"]) == 105
