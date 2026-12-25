from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from decimal import Decimal
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pandas as pd
import pytest

from app.services.strategy_v2.contract import compile_strategy_v2, inspect_strategy_v2
from app.services.strategy_v2.sandbox import (
    IsolatedStrategyV2LiveSession,
    StrategySandboxError,
    StrategySandboxTerminatedError,
    run_strategy_backtest_isolated,
)


SOURCE = '''
"""Isolated process regression strategy."""

PERSIST_RUNTIME_STATE = True
GRID_TEMPLATE_VERSION = 7
CELL_LOWER = [90.0, 95.0]
CELL_UPPER = [95.0, 100.0]

def initialize(context):
    g.symbol = "Crypto:BTC/USDT@spot"
    g.emitted = False
    context.set_universe([g.symbol])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    if not g.emitted:
        order_target_percent(g.symbol, 0.5, reason="isolated_entry")
        g.emitted = True
'''


def _frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "open": [100.0, 101.0, 102.0],
            "high": [102.0, 103.0, 104.0],
            "low": [99.0, 100.0, 101.0],
            "close": [101.0, 102.0, 103.0],
            "volume": [10.0, 11.0, 12.0],
        },
        index=pd.date_range("2026-01-01", periods=3, freq="D", tz="UTC"),
    )


def test_manifest_inspection_does_not_load_user_handlers_in_parent():
    program = inspect_strategy_v2(SOURCE)

    assert program.handler("handle_data") is None
    assert program.has_handler("handle_data") is True
    assert program.namespace["GRID_TEMPLATE_VERSION"] == 7
    assert program.namespace["CELL_LOWER"] == [90.0, 95.0]


def test_legacy_compile_call_is_metadata_only_outside_runtime_worker(monkeypatch):
    monkeypatch.delenv("QD_STRATEGY_RUNTIME_WORKER", raising=False)

    program = compile_strategy_v2(SOURCE)

    assert program.handler("initialize") is None
    assert program.handler("handle_data") is None
    assert program.has_handler("handle_data") is True


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kernel sandbox requires Linux")
def test_live_callbacks_execute_through_isolated_process():
    frame = _frame()
    symbol = "Crypto:BTC/USDT@spot"
    session = IsolatedStrategyV2LiveSession(
        code=SOURCE,
        frames={symbol: frame.iloc[:2]},
        initial_capital=10_000.0,
        universe_members=[symbol],
    )
    try:
        session.synchronize_positions({
            symbol: {
                "amount": Decimal("1.25000000"),
                "side": "long",
                "avg_cost": Decimal("100.12500000"),
                "last_price": Decimal("101.50000000"),
            },
        })
        orders, logs, timestamp = session.process(
            {symbol: frame.iloc[:2]},
            universe_members=[symbol],
        )
        assert logs == []
        assert timestamp == frame.index[1]
        assert len(orders) == 1
        assert orders[0].kind == "target_percent"
        assert orders[0].reason == "isolated_entry"

        snapshot = session.session_snapshot()
        assert snapshot["strategyState"]["emitted"] is True

        from app.services.strategy_runtime.signal_lane import DetachedRisk

        snapshot["protection"]["specs"][symbol] = {"stop_loss_pct": .05}
        risk = DetachedRisk(snapshot, session.context.order_status_snapshot(), initial_capital=10_000.)
        risk.synchronize_positions({symbol: {"amount": 1.25, "side": "long", "avg_cost": 100.}})
        [exit_order] = risk.evaluate_protections({symbol: 91.})
        risk.merge(session)
        after = session.session_snapshot()
        assert after["strategyState"] == snapshot["strategyState"]
        assert after["exitReasons"][symbol] == "stop_loss"
        assert after["protection"]["exitPending"] == [symbol]
        assert exit_order.client_order_id in after["orderStatuses"]
        assert session.evaluate_protections({symbol: 90.}) == []

        orders, _logs, _timestamp = session.process(
            {symbol: frame},
            universe_members=[symbol],
        )
        assert orders == []
    finally:
        session.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kernel sandbox requires Linux")
def test_scheduled_live_callback_wakes_without_a_new_bar():
    source = '''
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@spot"])
    context.subscribe(frequency="1d")
    run_daily(rebalance, time="09:35")

def rebalance(context, data):
    order("Crypto:BTC/USDT@spot", 1, reason="scheduled_entry")
'''
    symbol = "Crypto:BTC/USDT@spot"
    frame = _frame().iloc[:2]
    session = IsolatedStrategyV2LiveSession(
        code=source,
        frames={symbol: frame},
        initial_capital=10_000.0,
        universe_members=[symbol],
        schedule_timezone="Asia/Shanghai",
    )
    try:
        first_orders, _, _ = session.process(
            {symbol: frame},
            schedule_time="2026-07-19 09:34:59+08:00",
            universe_members=[symbol],
        )
        assert first_orders == []
        assert session.has_due_schedule("2026-07-19 09:35:02+08:00") is True

        due_orders, _, timestamp = session.process(
            {symbol: frame},
            schedule_time="2026-07-19 09:35:02+08:00",
            universe_members=[symbol],
        )

        assert len(due_orders) == 1
        assert due_orders[0].reason == "scheduled_entry"
        assert due_orders[0].signal_time == pd.Timestamp("2026-07-19 09:35:00+08:00")
        assert timestamp == frame.index[-1]
        assert session.has_due_schedule("2026-07-19 09:35:03+08:00") is False
    finally:
        session.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kernel sandbox requires Linux")
def test_backtest_callbacks_execute_through_isolated_process(monkeypatch):
    from app.utils.strategy_runtime_forkserver import launcher

    monkeypatch.setattr(launcher, "spawn", lambda *args: pytest.fail("backtest used the live launcher"))
    frame = _frame()
    symbol = "Crypto:BTC/USDT@spot"

    result = run_strategy_backtest_isolated(
        code=SOURCE,
        frames={symbol: frame},
        frequency_frames=None,
        initial_capital=10_000.0,
        params=None,
        leverage_enabled=False,
        leverage=1.0,
        commission=0.0,
        slippage=0.0,
        default_universe_members=[symbol],
        timeout=60.0,
    )

    assert result["totalExecutions"] >= 1
    assert result["manifest"]["codeHash"] == inspect_strategy_v2(SOURCE).manifest.code_hash


PORTFOLIO_SOURCE = '''
import time

def initialize(context):
    g.symbols = ["USStock:S" + str(i) for i in range(96)]
    g.emitted = False
    context.set_universe(g.symbols)
    context.subscribe(frequency="1d")

def handle_data(context, data):
    if g.emitted:
        return
    time.sleep(6)
    for symbol in g.symbols:
        bars = get_history(20, "1d", "close", symbol)
        if len(bars) >= 20:
            order_target_percent(symbol, 0.005, reason="portfolio_entry")
    g.emitted = True
'''


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kernel sandbox requires Linux")
def test_multi_asset_live_request_can_exceed_legacy_five_second_limit(monkeypatch):
    monkeypatch.delenv("STRATEGY_RUNTIME_SANDBOX_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("STRATEGY_SCRIPT_CALLBACK_TIMEOUT_SEC", "5")
    frame = pd.DataFrame(
        {"open": 100., "high": 102., "low": 99., "close": 101., "volume": 10.},
        index=pd.date_range("2025-01-01", periods=500, freq="D", tz="UTC"),
    )
    frames = {f"USStock:S{i}": frame for i in range(96)}
    session = IsolatedStrategyV2LiveSession(
        code=PORTFOLIO_SOURCE, frames=frames, initial_capital=10_000,
    )
    try:
        assert session._timeout == 120
        started = time.monotonic()
        orders, _, _ = session.process(frames)
        assert time.monotonic() - started >= 6
        assert len(orders) == 96
        assert {order.symbol for order in orders} == set(frames)
        assert session.process(frames)[0] == []
        assert session._process._process.poll() is None
    finally:
        session.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kernel sandbox requires Linux")
def test_live_request_deadline_still_kills_child_and_preserves_cause():
    frames = {f"USStock:S{i}": _frame() for i in range(96)}
    session = IsolatedStrategyV2LiveSession(
        code=PORTFOLIO_SOURCE, frames=frames, initial_capital=10_000, timeout=1,
    )
    try:
        with pytest.raises(StrategySandboxTerminatedError, match="timed out after 1 seconds") as first:
            session.process(frames)
        assert session._process._process.poll() is not None
        with pytest.raises(StrategySandboxTerminatedError) as repeated:
            session.context.order_references()
        assert str(first.value) == str(repeated.value)
    finally:
        session.close()


@pytest.fixture
def live_launcher(monkeypatch):
    if not sys.platform.startswith("linux") or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        pytest.skip("Linux pidfd support required")
    from app.utils import strategy_runtime_forkserver

    launcher = strategy_runtime_forkserver._Launcher()
    monkeypatch.setattr(strategy_runtime_forkserver, "launcher", launcher)
    monkeypatch.setenv("QD_SANDBOX_TEST_SECRET", "parent-only")
    with closing(launcher):
        yield launcher


def _open_session(program):
    return IsolatedStrategyV2LiveSession(
        code=SOURCE, frames={"Crypto:BTC/USDT@spot": _frame()}, initial_capital=10_000, program=program,
    )


def test_concurrent_live_sandboxes_share_only_preloaded_modules(live_launcher):
    from app.utils.strategy_runtime_forkserver import ForkedProcess

    program = inspect_strategy_v2(SOURCE)
    frames = {"Crypto:BTC/USDT@spot": _frame()}
    with ExitStack() as stack:
        with ThreadPoolExecutor(max_workers=4) as pool:
            sessions = [stack.enter_context(closing(s)) for s in pool.map(_open_session, [program] * 4)]
        workers = [s._process._process for s in sessions]
        assert all(isinstance(worker, ForkedProcess) for worker in workers)
        assert len({worker.pid for worker in workers}) == 4
        server = Path("/proc", str(live_launcher.process.pid))
        assert b"QD_SANDBOX_TEST_SECRET" not in (server / "environ").read_bytes()
        assert len(list((server / "task").iterdir())) == 1
        directories = set()
        for worker in workers:
            proc = Path("/proc", str(worker.pid))
            status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
            assert int(status["PPid"]) == live_launcher.process.pid
            assert int(status["NoNewPrivs"]) == 1
            assert int(status["Seccomp"]) == 2
            assert not any(os.readlink(fd).startswith("socket:") for fd in (proc / "fd").iterdir())
            directories.add(os.readlink(proc / "cwd"))
        assert len(directories) == len(workers)
        for session in sessions:
            assert len(session.process(frames)[0]) == 1
            assert session.process(frames)[0] == []
        workers[0].kill()
        workers[0].wait(timeout=2)
        with pytest.raises(StrategySandboxTerminatedError):
            sessions[0].session_snapshot()
        assert all(s.session_snapshot()["strategyState"]["emitted"] for s in sessions[1:])
    assert all(worker.poll() is not None for worker in workers)
    assert all(stream.closed for worker in workers for stream in (worker.stdin, worker.stdout, worker.stderr))


def test_launcher_restart_does_not_interrupt_or_reuse_existing_session(live_launcher):
    program = inspect_strategy_v2(SOURCE)
    frames = {"Crypto:BTC/USDT@spot": _frame()}
    with closing(_open_session(program)) as first:
        assert len(first.process(frames)[0]) == 1
        original = live_launcher.process
        original.kill()
        original.wait(timeout=2)
        with closing(_open_session(program)) as second:
            assert live_launcher.process is not None and live_launcher.process is not original
            assert len(second.process(frames)[0]) == 1
            assert first.process(frames)[0] == []


def test_launcher_failure_stops_start_without_replaying_or_switching_processes(live_launcher, monkeypatch):
    program = inspect_strategy_v2(SOURCE)
    with monkeypatch.context() as patch:
        patch.delattr(os, "pidfd_open")
        patch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected exec"))
        with pytest.raises(StrategySandboxError, match="pidfd support"):
            _open_session(program)
    with closing(_open_session(program)) as session:
        assert live_launcher.process is not None
        assert len(session.process({"Crypto:BTC/USDT@spot": _frame()})[0]) == 1


def test_failed_forked_request_is_terminal_and_never_replayed(live_launcher, monkeypatch):
    with closing(_open_session(inspect_strategy_v2(SOURCE))) as session:
        worker = session._process._process
        assert live_launcher.process is not None
        monkeypatch.setattr(live_launcher, "spawn", lambda *args: pytest.fail("unexpected respawn"))
        monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: pytest.fail("unexpected exec"))
        with pytest.raises(StrategySandboxTerminatedError, match="not allowed"):
            session._request("invalid_operation")
        with pytest.raises(StrategySandboxTerminatedError, match="not allowed"):
            session.session_snapshot()
        assert worker.poll() is not None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="kernel sandbox requires Linux")
def test_backtest_worker_rejects_live_initialization(tmp_path):
    import json
    from app.services.strategy_v2 import sandbox

    worker = Path(sandbox.__file__).parents[2] / "utils" / "strategy_runtime_worker.py"
    process = sandbox._start_worker(worker, str(tmp_path), "run_backtest")
    with process:
        output, _ = process.communicate(b'{"op":"init_live"}\n', timeout=20)
    assert process.returncode != 0
    assert "initialization mode is not allowed" in json.loads(output)["error"]
