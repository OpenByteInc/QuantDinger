"""Virtual-ledger transaction tests in an isolated PostgreSQL schema."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.services import virtual_trading as v


@pytest.fixture
def ledger(monkeypatch):
    dsn = os.getenv("QD_TEST_VIRTUAL_PG_DSN")
    if not dsn and os.getenv("GITHUB_ACTIONS") == "true":
        dsn = os.getenv("DATABASE_URL")
    if not dsn:
        pytest.skip("Set QD_TEST_VIRTUAL_PG_DSN to an isolated test PostgreSQL database")
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from psycopg2 import sql

    schema = "test_virtual_" + uuid.uuid4().hex
    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))

    @contextmanager
    def connection():
        db = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
        try:
            with db.cursor() as cur:
                cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
                cur.execute("SET statement_timeout TO '10s'")
            with db:
                yield db
        finally:
            db.close()

    def query(sql_text, params=()):
        with connection() as db:
            with db.cursor() as cur:
                cur.execute(sql_text, params)
                return cur.fetchall() if cur.description else []

    try:
        query("""
            CREATE TABLE qd_users (id integer PRIMARY KEY);
            INSERT INTO qd_users VALUES (7);
            CREATE TABLE qd_strategies_trading (
                id integer PRIMARY KEY, user_id integer, initial_capital numeric,
                leverage numeric, execution_mode text, market_type text,
                market_category text DEFAULT 'Crypto', symbol text, created_at timestamp DEFAULT NOW(),
                trading_config jsonb DEFAULT '{}', exchange_config jsonb DEFAULT '{}');
            INSERT INTO qd_strategies_trading
                (id, user_id, initial_capital, leverage, execution_mode, market_type, symbol)
                VALUES (42, 7, 1000, 100, 'signal', 'swap', 'BTC/USDT');
            CREATE TABLE pending_orders (id integer PRIMARY KEY, status text, updated_at timestamp);
            CREATE TABLE strategy_order_intents (id integer PRIMARY KEY, status text, updated_at timestamp);
        """)
        query((Path(__file__).parents[1] / "migrations/20260926_signal_virtual_account.sql").read_text())
        query("ALTER TABLE qd_strategy_virtual_orders ADD COLUMN limit_price numeric DEFAULT 0")
        monkeypatch.setattr(v, "get_db_connection", connection)
        monkeypatch.setattr(v, "_funding_sync_last", {})
        from app.services.live_trading import funding_reconciliation
        monkeypatch.setattr(funding_reconciliation, "get_db_connection", connection)
        funding_reconciliation.ensure_funding_ledger_schema()
        query("INSERT INTO qd_strategy_virtual_accounts (strategy_id,user_id,initial_cash,cash_balance) VALUES (42,7,1000,1000)")
        from app.utils import strategy_runtime_logs
        monkeypatch.setattr(strategy_runtime_logs, "append_strategy_log", lambda *a, **kw: None)

        def trade(at, action, amount, symbol="BTC/USDT"):
            side = "short" if action.endswith("short") else "long"
            pending = query("SELECT nextval('qd_strategy_virtual_orders_id_seq') AS id")[0]["id"]
            order = query("""INSERT INTO qd_strategy_virtual_orders
                (user_id,strategy_id,pending_order_id,symbol,side,action)
                VALUES (7,42,%s,%s,%s,%s) RETURNING id""", (pending, symbol, side, action))[0]["id"]
            query("""INSERT INTO qd_strategy_virtual_trades
                (user_id,strategy_id,virtual_order_id,pending_order_id,symbol,symbol_canonical,
                 type,side,amount,created_at,exchange_id)
                VALUES (7,42,%s,%s,%s,%s,%s,%s,%s,%s,'binance')""",
                  (order, pending, symbol, symbol, action, side, amount, at))

        def position(symbol="BTC/USDT", size=1000, side="long"):
            query("""INSERT INTO qd_strategy_virtual_positions
                (user_id,strategy_id,symbol,symbol_canonical,side,size,entry_price,current_price,market_type)
                VALUES (7,42,%s,%s,%s,%s,100,100,'swap')""", (symbol, symbol, side, size))

        yield query, trade, position
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        admin.close()


def funding(monkeypatch):
    settled = datetime(2026, 12, 4, 8)
    ms = int(settled.replace(tzinfo=timezone.utc).timestamp() * 1000)
    monkeypatch.setattr(v, "_funding_history", lambda *a, **kw: ("binance", [(ms, .001, 100)]))
    return datetime(2026, 12, 4, 10)


def test_liquidation_transaction_keeps_symbols_and_cancels_chain(ledger):
    query, _, position = ledger
    position("BTC/USDT")
    position("ETH/USDT")
    query("INSERT INTO pending_orders VALUES (77,'sent',NOW()); INSERT INTO strategy_order_intents VALUES (88,'submitted',NOW())")
    query("""INSERT INTO qd_strategy_virtual_orders
        (user_id,strategy_id,pending_order_id,order_intent_id,symbol,side,action,status)
        VALUES (7,42,77,88,'BTC/USDT','long','open_long','open')""")
    assert v.liquidate_virtual_positions(42, {"BTC/USDT": 99, "ETH/USDT": 99}) == 2
    assert v.liquidate_virtual_positions(42, {"BTC/USDT": 99, "ETH/USDT": 99}) == 0
    rows = query("SELECT symbol,symbol_canonical FROM qd_strategy_virtual_trades WHERE type='close_long'")
    assert {r["symbol"] for r in rows} == {"BTC/USDT", "ETH/USDT"}
    assert all(r["symbol"] == r["symbol_canonical"] for r in rows)
    assert query("SELECT status FROM pending_orders")[0]["status"] == "cancelled"
    assert query("SELECT status FROM strategy_order_intents")[0]["status"] == "cancelled"
    assert query("SELECT cash_balance FROM qd_strategy_virtual_accounts")[0]["cash_balance"] == 0
    assert query("SELECT sum(profit-commission) AS pnl FROM qd_strategy_virtual_trades")[0]["pnl"] == -1000


def test_closed_position_funding_is_not_lost_and_retries_are_idempotent(ledger, monkeypatch):
    query, trade, _ = ledger
    trade("2026-12-04 07:00", "open_long", 1)
    trade("2026-12-04 09:00", "close_long", 1)
    now = funding(monkeypatch)
    assert v.accrue_virtual_funding(42, now=now, force=True) == pytest.approx(-.1)
    assert v.accrue_virtual_funding(42, now=now, force=True) == 0
    assert len(query("SELECT * FROM qd_strategy_funding_fees")) == 1
    assert float(query("SELECT cash_balance FROM qd_strategy_virtual_accounts")[0]["cash_balance"]) == 999.9


def test_settlement_replays_add_reduce_and_hedged_legs(ledger, monkeypatch):
    query, trade, _ = ledger
    trade("2026-12-04 07:00", "open_long", 10)
    trade("2026-12-04 07:30", "reduce_long", 9)
    trade("2026-12-04 09:00", "add_long", 99)
    trade("2026-12-04 07:00", "open_short", 2)
    now = funding(monkeypatch)
    assert v.accrue_virtual_funding(42, now=now, force=True) == pytest.approx(.1)
    rows = query("SELECT amount,raw_json FROM qd_strategy_funding_fees ORDER BY amount")
    assert [float(r["amount"]) for r in rows] == [-.1, .2]
    assert [r["raw_json"]["size"] for r in rows] == [1, 2]


def test_concurrent_funding_cannot_charge_twice(ledger, monkeypatch):
    query, trade, _ = ledger
    trade("2026-12-04 07:00", "open_long", 1)
    now = funding(monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        values = list(pool.map(lambda _: v.accrue_virtual_funding(42, now=now, force=True), range(2)))
    assert sum(values) == pytest.approx(-.1)
    assert len(query("SELECT * FROM qd_strategy_funding_fees")) == 1


def test_funding_does_not_forgive_cash_loss_while_positions_are_open(ledger, monkeypatch):
    query, trade, position = ledger
    trade("2026-12-04 07:00", "open_long", 1)
    position(size=1)
    query("UPDATE qd_strategy_virtual_accounts SET realized_pnl=-1500,cash_balance=-500")
    now = funding(monkeypatch)
    v.accrue_virtual_funding(42, now=now, force=True)
    assert float(query("SELECT realized_pnl FROM qd_strategy_virtual_accounts")[0]["realized_pnl"]) == -1500.1


def test_closed_account_funding_debt_has_an_explicit_adjustment(ledger, monkeypatch):
    query, trade, _ = ledger
    trade("2026-12-04 07:00", "open_long", 1)
    trade("2026-12-04 09:00", "close_long", 1)
    query("UPDATE qd_strategy_virtual_accounts SET realized_pnl=-1000,cash_balance=0")
    now = funding(monkeypatch)
    v.accrue_virtual_funding(42, now=now, force=True)
    assert query("SELECT cash_balance FROM qd_strategy_virtual_accounts")[0]["cash_balance"] == 0
    assert float(query("SELECT profit FROM qd_strategy_virtual_trades WHERE type='bad_debt'")[0]["profit"]) == .1


def test_sweep_query_includes_recently_closed_accounts(ledger, monkeypatch):
    _, trade, _ = ledger
    trade(datetime.now(timezone.utc).replace(tzinfo=None), "open_long", 1)
    seen = []
    monkeypatch.setattr(v, "_virtual_account_sync_last", 0)
    monkeypatch.setattr(v, "_virtual_account_sync_cursor", 0)
    monkeypatch.setattr(v, "_public_marks", lambda *a: {})
    monkeypatch.setattr(v, "accrue_virtual_funding", lambda sid: seen.append(sid))
    v.sync_virtual_accounts()
    assert seen == [42]
