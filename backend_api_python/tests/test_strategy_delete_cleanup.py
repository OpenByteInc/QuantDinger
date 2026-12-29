from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace
import os
import threading

import pytest

from app.services import strategy as strategy_service_module
from app.services.strategy import StrategyDeleteBlocked, StrategyService


class _Cursor:
    def __init__(self, *, strategy_exists=True, active_lease=False, active_command=False):
        self.strategy_exists = strategy_exists
        self.active_lease = active_lease
        self.active_command = active_command
        self.current_row = None
        self.rowcount = 0
        self.statements = []

    def execute(self, sql, params=None):
        normalized = " ".join(str(sql).split())
        self.statements.append((normalized, params))
        self.rowcount = 0
        if normalized.startswith("SELECT id, user_id, source_version_id"):
            self.current_row = dict(id=42, user_id=7, status="stopped", desired_runtime_epoch=1,
                                    execution_mode="live", market_category="Crypto", account_ref="4") if self.strategy_exists else None
        elif "FROM qd_strategy_runtime_leases" in normalized and normalized.startswith("SELECT"):
            self.current_row = {"present": 1} if self.active_lease else None
        elif "FROM qd_strategy_commands" in normalized and normalized.startswith("SELECT"):
            self.current_row = {"present": 1} if self.active_command else None
        else:
            self.current_row = None
        if normalized.startswith("DELETE FROM qd_strategies_trading"):
            self.rowcount = 1

    def fetchone(self):
        return self.current_row

    def fetchall(self):
        return []

    def close(self):
        pass


class _Connection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _statement_text(cursor):
    return "\n".join(sql for sql, _params in cursor.statements)


def test_delete_strategy_removes_all_runtime_references_in_one_transaction(monkeypatch):
    cursor = _Cursor()
    connection = _Connection(cursor)
    monkeypatch.setattr(strategy_service_module, "get_db_connection", lambda: connection)

    assert StrategyService().delete_strategy(42, user_id=7) is True

    sql = _statement_text(cursor)
    for table in (
        "pending_orders",
        "qd_live_order_bindings",
        "strategy_runtime_locks",
        "strategy_order_fills",
        "strategy_order_intents",
        "strategy_runtime_state",
        "strategy_runtime_events",
        "strategy_runs",
        "qd_strategy_commands",
        "qd_strategy_runtime_leases",
    ):
        assert f"DELETE FROM {table}" in sql
    assert "UPDATE qd_execution_events AS event" in sql
    assert "NULLIF(payload_json, '')::jsonb" in sql
    assert (42, "42") in [params for _statement, params in cursor.statements]
    assert "SELECT 1 FROM qd_strategy_commands" in sql
    assert "FROM qd_grid_resting_orders" in sql
    assert "FROM qd_strategy_virtual_positions" in sql
    assert "UPDATE qd_backtest_runs SET strategy_id = NULL" in sql
    assert "UPDATE qd_backtest_trades SET strategy_id = NULL" in sql
    assert "UPDATE qd_indicator_codes SET source_strategy_id = NULL" in sql
    assert sql.index("DELETE FROM qd_live_order_bindings") < sql.index("DELETE FROM qd_strategies_trading")
    assert connection.committed is True
    assert connection.rolled_back is False


@pytest.mark.parametrize("active_lease,active_command", [(True, False), (False, True)])
def test_delete_strategy_refuses_active_runtime_work(monkeypatch, active_lease, active_command):
    cursor = _Cursor(active_lease=active_lease, active_command=active_command)
    connection = _Connection(cursor)
    monkeypatch.setattr(strategy_service_module, "get_db_connection", lambda: connection)

    with pytest.raises(StrategyDeleteBlocked, match="strategyV2.stopBeforeDelete"):
        StrategyService().delete_strategy(42, user_id=7)

    assert "DELETE FROM qd_strategies_trading" not in _statement_text(cursor)
    assert connection.committed is False
    assert connection.rolled_back is True


def test_delete_strategy_returns_false_without_touching_orphans_for_wrong_owner(monkeypatch):
    cursor = _Cursor(strategy_exists=False)
    connection = _Connection(cursor)
    monkeypatch.setattr(strategy_service_module, "get_db_connection", lambda: connection)

    assert StrategyService().delete_strategy(42, user_id=999) is False

    assert "DELETE FROM qd_live_order_bindings" not in _statement_text(cursor)
    assert connection.committed is False
    assert connection.rolled_back is True


def test_manager_source_cleanup_does_not_require_legacy_deployments():
    cursor = _Cursor()
    StrategyService._remove_manager_source(cursor, {"source_version_id": 11, "user_id": 7})
    sql, params = cursor.statements[-1]
    assert sql.startswith("DELETE FROM qd_script_sources")
    assert "qd_portfolio_deployments" not in sql
    assert params == (11, 7)


def test_schema_installs_strategy_delete_trigger_without_history_repair():
    migrations = Path(__file__).resolve().parents[1] / "migrations"
    sql = (migrations / "init.sql").read_text(encoding="utf-8")
    assert "CREATE OR REPLACE FUNCTION qd_cleanup_deleted_strategy()" in sql
    assert "BEFORE DELETE ON qd_strategies_trading" in sql
    assert "NULLIF(payload_json, '')::jsonb" in sql
    assert "process_error = 'strategy_deleted'" in sql
    assert "Repair orphan rows created before deletion cleanup became transactional" not in sql
    assert not (migrations / "20261001_strategy_delete_cleanup.sql").exists()


@pytest.fixture
def deletion_database(monkeypatch):
    dsn = os.getenv("QD_TEST_STRATEGY_DELETE_PG_DSN")
    if not dsn:
        pytest.skip("Set QD_TEST_STRATEGY_DELETE_PG_DSN for isolated temporary-table checks")
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from app.utils.db_postgres import PostgresCursor
    from app.services import strategy_command_repository
    from app.services.strategy_runtime import health

    conn = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SET search_path TO pg_temp;
                SET statement_timeout TO '5s';
                CREATE TEMP TABLE qd_strategies_trading (
                    id integer PRIMARY KEY, user_id integer, status text, desired_runtime_epoch integer,
                    source_version_id integer, trading_config jsonb,
                    execution_mode text DEFAULT 'signal', exchange_config jsonb DEFAULT '{}',
                    market_category text DEFAULT 'HKStock');
                CREATE TEMP TABLE qd_exchange_credentials (id integer PRIMARY KEY, user_id integer);
                CREATE TEMP TABLE qd_strategy_runtime_leases (
                    strategy_id integer PRIMARY KEY, owner_id text, fencing_token integer,
                    lease_expires_at timestamptz, heartbeat_at timestamptz, updated_at timestamptz);
                CREATE TEMP TABLE qd_strategy_commands (
                    id integer, strategy_id integer, command_type text, status text,
                    payload_json jsonb DEFAULT '{}', lease_expires_at timestamptz,
                    completed_at timestamptz, updated_at timestamptz, error_message text DEFAULT '');
                CREATE TEMP TABLE qd_live_order_bindings (
                    strategy_id integer, credential_id integer, exchange_id text,
                    exchange_order_id text, client_order_id text, id serial);
                CREATE TEMP TABLE qd_live_order_binding_identifiers (
                    binding_id integer, identifier_type text, identifier_value text);
                CREATE TEMP TABLE qd_execution_events (
                    credential_id integer, exchange_id text, exchange_order_id text, client_order_id text,
                    processed_at timestamptz, process_error text, next_attempt_at timestamptz);
                CREATE TEMP TABLE pending_orders (strategy_id integer, payload_json text, id serial, status text,
                    order_intent_id integer, execution_mode text DEFAULT 'live', filled numeric DEFAULT 0,
                    exchange_order_id text, client_order_id text);
                CREATE TEMP TABLE strategy_order_intents (strategy_id integer, id serial, status text);
                CREATE TEMP TABLE qd_strategy_trades (pending_order_id integer, amount numeric);
                CREATE TEMP TABLE qd_grid_resting_orders (strategy_id integer, status text,
                    filled_quantity numeric DEFAULT 0, processed_fill_qty numeric DEFAULT 0);
                CREATE TEMP TABLE qd_strategy_virtual_orders (strategy_id integer, status text);
                CREATE TEMP TABLE qd_strategy_positions (strategy_id integer REFERENCES qd_strategies_trading(id)
                    ON DELETE CASCADE, position_state text, size numeric, id serial, symbol text DEFAULT '02313.HK',
                    side text DEFAULT 'long', credential_id integer DEFAULT 4, strategy_run_id integer DEFAULT 81,
                    market_type text DEFAULT 'spot');
                CREATE TEMP TABLE qd_strategy_virtual_positions (strategy_id integer REFERENCES qd_strategies_trading(id)
                    ON DELETE CASCADE, size numeric, id serial, symbol text DEFAULT 'BTC/USDT',
                    side text DEFAULT 'long', strategy_run_id integer DEFAULT 81, market_type text DEFAULT 'spot');
                CREATE TEMP TABLE strategy_runs (
                    id integer, strategy_id integer, runtime_epoch integer, runtime_status text);
                CREATE TEMP TABLE strategy_runtime_state (
                    strategy_id integer, strategy_run_id integer, state_key text, state_json jsonb);
                CREATE TEMP TABLE strategy_runtime_locks (strategy_run_id integer);
                CREATE TEMP TABLE qd_indicator_codes (source_strategy_id integer);
                INSERT INTO qd_strategies_trading VALUES (42, 7, 'stopped', 2);
                INSERT INTO qd_strategy_runtime_leases VALUES
                    (42, 'worker', 3, NOW() + INTERVAL '30 seconds', NOW(), NOW());
            """)
            for table in ("strategy_order_fills",
                          "strategy_runtime_events", "qd_backtest_runs", "qd_backtest_trades"):
                cur.execute(f"CREATE TEMP TABLE {table} (strategy_id integer)")
        conn.commit()
        wrapper = SimpleNamespace(
            cursor=lambda: PostgresCursor(conn.cursor()), commit=conn.commit, rollback=conn.rollback,
        )

        @contextmanager
        def connection():
            yield wrapper

        for module in (strategy_service_module, strategy_command_repository, health):
            monkeypatch.setattr(module, "get_db_connection", connection)
        monkeypatch.setattr("app.utils.db.get_db_transaction", connection)
        yield conn
    finally:
        conn.close()


@pytest.fixture
def investment_database(deletion_database):
    with deletion_database.cursor() as cur:
        cur.execute("""
            DELETE FROM qd_strategy_runtime_leases WHERE strategy_id = 42;
            ALTER TABLE qd_indicator_codes ADD COLUMN source_script_source_id integer;
            ALTER TABLE qd_backtest_runs ADD COLUMN source_id integer;
            CREATE TEMP TABLE qd_script_sources (
                id integer PRIMARY KEY, user_id integer, template_key text, visibility text,
                name text, code text, source_script_source_id integer);
            CREATE TEMP TABLE qd_script_source_versions (
                id integer PRIMARY KEY, source_id integer REFERENCES qd_script_sources(id) ON DELETE CASCADE,
                user_id integer, version_no integer, template_key text, name text, code text);
            INSERT INTO qd_script_sources VALUES (10, 7, 'ai_investment', 'private', 'AI', 'code', NULL);
            INSERT INTO qd_script_source_versions VALUES (11, 10, 7, 1, 'ai_investment', 'AI', 'code');
            UPDATE qd_strategies_trading
            SET source_version_id = 11, execution_mode = 'live', trading_config = '{"ai_investment":{"enabled":true}}'
            WHERE id = 42;
        """)
    deletion_database.commit()
    return deletion_database


@pytest.mark.parametrize("reference,keep_source", [
    ("", False),
    ("INSERT INTO qd_strategies_trading (id, user_id, source_version_id) VALUES (43, 7, 11)", True),
    ("INSERT INTO qd_backtest_runs (strategy_id, source_id) VALUES (42, 10)", True),
    ("UPDATE qd_script_sources SET code = 'edited' WHERE id = 10", True),
    ("CREATE TEMP TABLE qd_portfolio_deployments (source_id integer)", False),
    ("""CREATE TEMP TABLE qd_portfolio_deployments (source_id integer);
        INSERT INTO qd_portfolio_deployments VALUES (10)""", True),
])
def test_postgres_delete_investment_only_removes_unused_source(investment_database, reference, keep_source):
    with investment_database.cursor() as cur:
        if reference:
            cur.execute(reference)
    investment_database.commit()
    assert StrategyService().delete_strategy(42, user_id=7)
    with investment_database.cursor() as cur:
        cur.execute("SELECT 1 FROM qd_strategies_trading WHERE id = 42")
        assert cur.fetchone() is None
        cur.execute("SELECT 1 FROM qd_script_sources WHERE id = 10")
        assert bool(cur.fetchone()) is keep_source
        cur.execute("SELECT 1 FROM qd_script_source_versions WHERE id = 11")
        assert bool(cur.fetchone()) is keep_source


@pytest.mark.parametrize("blocker", [
    "INSERT INTO qd_strategy_positions VALUES (42, 'open', 1)",
    "INSERT INTO pending_orders (strategy_id, status) VALUES (42, 'pending')",
])
def test_postgres_delete_investment_preserves_unsettled_strategy(investment_database, blocker):
    with investment_database.cursor() as cur:
        cur.execute(blocker)
    investment_database.commit()
    with pytest.raises(StrategyDeleteBlocked):
        StrategyService().delete_strategy(42, user_id=7)
    with investment_database.cursor() as cur:
        cur.execute("SELECT 1 FROM qd_strategies_trading WHERE id = 42 AND source_version_id = 11")
        assert cur.fetchone() is not None


def _retained_shares(db):
    with db.cursor() as cur:
        cur.execute("""
            UPDATE qd_strategies_trading SET execution_mode = 'live' WHERE id = 42;
            INSERT INTO qd_strategies_trading (id,user_id,status) VALUES (43,7,'running');
            INSERT INTO qd_strategy_positions(strategy_id,position_state,size,symbol) VALUES
                (42, 'open', 100, '02313.HK'), (42,'open',500,'03993.HK'), (43,'open',200,'02313.HK');
        """)
    db.commit()
    return StrategyService()


@pytest.fixture
def ordinary_database(deletion_database):
    with deletion_database.cursor() as cur:
        cur.execute("ALTER TABLE qd_strategies_trading ALTER COLUMN exchange_config TYPE text USING exchange_config::text")
        cur.execute("DELETE FROM qd_strategy_runtime_leases WHERE strategy_id = 42")
        cur.execute("UPDATE qd_strategies_trading SET execution_mode='live', market_category='Crypto' WHERE id=42")
    deletion_database.commit()
    return deletion_database


@pytest.mark.parametrize("mode", ["live", "signal"])
def test_preview_preserves_tiny_quantities_as_plain_decimals(ordinary_database, mode):
    with ordinary_database.cursor() as cur:
        cur.execute("UPDATE qd_strategies_trading SET execution_mode=%s WHERE id=42", (mode,))
        table = "qd_strategy_positions" if mode == "live" else "qd_strategy_virtual_positions"
        cur.execute(f"INSERT INTO {table}(strategy_id, symbol, size) VALUES (42, 'BTC/USDT', 0.000000009780000001)")
    ordinary_database.commit()
    service = StrategyService()
    state = service.deletion_preview(42, 7)
    assert state["positions"][0]["size"] == "0.000000009780000001"
    service.verify_deletion_close(42, 7, state["snapshot"])


@pytest.mark.parametrize("setup", [
    "INSERT INTO pending_orders(strategy_id,status) VALUES(42,'sent')",
    """INSERT INTO pending_orders(payload_json,status) VALUES('{"strategy_id":42}','syncing')""",
    "INSERT INTO pending_orders(strategy_id,status,filled) VALUES(42,'cancelled',2)",
    "INSERT INTO pending_orders(strategy_id,status,exchange_order_id) VALUES(42,'filled','venue-1')",
    "INSERT INTO pending_orders(strategy_id,status,execution_mode,exchange_order_id) VALUES(42,'sent','signal','venue-2')",
    "INSERT INTO qd_grid_resting_orders VALUES(42,'open',0,0)",
    "INSERT INTO qd_grid_resting_orders VALUES(42,'filled',3,2)",
    "INSERT INTO qd_strategy_virtual_orders VALUES(42,'open')",
    "INSERT INTO strategy_order_intents(strategy_id,status) VALUES(42,'submitting')",
    """INSERT INTO qd_live_order_bindings VALUES(42,4,'test','a','b');
       INSERT INTO qd_live_order_binding_identifiers VALUES(1,'client_order_id','child');
       INSERT INTO qd_execution_events VALUES(4,'test','','child',NULL,NULL,NULL)""",
])
def test_ordinary_unsettled_activity_blocks_all_paths(ordinary_database, setup):
    service = _retained_shares(ordinary_database)
    snapshot = service.deletion_preview(42, 7)["snapshot"]
    with ordinary_database.cursor() as cur:
        cur.execute(setup)
    ordinary_database.commit()
    for check in (lambda: service.deletion_preview(42, 7), lambda: service.verify_deletion_close(42, 7, snapshot),
                  lambda: service.delete_strategy(42), lambda: service.delete_strategy(42, 7, keep_positions=True, snapshot=snapshot)):
        with pytest.raises(StrategyDeleteBlocked, match="deletePendingOrders"):
            check()
    assert service.batch_delete_strategies([42], 7)["deleted_ids"] == []


def test_fully_posted_fills_and_other_strategies_do_not_block_deletion(ordinary_database):
    with ordinary_database.cursor() as cur:
        cur.execute("""
            INSERT INTO pending_orders(strategy_id,status,filled) VALUES(42,'filled',3),(43,'sent',0);
            INSERT INTO qd_strategy_trades VALUES(1,1),(1,2);
            INSERT INTO qd_grid_resting_orders VALUES(42,'cancelled',1,1),(43,'open',0,0);
        """)
    ordinary_database.commit()
    service = StrategyService()
    assert service.deletion_preview(42, 7)["positions"] == []
    assert service.delete_strategy(42, 7)
    with ordinary_database.cursor() as cur:
        cur.execute("SELECT strategy_id FROM pending_orders")
        assert [r["strategy_id"] for r in cur.fetchall()] == [43]


def test_ordinary_signal_notifications_are_not_resting_orders(ordinary_database):
    with ordinary_database.cursor() as cur:
        cur.execute("""
            UPDATE qd_strategies_trading SET execution_mode='signal' WHERE id=42;
            INSERT INTO pending_orders(strategy_id,status,execution_mode) VALUES(42,'sent','signal');
            INSERT INTO qd_strategy_virtual_positions(strategy_id,size) VALUES(42,1);
        """)
    ordinary_database.commit()
    service = StrategyService()
    preview = service.deletion_preview(42, 7)
    assert not preview["can_keep"] and preview["execution_mode"] == "signal"
    with pytest.raises(StrategyDeleteBlocked, match="deleteOpenPositions"):
        service.delete_strategy(42, 7)
    service.verify_deletion_close(42, 7, preview["snapshot"])
    with ordinary_database.cursor() as cur:
        cur.execute("DELETE FROM qd_strategy_virtual_positions WHERE strategy_id=42")
    ordinary_database.commit()
    with pytest.raises(StrategyDeleteBlocked, match="deleteStateChanged"):
        service.delete_strategy(42, 7, snapshot=preview["snapshot"])
    assert service.delete_strategy(42, 7, snapshot=service.deletion_preview(42, 7)["snapshot"])


@pytest.mark.parametrize("database", ["investment_database", "ordinary_database"])
def test_keep_requires_current_confirmed_owner_and_does_not_touch_shared_position(request, database):
    investment_database = request.getfixturevalue(database)
    service = _retained_shares(investment_database)
    assert service.deletion_preview(42, 999) is None
    state = service.deletion_preview(42, 7)
    assert state["can_keep"] and [r["size"] for r in state["positions"]] == ["100", "500"]
    with pytest.raises(StrategyDeleteBlocked, match="deleteOpenPositions"):
        service.delete_strategy(42, user_id=7)
    for options in ({"keep_positions": True}, {"keep_positions": "true", "snapshot": state["snapshot"]}):
        with pytest.raises(StrategyDeleteBlocked, match="deleteStateChanged"):
            service.delete_strategy(42, user_id=7, **options)
    assert not service.delete_strategy(42, user_id=999, keep_positions=True, snapshot=state["snapshot"])
    assert service.delete_strategy(42, user_id=7, keep_positions=True, snapshot=state["snapshot"])
    with investment_database.cursor() as cur:
        cur.execute("SELECT strategy_id,size FROM qd_strategy_positions")
        assert [tuple(r.values()) for r in cur.fetchall()] == [(43, 200)]
        cur.execute("SELECT 1 FROM qd_strategy_commands")
        assert not cur.fetchone()


@pytest.mark.parametrize("change,reason", [
    ("UPDATE qd_strategy_positions SET size=300 WHERE strategy_id=42", "deleteStateChanged"),
    ("UPDATE qd_strategies_trading SET desired_runtime_epoch=3 WHERE id=42", "deleteStateChanged"),
    ("""UPDATE qd_strategies_trading SET exchange_config='{"credential_id":9}' WHERE id=42""", "deleteStateChanged"),
    ("UPDATE qd_strategies_trading SET status='running' WHERE id=42", "stopBeforeDelete"),
    ("INSERT INTO qd_strategy_commands(id,strategy_id,status) VALUES (7,42,'pending')", "stopBeforeDelete"),
    ("""INSERT INTO qd_strategy_commands(id,strategy_id,status,lease_expires_at)
        VALUES (7,42,'processing',NOW()-INTERVAL '1 second')""", "stopBeforeDelete"),
    ("INSERT INTO pending_orders(strategy_id,status) VALUES(42,'partial')", "deletePendingOrders"),
    ("""INSERT INTO qd_live_order_bindings VALUES(42,4,'test','a','b');
        INSERT INTO qd_execution_events VALUES(4,'test','a','',NULL,NULL,NULL)""", "deletePendingOrders"),
])
def test_keep_and_close_recheck_snapshot(investment_database, change, reason):
    service = _retained_shares(investment_database)
    snapshot = service.deletion_preview(42, 7)["snapshot"]
    with investment_database.cursor() as cur:
        cur.execute(change)
    investment_database.commit()
    with pytest.raises(StrategyDeleteBlocked, match=reason):
        service.verify_deletion_close(42, 7, snapshot, executing_command=9)
    with pytest.raises(StrategyDeleteBlocked, match=reason):
        service.delete_strategy(42, user_id=7, keep_positions=True, snapshot=snapshot)


def test_signal_cannot_detach_and_flat_requires_settled_orders(investment_database):
    service = _retained_shares(investment_database)
    with investment_database.cursor() as cur:
        cur.execute("UPDATE qd_strategies_trading SET execution_mode='signal' WHERE id=42")
    investment_database.commit()
    with pytest.raises(StrategyDeleteBlocked, match="deleteStateChanged"):
        service.deletion_preview(42, 7)
    with investment_database.cursor() as cur:
        cur.execute("DELETE FROM qd_strategy_positions WHERE strategy_id=42")
        cur.execute("INSERT INTO qd_strategy_virtual_positions(strategy_id,size) VALUES(42,0.2)")
    investment_database.commit()
    state = service.deletion_preview(42, 7)
    assert state["positions"] == [{"symbol": "BTC/USDT", "size": "0.2", "side": "long"}]
    assert not state["can_keep"]
    with pytest.raises(StrategyDeleteBlocked, match="deleteStateChanged"):
        service.delete_strategy(42, 7, keep_positions=True, snapshot=state["snapshot"])
    with investment_database.cursor() as cur:
        cur.execute("DELETE FROM qd_strategy_virtual_positions WHERE strategy_id=42")
        cur.execute("INSERT INTO pending_orders(strategy_id,status) VALUES(42,'submitted')")
    investment_database.commit()
    with pytest.raises(StrategyDeleteBlocked, match="deletePendingOrders"):
        service.delete_strategy(42, 7)
    with investment_database.cursor() as cur:
        cur.execute("UPDATE pending_orders SET status='filled' WHERE strategy_id=42")
    investment_database.commit()
    state = service.deletion_preview(42, 7)
    assert not state["positions"]
    assert service.delete_strategy(42, 7, snapshot=state["snapshot"])


@pytest.mark.parametrize("database", ["investment_database", "ordinary_database"])
def test_close_orders_match_preview_even_with_shared_account_and_symbol(monkeypatch, request, database):
    investment_database = request.getfixturevalue(database)
    from app.services import trading_executor

    service = _retained_shares(investment_database)
    with investment_database.cursor() as cur:
        cur.execute("""
            ALTER TABLE qd_strategy_positions ADD COLUMN entry_price numeric DEFAULT 12,
                ADD COLUMN current_price numeric DEFAULT 13;
            INSERT INTO strategy_runs VALUES (81, 42, 2, 'stopped'), (82, 43, 1, 'running');
        """)
    investment_database.commit()
    preview = service.deletion_preview(42, 7)
    service.verify_deletion_close(42, 7, preview["snapshot"], executing_command=5)
    monkeypatch.setattr(trading_executor, "get_db_connection", strategy_service_module.get_db_connection)
    orders = []
    executor = SimpleNamespace(
        _load_strategy=lambda sid: {"user_id": 7, "market_category": "HKStock", "execution_mode": "live"},
        stop_strategy=lambda sid: sid == 42,
        order_gateway=SimpleNamespace(submit=lambda request: orders.append(request) or len(orders)),
    )
    result = trading_executor.TradingExecutor.stop_strategy_with_policy(executor, 42, close_positions=True)
    assert result["success"] and result["close_orders_queued"] == 2
    assert [(o.strategy_id, o.strategy_run_id, o.action, o.symbol, o.quantity) for o in orders] == [
        (42, 81, "close_long", "02313.HK", 100), (42, 81, "close_long", "03993.HK", 500),
    ]


@pytest.mark.parametrize("changed", [False, True])
def test_close_command_rechecks_before_dispatch(monkeypatch, investment_database, changed):
    from inspect import unwrap
    from flask import Flask, g
    from app.routes import strategy as routes
    from app.services.strategy_command_repository import StrategyCommandRepository
    from app.utils import db_postgres

    service = _retained_shares(investment_database)
    with investment_database.cursor() as cur:
        cur.execute("""
            ALTER TABLE qd_strategy_commands ALTER COLUMN id SET NOT NULL;
            ALTER TABLE qd_strategy_commands ALTER COLUMN id ADD GENERATED BY DEFAULT AS IDENTITY;
            ALTER TABLE qd_strategy_commands ALTER COLUMN status SET DEFAULT 'pending';
            ALTER TABLE qd_strategy_commands ADD COLUMN user_id integer;
            ALTER TABLE qd_strategy_commands ADD COLUMN idempotency_key text UNIQUE;
        """)
    investment_database.commit()
    monkeypatch.setattr(db_postgres, "get_pg_connection", strategy_service_module.get_db_connection)
    snapshot = service.deletion_preview(42, 7)["snapshot"]
    monkeypatch.setattr(routes, "get_strategy_service", lambda: service)
    app = Flask(__name__)
    with app.test_request_context(method="POST", json={"close_positions": True, "delete_snapshot": snapshot}):
        g.user_id = 7
        response = app.make_response(unwrap(routes.stop_strategy)(42))
    assert response.status_code == 202
    assert response.json["data"]["status"] == "stopping"
    command = StrategyCommandRepository().get(response.json["data"]["command_id"])
    assert command.payload["delete_snapshot"] == snapshot
    assert command.user_id == 7 and command.payload["close_positions"] is True
    assert command.payload["requested_runtime_epoch"] == 2
    with pytest.raises(StrategyDeleteBlocked):
        service.queue_deletion_close(42, 7, snapshot)
    with investment_database.cursor() as cur:
        cur.execute("UPDATE qd_strategy_commands SET status='processing'")
        if changed:
            cur.execute("UPDATE qd_strategy_positions SET size=50 WHERE strategy_id=42")
    investment_database.commit()
    worker = _database_worker()
    calls, results = [], []
    monkeypatch.setattr(worker.repository, "runtime_request", lambda sid: {"desired_runtime_epoch": 2})
    monkeypatch.setattr(worker.repository, "complete", lambda cid, result: results.append(result))
    monkeypatch.setattr(worker, "_stop_strategy", lambda sid, close_positions:
                        calls.append((sid, close_positions)) or {"status": "stopped"})
    worker._execute(command)
    assert calls == ([] if changed else [(42, True)])
    assert results[0]["status"] == ("skipped" if changed else "stopped")


def test_polling_an_old_deletion_close_does_not_stop_a_new_run(monkeypatch):
    from inspect import unwrap
    from unittest.mock import Mock
    from flask import Flask, g
    from app.routes import strategy as routes
    from app.services.strategy_command_client import StrategyCommandClient

    service = Mock()
    command = SimpleNamespace(id=11, strategy_id=42, attempts=1, command_type="stop", status="succeeded",
                              payload={"close_positions": True, "delete_snapshot": "old"}, result={"status": "stopped"})
    client = StrategyCommandClient(SimpleNamespace(get=lambda cid: command))
    monkeypatch.setattr(routes, "_strategy", lambda sid: {"id": sid, "status": "running"})
    monkeypatch.setattr(routes, "get_strategy_service", lambda: service)
    monkeypatch.setattr(routes, "get_trading_executor", lambda: client)
    app = Flask(__name__)
    with app.test_request_context():
        g.user_id = 7
        response = app.make_response(unwrap(routes.strategy_command_status)(42, 11))
    assert response.status_code == 200
    assert response.json["data"]["status"] == "stopped"
    assert "delete_snapshot" not in response.json["data"]
    service.update_strategy_status.assert_not_called()


@pytest.mark.parametrize("database", ["investment_database", "ordinary_database"])
def test_deletion_api_uses_authenticated_owner(monkeypatch, request, database):
    investment_database = request.getfixturevalue(database)
    import inspect
    from flask import Flask, g
    from app.routes import strategy as routes

    service = _retained_shares(investment_database)
    monkeypatch.setattr(routes, "get_strategy_service", lambda: service)
    monkeypatch.setattr(routes, "get_trading_executor", lambda: SimpleNamespace(is_running=lambda sid: False))
    application = Flask(__name__)

    def call(handler, *, owner=7, method="GET", payload=None):
        with application.test_request_context("/", method=method, json=payload):
            g.user_id = owner
            return application.make_response(inspect.unwrap(handler)(strategy_id=42))

    assert call(routes.preview_strategy_deletion, owner=8).status_code == 404
    preview = call(routes.preview_strategy_deletion)
    assert preview.headers["Cache-Control"] == "no-store"
    confirm = {"delete_snapshot": preview.json["data"]["snapshot"], "keep_positions": True}
    assert call(routes.stop_strategy, method="POST", payload=confirm).status_code == 400
    close = {"delete_snapshot": "stale", "close_positions": True}
    assert call(routes.stop_strategy, method="POST", owner=8, payload=close).status_code == 404
    assert call(routes.stop_strategy, method="POST", payload=close).status_code == 409
    assert call(routes.delete_strategy, method="DELETE").json["msg"] == "strategyV2.deleteOpenPositions"
    assert call(routes.delete_strategy, method="DELETE", owner=8, payload=confirm).status_code == 404
    invalid = dict(confirm, keep_positions="false")
    assert call(routes.delete_strategy, method="DELETE", payload=invalid).status_code == 400
    assert call(routes.delete_strategy, method="DELETE", payload=confirm).status_code == 200


def _database_worker():
    from app.services.strategy_command_repository import StrategyCommandRepository
    from app.workers.trading import TradingWorker

    executor = SimpleNamespace(running_strategies={}, lock=threading.Lock(),
                               clear_runtime_fencing_token=lambda sid: None)
    worker = TradingWorker(executor, StrategyCommandRepository())
    worker.worker_id = "worker"
    worker._lease_heartbeat.watch_strategy(42)
    return worker


def test_postgres_active_lease_requires_acknowledgement_by_current_owner(deletion_database):
    from app.services.strategy_runtime import health

    def ready():
        snapshot = {42: health._empty_snapshot()}
        health._load_runtime_leases(snapshot, "%s", [42])
        assert snapshot[42]["runtime_lease_active"]
        return snapshot[42]["runtime_ready"]

    with deletion_database.cursor() as cur:
        cur.execute("""
            UPDATE qd_strategies_trading SET status='running' WHERE id=42;
            INSERT INTO strategy_runs VALUES (80, 42, 2, 'running');
            INSERT INTO strategy_runtime_state VALUES (42, 80, 'runtime_ready', '{"fencing_token":2}');
        """)
        assert not ready()
        cur.execute("""UPDATE strategy_runtime_state SET state_json='{"fencing_token":3}'""")
        assert ready()
        cur.execute("UPDATE qd_strategies_trading SET desired_runtime_epoch=3 WHERE id=42")
        assert not ready()


def test_postgres_exited_runtime_unblocks_transactional_delete(deletion_database):
    from app.services.strategy_runtime import health

    worker = _database_worker()
    snapshot = {42: health._empty_snapshot()}
    health._load_runtime_leases(snapshot, "%s", [42])
    assert health._health_state(snapshot[42], strategy_status="stopped", now=100) == "stopping"
    with pytest.raises(StrategyDeleteBlocked):
        StrategyService().delete_strategy(42, user_id=7)

    worker._renew_runtime_leases()
    assert not worker.repository.has_active_strategy_lease(42)
    assert StrategyService().delete_strategy(42, user_id=7)
    with deletion_database.cursor() as cur:
        cur.execute("SELECT * FROM qd_strategies_trading")
        assert cur.fetchall() == []


def test_postgres_cleanup_never_revokes_live_or_reassigned_runtime(deletion_database):
    worker = _database_worker()
    worker.executor.running_strategies[42] = object()
    worker._renew_runtime_leases()
    assert worker.repository.has_active_strategy_lease(42)
    with pytest.raises(StrategyDeleteBlocked):
        StrategyService().delete_strategy(42, user_id=7)
    worker.executor.running_strategies.clear()
    with deletion_database.cursor() as cur:
        cur.execute("UPDATE qd_strategy_runtime_leases SET owner_id='replacement', fencing_token=4")
    deletion_database.commit()
    worker._renew_runtime_leases()
    with deletion_database.cursor() as cur:
        cur.execute("SELECT owner_id, fencing_token FROM qd_strategy_runtime_leases")
        assert dict(cur.fetchone()) == {"owner_id": "replacement", "fencing_token": 4}
    with pytest.raises(StrategyDeleteBlocked):
        StrategyService().delete_strategy(42, user_id=7)


def test_postgres_stop_command_health_and_delete_guard(deletion_database):
    from app.services.strategy_runtime import health

    worker = _database_worker()
    worker._renew_runtime_leases()
    with deletion_database.cursor() as cur:
        cur.execute("""INSERT INTO qd_strategy_commands
            (id, strategy_id, command_type, status, payload_json, lease_expires_at)
            VALUES (1, 42, 'stop', 'processing', '{"requested_runtime_epoch": 2}', NOW() + INTERVAL '30 seconds')""")
    deletion_database.commit()
    snapshot = {42: health._empty_snapshot()}
    health._load_active_commands(snapshot, "%s", [42])
    assert snapshot[42]["stop_pending"] and snapshot[42]["runtime_command_active"]
    with pytest.raises(StrategyDeleteBlocked):
        StrategyService().delete_strategy(42, user_id=7)
    with deletion_database.cursor() as cur:
        cur.execute("UPDATE qd_strategy_commands SET lease_expires_at=NOW() - INTERVAL '1 second'")
    deletion_database.commit()
    with pytest.raises(StrategyDeleteBlocked):
        StrategyService().delete_strategy(42, user_id=7)
    with deletion_database.cursor() as cur:
        cur.execute("UPDATE qd_strategy_commands SET status='completed'")
    deletion_database.commit()
    assert StrategyService().delete_strategy(42, user_id=7)


def test_postgres_old_pending_stop_does_not_hide_new_run(deletion_database):
    from app.services.strategy_runtime import health

    with deletion_database.cursor() as cur:
        cur.execute("""INSERT INTO qd_strategy_commands
            (id, strategy_id, command_type, status, payload_json)
            VALUES (1, 42, 'stop', 'pending', '{"requested_runtime_epoch": 1}')""")
    deletion_database.commit()
    snapshot = {42: health._empty_snapshot()}
    health._load_active_commands(snapshot, "%s", [42])
    assert not snapshot[42]["stop_pending"] and not snapshot[42]["runtime_command_active"]


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize("active", [True, False])
def test_user_and_admin_delete_never_auto_stop(monkeypatch, admin, active):
    import inspect
    import app as app_module
    from flask import Flask, g
    from app.routes import strategy as routes, user as user_routes

    calls = []

    def delete(sid, **kwargs):
        calls.append("delete")
        return True

    service = SimpleNamespace(get_strategy=lambda *a, **kw: {"id": 42, "user_id": 7, "status": "stopped"},
                              delete_strategy=delete)
    executor = SimpleNamespace(is_running=lambda sid: active,
                               stop_strategy_with_policy=lambda *a, **k: pytest.fail("unexpected auto-stop"))
    monkeypatch.setattr(routes, "get_strategy_service", lambda: service)
    monkeypatch.setattr(routes, "get_trading_executor", lambda: executor)
    monkeypatch.setattr(app_module, "get_trading_executor", lambda: executor)
    application = Flask(__name__)
    with application.test_request_context("/delete?id=42", method="DELETE"):
        g.user_id = 1 if admin else 7
        handler = user_routes.admin_delete_system_strategy if admin else routes.delete_strategy
        response = inspect.unwrap(handler)(**({} if admin else {"strategy_id": 42}))
        response = application.make_response(response)
        assert response.status_code == (409 if active else 200)
        assert calls == ([] if active else ["delete"])
