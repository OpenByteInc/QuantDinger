"""Regression tests for startup recovery, heartbeat timeouts, and fill_source width."""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.live_trading import external_flat_close as external_close_module
from app.services.live_trading import records as records_module
from app.services.live_trading.leg_context import LegContext
from app.services.pending_orders import fill_records as fill_records_module
from app.services.strategy_runtime.scheduler import ScheduledRuntimeHandle
from app.services.strategy_v2.contract import StrategyV2ContractError
from app.services.trading_executor import TradingExecutor
from app.workers import lease_heartbeat as heartbeat_module
from app.workers.trading import TradingWorker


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


def test_trade_fill_source_schema_fits_all_processor_values(monkeypatch):
    init_sql = (BACKEND_ROOT / "migrations" / "init.sql").read_text(encoding="utf-8")
    migration_sql = (
        BACKEND_ROOT / "migrations" / "20261229_widen_trade_fill_source.sql"
    ).read_text(encoding="utf-8")
    records_src = (
        BACKEND_ROOT / "app" / "services" / "live_trading" / "records.py"
    ).read_text(encoding="utf-8")
    processor_src = (
        BACKEND_ROOT / "app" / "services" / "execution_streams" / "processor.py"
    ).read_text(encoding="utf-8")

    assert "fill_source VARCHAR(64) DEFAULT ''" in init_sql
    add_pos_init = init_sql.index("ADD COLUMN IF NOT EXISTS fill_source VARCHAR(64) DEFAULT ''")
    widen_pos_init = init_sql.index("ALTER COLUMN fill_source TYPE VARCHAR(64);")
    assert add_pos_init < widen_pos_init

    add_pos_mig = migration_sql.index("ADD COLUMN IF NOT EXISTS fill_source VARCHAR(64) DEFAULT ''")
    widen_pos_mig = migration_sql.index("ALTER COLUMN fill_source TYPE VARCHAR(64);")
    assert add_pos_mig < widen_pos_mig
    assert "idx_strategy_trades_exchange_fill" in init_sql
    assert "idx_strategy_trades_exchange_fill" in migration_sql
    assert "fill_source VARCHAR(32)" not in records_src

    executed = []

    @contextmanager
    def fake_db():
        cursor = SimpleNamespace(execute=lambda sql: executed.append(sql), close=lambda: None)
        yield SimpleNamespace(cursor=lambda: cursor, commit=lambda: None)

    monkeypatch.setattr(records_module, "get_db_connection", fake_db)
    records_module.ensure_position_ledger_schema()
    records_module.ensure_position_ledger_schema()

    fill_source_adds = [
        sql for sql in executed if "ADD COLUMN IF NOT EXISTS fill_source VARCHAR(64)" in sql
    ]
    fill_source_widens = [
        sql for sql in executed if "ALTER COLUMN fill_source TYPE VARCHAR(64)" in sql
    ]
    fill_indexes = [sql for sql in executed if "idx_strategy_trades_exchange_fill" in sql]
    assert len(fill_source_adds) == 2
    assert len(fill_source_widens) == 2
    assert len(fill_indexes) == 2

    values = re.findall(r'fill_source\s*=\s*"([^"]+)"', processor_src)
    assert "private_websocket_native_protection" in values
    assert all(len(value) <= 64 for value in values)


class _InMemoryFillLedger:
    def __init__(self):
        self.events = []
        self.trades = []
        self.positions = {
            (7, "BTC/USDT", "long"): {"size": 4.0, "entry_price": 100.0},
        }
        self._next_trade_id = 1

    def lock(self, strategy_id: int) -> None:
        self.events.append(("lock", int(strategy_id)))

    def has_fill(
        self,
        *,
        strategy_id: int,
        exchange_fill_id: str,
        credential_id=None,
        market_type: str = "",
        symbol: str = "",
        inst_id: str = "",
    ) -> bool:
        self.events.append(("check_fill", int(strategy_id), exchange_fill_id))
        for trade in self.trades:
            if trade["strategy_id"] != int(strategy_id):
                continue
            if trade["exchange_fill_id"] != str(exchange_fill_id).strip():
                continue
            if credential_id is not None and trade["credential_id"] != int(credential_id):
                continue
            if market_type and trade["market_type"] != market_type:
                continue
            if symbol and trade["symbol"] != symbol:
                continue
            if inst_id and trade["inst_id"] and trade["inst_id"] != inst_id:
                continue
            return True
        return False

    def apply_position(self, *, strategy_id: int, symbol: str, signal_type: str, filled: float, avg_price: float, **_kw):
        self.events.append(("mutate_position", int(strategy_id), float(filled)))
        side = "long" if "long" in signal_type else "short"
        key = (int(strategy_id), symbol, side)
        pos = self.positions[key]
        profit = (float(avg_price) - pos["entry_price"]) * float(filled)
        pos["size"] -= float(filled)
        return profit, dict(pos), pos["entry_price"]

    def record_trade(self, **kwargs) -> int:
        leg = kwargs.get("leg")
        fill_source = str(kwargs.get("fill_source") or (leg.fill_source if leg else ""))
        self.events.append(("record_trade", int(kwargs["strategy_id"]), fill_source))
        trade_id = self._next_trade_id
        self._next_trade_id += 1
        self.trades.append(
            {
                "id": trade_id,
                "strategy_id": int(kwargs["strategy_id"]),
                "symbol": str(kwargs["symbol"]),
                "market_type": str(kwargs.get("market_type") or (leg.normalized_market_type() if leg else "swap")),
                "credential_id": int(kwargs.get("credential_id") or (leg.credential_id if leg else 0)),
                "inst_id": str(kwargs.get("inst_id") or (leg.inst_id if leg else "")),
                "fill_source": fill_source,
                "execution_event_id": int(kwargs.get("execution_event_id") or 0),
                "exchange_fill_id": str(kwargs.get("exchange_fill_id") or ""),
                "amount": float(kwargs["amount"]),
                "commission_quote": float(kwargs.get("commission_quote") or 0.0),
                "profit": float(kwargs.get("profit") or 0.0),
            }
        )
        return trade_id


@pytest.mark.parametrize("position_sync_first", [True, False])
def test_position_sync_and_native_protection_deduplicate_under_strategy_lock(
    monkeypatch, position_sync_first,
):
    ledger = _InMemoryFillLedger()

    @contextmanager
    def fake_tx():
        yield SimpleNamespace()

    @contextmanager
    def fake_db():
        cursor = SimpleNamespace(
            execute=lambda sql, params=(): None,
            fetchone=lambda: None,
            close=lambda: None,
        )
        yield SimpleNamespace(cursor=lambda: cursor, commit=lambda: None)

    monkeypatch.setattr(external_close_module, "get_db_transaction", fake_tx)
    monkeypatch.setattr(external_close_module, "lock_strategy_fills", ledger.lock)
    monkeypatch.setattr(external_close_module, "has_recorded_exchange_fill", ledger.has_fill)
    monkeypatch.setattr(external_close_module, "record_trade", ledger.record_trade)
    monkeypatch.setattr(external_close_module, "apply_fill_to_local_position", ledger.apply_position)
    monkeypatch.setattr(
        external_close_module,
        "_fetch_position",
        lambda sid, sym, side: dict(ledger.positions.get((int(sid), sym, side), {})),
    )
    monkeypatch.setattr(external_close_module, "append_strategy_log", lambda *a, **k: None)

    monkeypatch.setattr(fill_records_module, "get_db_transaction", fake_tx)
    monkeypatch.setattr(fill_records_module, "get_db_connection", fake_db)
    monkeypatch.setattr(fill_records_module, "lock_strategy_fills", ledger.lock)
    monkeypatch.setattr(fill_records_module, "has_recorded_exchange_fill", ledger.has_fill)
    monkeypatch.setattr(fill_records_module, "record_trade", ledger.record_trade)
    monkeypatch.setattr(fill_records_module, "apply_fill_to_local_position", ledger.apply_position)
    monkeypatch.setattr(
        fill_records_module,
        "resolve_leg_context",
        lambda **kw: LegContext(
            market_type=kw["market_type"],
            credential_id=10,
            inst_id=kw["inst_id"],
            fill_source=kw["fill_source"],
        ),
    )
    monkeypatch.setattr(fill_records_module, "invalidate_position_sync_snapshot_for_exchange", lambda **kw: None)

    def run_position_sync():
        return external_close_module.record_external_flat_close(
            strategy_id=7,
            symbol="BTC/USDT",
            side="long",
            amount=2.0,
            entry_price=100.0,
            close_price=110.0,
            commission=0.2,
            commission_ccy="USDT",
            fill_source="position_sync",
            exchange_fill_id="okx-fill-101",
            credential_id=10,
            inst_id="BTC-USDT-SWAP",
            market_type="swap",
        )

    def run_native_protection():
        return fill_records_module.persist_strategy_fill(
            strategy_id=7,
            symbol="BTC/USDT",
            signal_type="close_long",
            filled=2.0,
            avg_price=110.0,
            exchange_config={"exchange_id": "okx", "credential_id": 10},
            market_type="swap",
            inst_id="BTC-USDT-SWAP",
            fill_source="private_websocket_native_protection",
            execution_event_id=101,
            exchange_fill_id="okx-fill-101",
            commission=0.2,
            commission_ccy="USDT",
            commission_quote=0.2,
        )

    order = (run_position_sync, run_native_protection) if position_sync_first else (run_native_protection, run_position_sync)
    order[0]()
    first_events = list(ledger.events)
    assert first_events[0] == ("lock", 7)
    assert first_events[1] == ("check_fill", 7, "okx-fill-101")

    ledger.events.clear()
    second_result = order[1]()
    assert ledger.events == [("lock", 7), ("check_fill", 7, "okx-fill-101")]
    assert second_result == ((None, None) if position_sync_first else 0)

    assert len(ledger.trades) == 1
    assert ledger.trades[0]["amount"] == pytest.approx(2.0)
    assert ledger.trades[0]["commission_quote"] == pytest.approx(0.2)
    assert ledger.trades[0]["profit"] == pytest.approx(20.0)
    assert ledger.positions[(7, "BTC/USDT", "long")]["size"] == pytest.approx(2.0)


def test_has_recorded_exchange_fill_scopes_account_instrument_and_fill_id(monkeypatch):
    queries = []

    @contextmanager
    def fake_db():
        cursor = SimpleNamespace(
            execute=lambda sql, params=(): queries.append((sql, params)),
            fetchone=lambda: (1,),
            close=lambda: None,
        )
        yield SimpleNamespace(cursor=lambda: cursor)

    monkeypatch.setattr(records_module, "get_db_connection", fake_db)
    assert records_module.has_recorded_exchange_fill(
        strategy_id=7,
        exchange_fill_id=" fill-101 ",
        credential_id=10,
        market_type="perp",
        symbol="BTC/USDT",
        inst_id="BTC-USDT-SWAP",
    ) is True

    sql, params = queries[-1]
    assert "strategy_id = %s" in sql
    assert "exchange_fill_id = %s" in sql
    assert "COALESCE(credential_id, 0) = %s" in sql
    assert "LOWER(COALESCE(NULLIF(market_type, ''), 'swap')) = ANY(%s)" in sql
    assert "UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) = ANY(%s)" in sql
    assert "(COALESCE(inst_id, '') = '' OR UPPER(inst_id) = UPPER(%s))" in sql
    assert params[0] == 7
    assert params[1] == "fill-101"
    assert params[2] == 10
    assert "swap" in params[3] and "perp" in params[3]
    assert "BTC/USDT" in params[4] and "BTCUSDT" in params[4] and "BTC-USDT" in params[4]
    assert params[5] == "BTC-USDT-SWAP"

    queries.clear()
    assert records_module.has_recorded_exchange_fill(strategy_id=7, exchange_fill_id="   ") is False
    assert queries == []


def _make_fake_local_runtime(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("app.workers.trading.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("app.services.strategy_runtime.scheduler.time.monotonic", lambda: clock[0])
    monkeypatch.setenv("STRATEGY_DISTRIBUTED_BAR_ENABLED", "false")
    monkeypatch.setenv("STRATEGY_RESTORE_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("STRATEGY_RESTORE_RETRY_BACKOFF_SEC", "5")

    service = SimpleNamespace(
        get_running_strategies_with_type=lambda: [{"id": 7}],
        get_strategy=lambda strategy_id: {"id": strategy_id, "status": "running"},
    )
    monkeypatch.setattr("app.services.strategy.StrategyService", lambda: service)

    auto_stop = Mock()
    monkeypatch.setattr("app.services.strategy_lifecycle.auto_stop_live_strategy", auto_stop)

    released = []

    class LocalExecutor:
        def __init__(self):
            self.lock = threading.Lock()
            self.running_strategies = {}
            self._last_started_handles = {}
            self._last_exit_reason = {}
            self.start_calls = 0

        def _discard_dead_runtimes(self):
            for sid, handle in list(self.running_strategies.items()):
                if not handle.is_alive():
                    self.running_strategies.pop(sid, None)

        def start_strategy(self, strategy_id):
            sid = int(strategy_id)
            self.start_calls += 1
            handle = ScheduledRuntimeHandle(
                strategy_id=sid,
                runtime=iter(()),
                stop_event=threading.Event(),
                wake=lambda _handle, _delay: None,
            )
            handle.start()
            self.running_strategies[sid] = handle
            self._last_started_handles[sid] = handle
            return True

        def wait_strategy_running(self, strategy_id, timeout=0):
            del timeout
            handle = self.running_strategies.get(int(strategy_id))
            return bool(handle and handle.is_ready()), ""

        def set_runtime_fencing_token(self, strategy_id, token):
            del strategy_id, token

        def clear_runtime_fencing_token(self, strategy_id):
            del strategy_id

    repository = SimpleNamespace(
        has_pending_stop=lambda _sid: False,
        has_active_strategy_lease=lambda _sid: False,
        acquire_strategy_lease=lambda **_kw: 1,
        release_strategy_lease=lambda **kw: released.append((kw["strategy_id"], kw["owner_id"])),
        runtime_request=lambda _sid: {"retry_after_seconds": 0, "startup_retry_at": 0},
    )
    executor = LocalExecutor()
    worker = TradingWorker(executor, repository)
    return worker, executor, clock, auto_stop, released


def test_deferred_start_replaces_timed_out_restore_without_losing_lease(monkeypatch):
    from app.services.strategy_command_repository import StrategyCommand

    worker, executor, clock, auto_stop, released = _make_fake_local_runtime(monkeypatch)
    worker.repository.defer_start = Mock()
    worker.repository.complete = Mock()
    command = StrategyCommand(8, 7, 1, "start", "processing", "start-7", {})
    worker._restore_if_due(force=True)
    old = executor.running_strategies[7]
    worker._execute(command)
    worker.repository.defer_start.assert_called_once()

    clock[0] += 10
    executor._last_exit_reason[7] = "Code execution timed out"
    old._mark_done()
    worker._renew_runtime_leases()
    worker._restore_if_due()
    worker._execute(command)
    replacement = executor.running_strategies[7]
    assert replacement is not old
    replacement._mark_ready()
    clock[0] += 2
    worker._execute(command)
    assert worker.repository.complete.call_args.kwargs["result"]["status"] == "running"
    clock[0] += 3
    worker._renew_runtime_leases()
    worker._restore_if_due()
    assert executor.runtime_guard(7)
    assert len(released) == 1
    assert worker._restore_failure_counts == {}
    assert not worker._pending_local_starts
    auto_stop.assert_not_called()


@pytest.mark.parametrize("new_epoch, peer_active", [(2, False), (1, True)])
def test_old_failure_cannot_stop_replacement(monkeypatch, new_epoch, peer_active):
    from app.services import strategy

    worker, executor, clock, auto_stop, _ = _make_fake_local_runtime(monkeypatch)
    worker.restore_max_attempts = 1
    worker.restore_desired_strategies()
    executor.running_strategies[7]._mark_done()
    worker._renew_runtime_leases()
    service = strategy.StrategyService()
    service.get_running_strategies_with_type = lambda: [{"id": 7, "desired_runtime_epoch": new_epoch}]
    service.get_strategy = lambda sid: {"id": sid, "status": "running", "desired_runtime_epoch": new_epoch}
    worker.repository.has_active_strategy_lease = lambda sid: peer_active
    clock[0] += 15
    worker.restore_desired_strategies()
    auto_stop.assert_not_called()
    assert worker._restore_failure_counts == {}
    assert executor.start_calls == (1 if peer_active else 2)


def test_local_worker_mode_bounds_async_discovery_timeout_retries_with_backoff(monkeypatch):
    worker, executor, clock, auto_stop, released = _make_fake_local_runtime(monkeypatch)
    timeout_msg = "Code execution timed out after 10 seconds; subprocess terminated"

    expected_backoffs = [5.0, 10.0, 20.0, 40.0]
    for attempt in range(1, 6):
        worker.restore_desired_strategies()
        assert executor.start_calls == attempt
        handle = executor.running_strategies[7]
        # Still starting: failure counter must not be cleared and no duplicate start runs.
        worker.restore_desired_strategies()
        assert executor.start_calls == attempt
        assert 7 in worker._pending_local_starts

        # Async startup exits with compile timeout before readiness.
        executor._last_exit_reason[7] = timeout_msg
        handle._mark_done()
        worker.restore_desired_strategies()

        if attempt < 5:
            auto_stop.assert_not_called()
            assert worker._restore_failure_counts == {7: attempt}
            assert len(released) == attempt
            backoff = expected_backoffs[attempt - 1]
            # Before backoff expires, retry must be suppressed.
            clock[0] += backoff - 1.0
            worker.restore_desired_strategies()
            assert executor.start_calls == attempt
            clock[0] += 1.0
        else:
            auto_stop.assert_called_once_with(
                7,
                f"Repeated exchange errors (5): {timeout_msg}",
                source="strategy_restore",
                expected_epoch=1,
            )
            assert worker._restore_failure_counts == {}
            assert worker._restore_retry_after == {}
            assert worker._pending_local_starts == {}
            assert executor.start_calls == 5


def test_local_worker_mode_resets_failure_counter_after_recovery(monkeypatch):
    worker, executor, clock, auto_stop, _released = _make_fake_local_runtime(monkeypatch)

    worker.restore_desired_strategies()
    first_handle = executor.running_strategies[7]
    executor._last_exit_reason[7] = "Code execution timed out after 10 seconds; subprocess terminated"
    first_handle._mark_done()
    worker.restore_desired_strategies()
    assert worker._restore_failure_counts == {7: 1}

    clock[0] += 5.0
    worker.restore_desired_strategies()
    second_handle = executor.running_strategies[7]
    assert executor.start_calls == 2
    assert 7 in worker._pending_local_starts

    second_handle._mark_ready()
    worker.restore_desired_strategies()

    assert worker._restore_failure_counts == {}
    assert worker._restore_retry_after == {}
    assert worker._pending_local_starts == {}
    auto_stop.assert_not_called()
    assert second_handle.is_ready() is True


def test_distributed_worker_mode_bounds_timeout_retries_and_resets_on_recovery(monkeypatch):
    from app.services.strategy import StrategyService
    from app.services.strategy_event_subscriptions import StrategyEventSubscriptionPlanner

    clock = [200.0]
    monkeypatch.setattr("app.workers.trading.time.monotonic", lambda: clock[0])
    monkeypatch.setenv("STRATEGY_DISTRIBUTED_BAR_ENABLED", "true")
    monkeypatch.setenv("STRATEGY_RESTORE_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("STRATEGY_RESTORE_RETRY_BACKOFF_SEC", "5")

    monkeypatch.setattr(StrategyService, "get_running_strategies_with_type", lambda _self: [{"id": 7}])
    monkeypatch.setattr(StrategyService, "get_strategy", lambda _self, sid: {"id": sid, "status": "running"})
    auto_stop = Mock()
    monkeypatch.setattr("app.services.strategy_lifecycle.auto_stop_live_strategy", auto_stop)

    timeout_err = StrategyV2ContractError("Code execution timed out after 10 seconds; subprocess terminated")
    repository = SimpleNamespace(
        has_pending_stop=lambda _sid: False,
        has_active_strategy_lease=lambda _sid: False,
        runtime_request=lambda _sid: {"retry_after_seconds": 0, "startup_retry_at": 0, "ready": False},
    )
    executor = SimpleNamespace(running_strategies={}, register_market_streams=lambda *_a: None)

    # Recovery after one timeout.
    stream = object()
    register_calls = [0]

    def recover_on_second(_self, _sid):
        register_calls[0] += 1
        if register_calls[0] == 1:
            raise timeout_err
        return {stream}

    monkeypatch.setattr(StrategyEventSubscriptionPlanner, "register", recover_on_second)
    worker = TradingWorker(executor, repository)
    worker._global_services_leader = True

    worker.restore_desired_strategies()
    assert worker._restore_failure_counts == {7: 1}
    clock[0] += 4.0
    worker.restore_desired_strategies()
    assert register_calls[0] == 1
    clock[0] += 1.0
    worker.restore_desired_strategies()
    assert register_calls[0] == 2
    assert worker._restore_failure_counts == {}
    assert worker._restore_retry_after == {}
    auto_stop.assert_not_called()

    # Persistent timeouts exhaust limit with exponential backoff.
    persistent_calls = [0]

    def always_timeout(_self, _sid):
        persistent_calls[0] += 1
        raise timeout_err

    monkeypatch.setattr(StrategyEventSubscriptionPlanner, "register", always_timeout)
    worker2 = TradingWorker(executor, repository)
    worker2._global_services_leader = True

    expected_backoffs = [5.0, 10.0, 20.0, 40.0]
    for attempt in range(1, 6):
        worker2.restore_desired_strategies()
        assert persistent_calls[0] == attempt
        if attempt < 5:
            auto_stop.assert_not_called()
            assert worker2._restore_failure_counts == {7: attempt}
            clock[0] += expected_backoffs[attempt - 1] - 1.0
            worker2.restore_desired_strategies()
            assert persistent_calls[0] == attempt
            clock[0] += 1.0
        else:
            auto_stop.assert_called_once_with(
                7,
                f"Repeated exchange errors (5): {timeout_err}",
                source="strategy_restore",
                expected_epoch=1,
            )
            assert worker2._restore_failure_counts == {}
            assert worker2._restore_retry_after == {}
