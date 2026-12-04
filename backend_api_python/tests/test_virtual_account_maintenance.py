"""Regression tests for virtual-account mark-to-market, liquidation and funding."""

import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import virtual_trading
from app.services.virtual_trading import (
    DEFAULT_MAINTENANCE_MARGIN_RATE,
    _funding_boundary_crossed,
    _funding_history,
    _maintenance_margin_rate,
    _position_cycle_start_from_trades,
    _settlement_price,
    accrue_virtual_funding,
    execute_virtual_signal_order,
    liquidate_virtual_positions,
    mark_virtual_positions,
)


def _dt(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M")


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


def test_position_cycle_start_survives_partial_reduction():
    """A reduce that leaves size open must not reset the funding clock.

    The previous query treated reduce_* as a cycle end, so the following entry
    lookup came back empty and the accrual fell back to the strategy creation
    time, back-charging months of funding at today's position size.
    """
    opened = _dt("2026-11-01 00:00")
    rows = [
        {"created_at": opened, "type": "open_long", "amount": 2},
        {"created_at": _dt("2026-11-15 00:00"), "type": "reduce_long", "amount": 0.5},
    ]
    assert _position_cycle_start_from_trades(rows) == opened

    reopened = _dt("2026-11-20 00:00")
    rows += [
        {"created_at": _dt("2026-11-19 00:00"), "type": "close_long", "amount": 1.5},
        {"created_at": reopened, "type": "open_long", "amount": 1},
    ]
    assert _position_cycle_start_from_trades(rows) == reopened

    # An open position with exits but no replayable entry is inconsistent.
    assert _position_cycle_start_from_trades(
        [{"created_at": opened, "type": "close_long", "amount": 1}]
    ) is None

    # A close+reopen inside the replay window must still find the new entry,
    # even though the position was already open when the window began.
    window = _dt("2026-11-27 00:00")
    reopened_inside = _dt("2026-11-29 00:00")
    assert _position_cycle_start_from_trades(
        [
            {"created_at": _dt("2026-11-28 00:00"), "type": "close_long", "amount": 1.0},
            {"created_at": reopened_inside, "type": "open_long", "amount": 0.5},
        ],
        initial_size=1.0,
        initial_start=window,
    ) == reopened_inside


def test_funding_boundary_uses_clock_settlements_not_holding_duration():
    """Settlements fire at 00/08/16 UTC, not every 8 hours of holding time."""
    # 07:59 -> 08:30 crosses the 08:00 settlement even though only 31 minutes passed.
    assert _funding_boundary_crossed(_dt("2026-12-04 07:59"), _dt("2026-12-04 08:30"))
    # 08:01 -> 15:59 stays inside the same settlement window.
    assert not _funding_boundary_crossed(_dt("2026-12-04 08:01"), _dt("2026-12-04 15:59"))
    # A full 8 hours of holding that lands exactly on the next boundary still settles.
    assert _funding_boundary_crossed(_dt("2026-12-04 08:00"), _dt("2026-12-04 16:00"))


class _FundingCursor:
    def __init__(self, state):
        self.state = state
        self.rowcount = 0
        self.kind = "other"

    def execute(self, query, params=()):
        q = " ".join(str(query).split())
        self.state["queries"].append((q, params))
        self.rowcount = 0
        if "FROM qd_strategies_trading" in q:
            self.kind = "strategy"
        elif q.startswith("SELECT id, user_id, symbol, symbol_canonical, side, size"):
            self.kind = "positions"
        elif "SELECT initial_cash, realized_pnl FROM qd_strategy_virtual_accounts" in q:
            self.kind = "account"
        elif "AS net_size" in q:
            self.kind = "carried"
        elif "SELECT created_at, type, amount" in q:
            self.kind = "trades"
            self.window_start = params[-1] if "created_at >= %s" in q else None
        elif "SELECT MAX(occurred_at) AS since" in q:
            self.kind = "funding_since"
        elif "pg_advisory_xact_lock" in q:
            self.kind = "lock"
        elif q.startswith("SELECT 1"):
            self.kind = "dedupe"
        elif "INSERT INTO qd_strategy_funding_fees" in q:
            self.kind = "insert"
            self.rowcount = 1
        elif "UPDATE qd_strategy_virtual_accounts" in q:
            self.kind = "account_update"
        else:
            self.kind = "other"

    def fetchone(self):
        if self.kind == "strategy":
            return {
                "id": 42,
                "user_id": 7,
                "initial_capital": 1000,
                "leverage": 5,
                "execution_mode": "signal",
                "market_type": "swap",
                "symbol": "BTC/USDT",
                "created_at": self.state["moment"] - timedelta(days=90),
                "trading_config": {"market_type": "swap"},
            }
        if self.kind == "account":
            return {"initial_cash": 1000, "realized_pnl": 0}
        if self.kind == "carried":
            return {"net_size": self.state.get("carried", 0.0)}
        if self.kind == "funding_since":
            return {"since": self.state.get("funding_since")}
        if self.kind == "dedupe":
            return self.state.get("dedupe_row")
        return {}

    def fetchall(self):
        if self.kind == "positions":
            return list(self.state["positions"])
        if self.kind == "trades":
            window_start = getattr(self, "window_start", None)
            if window_start is None:
                return list(self.state["trades"])
            return [row for row in self.state["trades"] if row["created_at"] >= window_start]
        return []

    def close(self):
        return None


class _FundingConnection:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def cursor(self):
        return _FundingCursor(self.state)

    def commit(self):
        return None


class _LiquidationCursor:
    def __init__(self, state):
        self.state = state
        self.rowcount = 0
        self.kind = "other"

    def execute(self, query, params=()):
        q = " ".join(str(query).split())
        self.state["queries"].append((q, params))
        self.rowcount = 0
        if "FROM qd_strategy_virtual_accounts" in q:
            self.kind = "account"
        elif "FROM qd_strategies_trading" in q:
            self.kind = "strategy"
        elif q.startswith("SELECT id, symbol, symbol_canonical, side, size"):
            self.kind = "positions"
        elif q.startswith("SELECT id, pending_order_id, order_intent_id"):
            self.kind = "open_orders"
        elif "SELECT -nextval" in q:
            self.kind = "synthetic"
        elif "INSERT INTO qd_strategy_virtual_orders" in q:
            self.kind = "order_insert"
        elif "INSERT INTO qd_strategy_virtual_trades" in q:
            self.kind = "trade_insert"
        elif "DELETE FROM qd_strategy_virtual_positions" in q:
            # The real ledger deletes the position row; make the fake stateful
            # so a repeated liquidation sees nothing left to close.
            self.state["positions"] = []
            self.kind = "delete_position"
        elif "UPDATE qd_strategy_virtual_accounts" in q:
            self.kind = "account_update"
        else:
            self.kind = "other"

    def fetchone(self):
        if self.kind == "account":
            return {
                "strategy_id": 9,
                "user_id": 7,
                "initial_cash": 1000.0,
                "cash_balance": 1000.0,
                "realized_pnl": 0.0,
                "total_commission": 0.0,
            }
        if self.kind == "strategy":
            return {
                "id": 9,
                "user_id": 7,
                "initial_capital": 1000.0,
                "leverage": 100,
                "execution_mode": "signal",
                "market_type": "swap",
                "symbol": "BTC/USDT",
                "created_at": _dt("2026-01-01 00:00"),
                "trading_config": {"leverage": 100, "market_type": "swap"},
            }
        if self.kind == "synthetic":
            return {"synthetic_id": -11}
        if self.kind in {"order_insert", "trade_insert"}:
            return {"id": 501}
        return {}

    def fetchall(self):
        if self.kind == "positions":
            return list(self.state.get("positions") or [])
        if self.kind == "open_orders":
            return [{"id": 91, "pending_order_id": 77, "order_intent_id": 88}]
        return []

    def close(self):
        return None


class _LiquidationConnection:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def cursor(self):
        return _LiquidationCursor(self.state)

    def commit(self):
        return None


def test_accrue_caps_first_backfill_and_replays_cycle_start(monkeypatch):
    """First accrual starts at the cycle start, capped to a short window."""
    moment = _dt("2026-12-04 12:00")
    opened = moment - timedelta(days=30)
    reduce_at = moment - timedelta(days=10)
    state = {
        "moment": moment,
        "queries": [],
        "positions": [{
            "id": 1,
            "user_id": 7,
            "symbol": "BTC/USDT",
            "symbol_canonical": "BTC/USDT",
            "side": "long",
            "size": 1.0,
            "entry_price": 100.0,
            "current_price": 100.0,
            "strategy_run_id": 1,
        }],
        "trades": [
            {"created_at": opened, "type": "open_long", "amount": 1.0},
            {"created_at": reduce_at, "type": "reduce_long", "amount": 0.25},
        ],
        "funding_since": None,
        # Net size carried into the 7-day replay window: the 30-day-old open
        # was reduced by 0.25 ten days ago, leaving 0.75 before the window.
        "carried": 0.75,
        "dedupe_row": None,
    }
    funding_calls = []

    def fake_funding_history(symbol, start_ms, end_ms):
        funding_calls.append((symbol, start_ms, end_ms))
        settle_ms = end_ms - 60_000
        return "binance", [(settle_ms, 0.0001)]

    monkeypatch.setattr(virtual_trading, "get_db_connection", lambda: _FundingConnection(state))
    monkeypatch.setattr(virtual_trading, "_funding_history", fake_funding_history)
    monkeypatch.setattr(virtual_trading, "_close_map", lambda *args: {})
    monkeypatch.setattr(virtual_trading, "_funding_sync_last", {})

    accrue_virtual_funding(42, now=moment)

    assert len(funding_calls) == 1
    start_ms = funding_calls[0][1]
    expected_ms = int(
        (moment - timedelta(days=7)).replace(tzinfo=timezone.utc).timestamp() * 1000
    )
    # The 30-day-old position is capped to the 7-day first-accrual window, not
    # the strategy creation time (90 days back) and not the reduce timestamp.
    assert abs(start_ms - expected_ms) < 1000

    dedupe = [(q, p) for q, p in state["queries"] if q.startswith("SELECT 1")]
    assert dedupe and "raw_json->>'side'" in dedupe[0][0]
    assert dedupe[0][1][3] == "long"

    inserts = [p for q, p in state["queries"] if "INSERT INTO qd_strategy_funding_fees" in q]
    assert len(inserts) == 1
    assert inserts[0][4].endswith(":long")


def test_accrue_records_both_sides_for_same_symbol(monkeypatch):
    """Hedged long+short positions must each get their own settlement row."""
    moment = _dt("2026-12-04 12:00")
    opened = moment - timedelta(days=1)
    state = {
        "moment": moment,
        "queries": [],
        "positions": [
            {"id": 1, "user_id": 7, "symbol": "BTC/USDT", "symbol_canonical": "BTC/USDT",
             "side": "long", "size": 1.0, "entry_price": 100.0, "current_price": 100.0,
             "strategy_run_id": 1},
            {"id": 2, "user_id": 7, "symbol": "BTC/USDT", "symbol_canonical": "BTC/USDT",
             "side": "short", "size": 1.0, "entry_price": 100.0, "current_price": 100.0,
             "strategy_run_id": 1},
        ],
        "trades": [{"created_at": opened, "type": "open_long", "amount": 1.0}],
        "funding_since": None,
        "dedupe_row": None,
    }

    monkeypatch.setattr(virtual_trading, "get_db_connection", lambda: _FundingConnection(state))
    monkeypatch.setattr(
        virtual_trading,
        "_funding_history",
        lambda symbol, start_ms, end_ms: ("binance", [(end_ms - 60_000, 0.0001)]),
    )
    monkeypatch.setattr(virtual_trading, "_close_map", lambda *args: {})
    monkeypatch.setattr(virtual_trading, "_funding_sync_last", {})

    accrue_virtual_funding(42, now=moment)

    dedupe_sides = [p[3] for q, p in state["queries"] if q.startswith("SELECT 1")]
    assert dedupe_sides == ["long", "short"]
    external_ids = [p[4] for q, p in state["queries"] if "INSERT INTO qd_strategy_funding_fees" in q]
    assert len(external_ids) == 2
    assert {external_id.rsplit(":", 1)[-1] for external_id in external_ids} == {"long", "short"}


def test_liquidation_cancels_full_order_chain_and_books_bad_debt(monkeypatch):
    """Liquidation must terminalize pending_orders/intents and keep the ledger reconcilable."""
    state = {
        "queries": [],
        "positions": [{
            "id": 1,
            "symbol": "BTC/USDT",
            "symbol_canonical": "BTC/USDT",
            "side": "long",
            "size": 1000.0,
            "entry_price": 100.0,
            "current_price": 100.0,
            "market_type": "swap",
            "strategy_run_id": 1,
        }],
    }
    monkeypatch.setattr(
        virtual_trading, "get_db_connection", lambda: _LiquidationConnection(state)
    )
    monkeypatch.setitem(
        sys.modules,
        "app.utils.strategy_runtime_logs",
        SimpleNamespace(append_strategy_log=lambda *args, **kwargs: None),
    )

    closed = liquidate_virtual_positions(9, {"Crypto:BTC/USDT@binance:swap": 99})
    # A repeated sweep must be a no-op: the position row is gone.
    assert liquidate_virtual_positions(9, {"Crypto:BTC/USDT@binance:swap": 99}) == 0

    assert closed == 1
    updates = [(q, p) for q, p in state["queries"]]
    assert any(
        "UPDATE pending_orders" in q and p == (77,) for q, p in updates
    ), "pending order must be cancelled with the position"
    assert any(
        "UPDATE strategy_order_intents" in q and p == (88,) for q, p in updates
    ), "order intent must be cancelled with the position"
    assert any(
        "UPDATE qd_strategy_virtual_orders" in q and "reason = 'liquidation'" in q
        for q, p in updates
    )

    bad_debt_rows = [
        p for q, p in updates if "INSERT INTO qd_strategy_virtual_trades" in q and "'bad_debt'" in q
    ]
    assert len(bad_debt_rows) == 1
    assert bad_debt_rows[0][4] == pytest.approx(49.5)

    account_updates = [p for q, p in updates if "UPDATE qd_strategy_virtual_accounts" in q]
    assert account_updates[-1][1] == pytest.approx(-1000.0)


class _EntryGuardCursor:
    def __init__(self):
        self.kind = "other"
        self.rowcount = 0

    def execute(self, query, params=()):
        q = " ".join(str(query).split())
        self.kind = "other"
        if "FROM qd_strategies_trading" in q:
            self.kind = "strategy"
        elif "FROM qd_strategy_virtual_orders" in q:
            self.kind = "existing"
        elif "SELECT * FROM qd_strategy_virtual_accounts" in q:
            self.kind = "account"
        elif "COALESCE(SUM(unrealized_pnl)" in q:
            self.kind = "unrealized"

    def fetchone(self):
        if self.kind == "strategy":
            return {
                "id": 3,
                "user_id": 7,
                "execution_mode": "signal",
                "initial_capital": 100.0,
                "exchange_config": {},
                "trading_config": {},
                "market_type": "swap",
                "leverage": 10,
                "market_category": "",
            }
        if self.kind == "existing":
            return {}
        if self.kind == "account":
            # Liquidated account: realized PnL already consumed the capital.
            return {
                "initial_cash": 100.0,
                "cash_balance": 0.0,
                "realized_pnl": -100.0,
                "total_commission": 0.0,
            }
        if self.kind == "unrealized":
            return {"unrealized": 0.0}
        return {}

    def fetchall(self):
        return []

    def close(self):
        return None


class _EntryGuardConnection:
    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def cursor(self):
        return _EntryGuardCursor()

    def commit(self):
        return None


def test_entry_guard_rejects_new_order_when_equity_is_not_positive(monkeypatch):
    """After liquidation the account must not open a new position again."""
    monkeypatch.setattr(virtual_trading, "get_db_connection", _EntryGuardConnection)
    monkeypatch.setattr(virtual_trading, "is_equity_market_open", lambda market: True)

    order_row = {
        "id": 501,
        "user_id": 7,
        "strategy_id": 3,
        "strategy_run_id": 4,
        "execution_mode": "signal",
        "symbol": "Crypto:BTC/USDT@binance:swap",
        "signal_type": "open_long",
        "amount": 1,
        "price": 100,
        "order_type": "market",
    }
    payload = dict(order_row, execution_mode="signal")

    with pytest.raises(ValueError, match="virtualTrading.insufficientMargin"):
        execute_virtual_signal_order(order_row, payload)
