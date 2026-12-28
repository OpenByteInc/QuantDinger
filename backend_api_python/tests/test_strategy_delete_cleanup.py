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
            self.current_row = {"id": 42} if self.strategy_exists else None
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
    assert "UPDATE qd_strategy_commands SET status = 'cancelled'" in sql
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
                    execution_mode text DEFAULT 'signal', exchange_config jsonb DEFAULT '{}');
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
                    exchange_order_id text, client_order_id text);
                CREATE TEMP TABLE qd_execution_events (
                    credential_id integer, exchange_id text, exchange_order_id text, client_order_id text,
                    processed_at timestamptz, process_error text, next_attempt_at timestamptz);
                CREATE TEMP TABLE pending_orders (strategy_id integer, payload_json text);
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
            for table in ("strategy_order_fills", "strategy_order_intents",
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
        yield conn
    finally:
        conn.close()


@pytest.fixture
def investment_database(deletion_database):
    with deletion_database.cursor() as cur:
        cur.execute("""
            DELETE FROM qd_strategy_runtime_leases WHERE strategy_id = 42;
            ALTER TABLE pending_orders ADD COLUMN status text;
            ALTER TABLE qd_indicator_codes ADD COLUMN source_script_source_id integer;
            ALTER TABLE qd_backtest_runs ADD COLUMN source_id integer;
            CREATE TEMP TABLE qd_strategy_positions (strategy_id integer, position_state text, size numeric);
            CREATE TEMP TABLE qd_script_sources (
                id integer PRIMARY KEY, user_id integer, template_key text, visibility text,
                name text, code text, source_script_source_id integer);
            CREATE TEMP TABLE qd_script_source_versions (
                id integer PRIMARY KEY, source_id integer REFERENCES qd_script_sources(id) ON DELETE CASCADE,
                user_id integer, version_no integer, template_key text, name text, code text);
            INSERT INTO qd_script_sources VALUES (10, 7, 'ai_investment', 'private', 'AI', 'code', NULL);
            INSERT INTO qd_script_source_versions VALUES (11, 10, 7, 1, 'ai_investment', 'AI', 'code');
            UPDATE qd_strategies_trading
            SET source_version_id = 11, trading_config = '{"ai_investment":{"enabled":true}}'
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


@pytest.mark.parametrize("admin,stop_status,expected_status,deleted", [
    (False, "stopped", 409, False),
    (True, "stopped", 200, True),
    (True, "stopping", 409, False),
])
def test_user_and_admin_delete_preserve_stop_confirmation(monkeypatch, admin, stop_status, expected_status, deleted):
    import inspect
    import app as app_module
    from flask import Flask, g
    from app.routes import strategy as routes, user as user_routes

    calls = []

    def stop(sid, *, close_positions):
        assert not close_positions
        calls.append("stop")
        return {"status": stop_status, "success": True}

    def delete(sid, **kwargs):
        calls.append("delete")
        return True

    service = SimpleNamespace(get_strategy=lambda *a, **kw: {"id": 42, "user_id": 7, "status": "stopped"},
                              delete_strategy=delete)
    executor = SimpleNamespace(is_running=lambda sid: True, stop_strategy_with_policy=stop)
    monkeypatch.setattr(routes, "get_strategy_service", lambda: service)
    monkeypatch.setattr(routes, "get_trading_executor", lambda: executor)
    monkeypatch.setattr(app_module, "get_trading_executor", lambda: executor)
    application = Flask(__name__)
    with application.test_request_context("/delete?id=42", method="DELETE"):
        g.user_id = 1 if admin else 7
        handler = user_routes.admin_delete_system_strategy if admin else routes.delete_strategy
        response = inspect.unwrap(handler)(**({} if admin else {"strategy_id": 42}))
        response = application.make_response(response)
        assert response.status_code == expected_status
        assert ("delete" in calls) is deleted
        assert ("stop" in calls) is admin
