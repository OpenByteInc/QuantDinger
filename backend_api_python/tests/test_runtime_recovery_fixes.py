"""Regression tests for startup recovery, heartbeat timeouts, and fill_source width."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from app.services.strategy_v2.contract import StrategyV2ContractError
from app.services.trading_executor import TradingExecutor
from app.workers import lease_heartbeat as heartbeat_module


BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_startup_compile_timeout_preserves_running_status_for_retry(monkeypatch):
    logs = []
    marked_stopped = []
    monkeypatch.setattr(
        "app.services.trading_executor.append_strategy_log",
        lambda sid, level, msg: logs.append((sid, level, msg)),
    )
    monkeypatch.setattr(
        TradingExecutor,
        "_mark_stopped",
        staticmethod(lambda sid, *, expected_epoch=None: marked_stopped.append((sid, expected_epoch))),
    )
    executor = TradingExecutor()
    exc = StrategyV2ContractError("Code execution timed out after 10 seconds; subprocess terminated")

    preserve_run, exit_reason = executor._handle_strategy_loop_exception(
        7,
        {"desired_runtime_epoch": 3},
        None,
        exc,
    )

    assert preserve_run is True
    assert "timed out" in exit_reason.lower()
    assert marked_stopped == []
    assert logs == [(7, "warning", str(exc))]


def test_non_timeout_contract_error_still_marks_strategy_stopped(monkeypatch):
    logs = []
    marked_stopped = []
    monkeypatch.setattr(
        "app.services.trading_executor.append_strategy_log",
        lambda sid, level, msg: logs.append((sid, level, msg)),
    )
    monkeypatch.setattr(
        TradingExecutor,
        "_mark_stopped",
        staticmethod(lambda sid, *, expected_epoch=None: marked_stopped.append((sid, expected_epoch))),
    )
    executor = TradingExecutor()
    exc = StrategyV2ContractError("strategyV2.initializeRequired")

    preserve_run, exit_reason = executor._handle_strategy_loop_exception(
        8,
        {"desired_runtime_epoch": 4},
        None,
        exc,
    )

    assert preserve_run is False
    assert exit_reason == "strategyV2.initializeRequired"
    assert marked_stopped == [(8, 4)]
    assert logs == [(8, "error", "strategyV2.initializeRequired")]


def test_lease_heartbeat_open_connection_defaults_and_env_overrides(monkeypatch):
    captured = []

    def fake_connect(**kwargs):
        captured.append(kwargs)
        return SimpleNamespace(autocommit=False)

    monkeypatch.setattr(heartbeat_module, "_get_database_url", lambda: "postgresql://u:p@localhost/db")
    monkeypatch.setattr(
        heartbeat_module,
        "_parse_database_url",
        lambda _url: {"dbname": "db", "user": "u", "password": "p", "host": "localhost", "port": 5432},
    )
    monkeypatch.setattr(heartbeat_module.psycopg2, "connect", fake_connect)

    for key in (
        "TRADING_HEARTBEAT_CONNECT_TIMEOUT_SEC",
        "TRADING_HEARTBEAT_STATEMENT_TIMEOUT_MS",
        "TRADING_HEARTBEAT_LOCK_TIMEOUT_MS",
        "TRADING_HEARTBEAT_TCP_USER_TIMEOUT_MS",
    ):
        monkeypatch.delenv(key, raising=False)

    conn = heartbeat_module.LeaseHeartbeat._open_connection()
    assert conn.autocommit is True
    assert captured[-1]["connect_timeout"] == 3
    assert captured[-1]["options"] == "-c timezone=UTC -c statement_timeout=3000 -c lock_timeout=1000"
    assert captured[-1]["tcp_user_timeout"] == 5000

    monkeypatch.setenv("TRADING_HEARTBEAT_CONNECT_TIMEOUT_SEC", "6")
    monkeypatch.setenv("TRADING_HEARTBEAT_STATEMENT_TIMEOUT_MS", "5000")
    monkeypatch.setenv("TRADING_HEARTBEAT_LOCK_TIMEOUT_MS", "2000")
    monkeypatch.setenv("TRADING_HEARTBEAT_TCP_USER_TIMEOUT_MS", "8000")

    heartbeat_module.LeaseHeartbeat._open_connection()
    assert captured[-1]["connect_timeout"] == 6
    assert captured[-1]["options"] == "-c timezone=UTC -c statement_timeout=5000 -c lock_timeout=2000"
    assert captured[-1]["tcp_user_timeout"] == 8000

    monkeypatch.setenv("TRADING_HEARTBEAT_CONNECT_TIMEOUT_SEC", "0")
    monkeypatch.setenv("TRADING_HEARTBEAT_STATEMENT_TIMEOUT_MS", "invalid")
    heartbeat_module.LeaseHeartbeat._open_connection()
    assert captured[-1]["connect_timeout"] == 1
    assert captured[-1]["options"] == "-c timezone=UTC -c statement_timeout=3000 -c lock_timeout=2000"


def test_trade_fill_source_schema_fits_all_processor_values():
    init_sql = (BACKEND_ROOT / "migrations" / "init.sql").read_text(encoding="utf-8")
    migration_sql = (
        BACKEND_ROOT / "migrations" / "20261229_widen_trade_fill_source.sql"
    ).read_text(encoding="utf-8")
    processor_src = (
        BACKEND_ROOT / "app" / "services" / "execution_streams" / "processor.py"
    ).read_text(encoding="utf-8")

    assert "fill_source VARCHAR(64) DEFAULT ''" in init_sql
    assert "ALTER TABLE qd_strategy_trades" in init_sql
    assert "ALTER COLUMN fill_source TYPE VARCHAR(64);" in init_sql
    assert "ALTER TABLE qd_strategy_trades" in migration_sql
    assert "ALTER COLUMN fill_source TYPE VARCHAR(64);" in migration_sql

    values = re.findall(r'fill_source\s*=\s*"([^"]+)"', processor_src)
    assert "private_websocket_native_protection" in values
    assert all(len(value) <= 64 for value in values)
