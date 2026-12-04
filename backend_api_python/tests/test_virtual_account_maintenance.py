"""Regression tests for virtual-account mark-to-market, liquidation and funding."""

from contextlib import contextmanager

import pytest

from app.services import virtual_trading
from app.services.virtual_trading import (
    DEFAULT_MAINTENANCE_MARGIN_RATE,
    _funding_history,
    _maintenance_margin_rate,
    _settlement_price,
    mark_virtual_positions,
)


def test_mark_ignores_restarted_run_scope(monkeypatch):
    """Positions opened under an older run id must keep being marked.

    The strategy runtime restarts with a fresh run id; filtering the mark by
    `strategy_run_id` froze every open position until the position was closed
    (strategies 71/72 on the Raspberry Pi stayed frozen for 28/3 days).
    """
    queries = []

    class Cursor:
        rowcount = 0

        def execute(self, query, params=()):
            queries.append((query, params))
            self.rowcount = 0

        def fetchall(self):
            return []

        def close(self):
            return None

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            return None

    @contextmanager
    def connection():
        yield Connection()

    monkeypatch.setattr(virtual_trading, "get_db_connection", connection)

    mark_virtual_positions(9, {"Crypto:BTC/USDT@binance:swap": 90}, strategy_run_id=12345)

    select_queries = [q for q, _ in queries if "FROM qd_strategy_virtual_positions" in q]
    assert select_queries, "mark must read the strategy's positions"
    assert "strategy_run_id" not in select_queries[0]
    assert "WHERE strategy_id = %s" in select_queries[0]


def test_maintenance_margin_rate_defaults_and_caps_below_initial_margin():
    leverage_100 = {"leverage": 100, "trading_config": {"leverage": 100}}
    assert _maintenance_margin_rate(leverage_100) == pytest.approx(
        DEFAULT_MAINTENANCE_MARGIN_RATE
    )

    configured = {
        "leverage": 100,
        "trading_config": {"leverage": 100, "maintenance_margin_rate": 0.002},
    }
    assert _maintenance_margin_rate(configured) == pytest.approx(0.002)

    # A liquidation line above the initial margin would fire on open.
    extreme = {
        "leverage": 1000,
        "trading_config": {"leverage": 1000, "maintenance_margin_rate": 0.005},
    }
    assert _maintenance_margin_rate(extreme) == pytest.approx(0.5 / 1000)


def test_settlement_price_uses_same_hour_close_then_previous_hour():
    hour_ms = 60 * 60 * 1000
    closes = {10 * hour_ms: 100.0, 11 * hour_ms: 110.0}

    assert _settlement_price(closes, 11 * hour_ms, fallback=1.0) == pytest.approx(110.0)
    assert _settlement_price(closes, 11 * hour_ms + 60_000, fallback=1.0) == pytest.approx(110.0)
    assert _settlement_price(closes, 12 * hour_ms, fallback=1.0) == pytest.approx(110.0)


def test_sync_virtual_accounts_handles_empty_ledger(monkeypatch):
    class Cursor:
        def execute(self, query, params=()):
            return None

        def fetchall(self):
            return []

        def close(self):
            return None

    class Connection:
        def cursor(self):
            return Cursor()

        def commit(self):
            return None

    @contextmanager
    def connection():
        yield Connection()

    monkeypatch.setattr(virtual_trading, "get_db_connection", connection)
    monkeypatch.setattr(virtual_trading, "_virtual_account_sync_last", 0.0)

    assert virtual_trading.sync_virtual_accounts() == {
        "strategies": 0,
        "marked": 0,
        "liquidated": 0,
    }


def test_funding_history_falls_back_to_gate(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("binance unreachable")

    monkeypatch.setattr(virtual_trading, "_binance_funding_history", boom)
    monkeypatch.setattr(
        virtual_trading,
        "_gate_funding_history",
        lambda contract, start, end: [(1_700_000_000_000, 0.0001)],
    )

    source, rows = _funding_history("BTC/USDT", 1_699_000_000_000, 1_701_000_000_000)

    assert source == "gate"
    assert rows == [(1_700_000_000_000, 0.0001)]
