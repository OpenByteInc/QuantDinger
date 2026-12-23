"""Account snapshot routing must agree with equity asset-class ledgers."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.routes import strategy_position_ownership_routes as routes
from app.services import exchange_execution
from app.services.live_trading import account_positions, account_snapshot, position_ownership, records, strategy_position_sync


BROKERS = ["forthright", "tiger", "webull", "ibkr", "alpaca"]
CRYPTO_VENUES = ["binance", "okx", "bitget", "bybit", "gate", "htx"]


def setup_context(monkeypatch, exchange, market, symbol):
    def unexpected_ledger_sync(*args, **kwargs):
        pytest.fail("Fresh ownership reads must not replace the strategy fill ledger")

    monkeypatch.setattr(strategy_position_sync, "sync_strategy_positions_from_exchange", unexpected_ledger_sync)
    strategy = {"symbol": "universe:POOL:test" if market == "mixed" else symbol,
                "execution_mode": "live", "market_type": market,
                "trading_config": {"market_type": market}, "exchange_config": {"credential_id": 33}}
    monkeypatch.setattr(routes, "get_strategy_service", lambda: SimpleNamespace(
        get_strategy=lambda *args, **kw: strategy))
    monkeypatch.setattr(exchange_execution, "resolve_exchange_config", lambda *args, **kw: {
        "exchange_id": exchange, "credential_id": 33})
    monkeypatch.setattr(records, "strategy_allowed_symbols", lambda *args, **kw: {symbol})


@pytest.mark.parametrize("exchange", BROKERS)
@pytest.mark.parametrize("market,symbol,ledger_market", [
    ("mixed", "CPRT", "usstock"),
    ("USStock", "CPRT", "usstock"),
    ("spot", "CPRT", "spot"),
])
def test_broker_ownership_reads_spot_snapshot_and_asset_class_allocations(
    monkeypatch, exchange, market, symbol, ledger_market,
):
    exercise_ownership(monkeypatch, exchange, market, symbol, ledger_market, "spot")


@pytest.mark.parametrize("exchange", ["forthright", "tiger"])
@pytest.mark.parametrize("market", ["HKStock", "mixed"])
def test_hk_ownership_snapshot(monkeypatch, exchange, market):
    exercise_ownership(monkeypatch, exchange, market, "01658.HK", "hkstock", "spot")


@pytest.mark.parametrize("exchange", CRYPTO_VENUES)
@pytest.mark.parametrize("market,ledger_market", [("spot", "spot"), ("perpetual", "swap")])
def test_crypto_ownership_keeps_spot_and_derivatives_separate(monkeypatch, exchange, market, ledger_market):
    exercise_ownership(monkeypatch, exchange, market, "BTC/USDT", ledger_market, ledger_market)


def exercise_ownership(monkeypatch, exchange, market, symbol, ledger_market, bucket):
    setup_context(monkeypatch, exchange, market, symbol)
    other_bucket = "swap" if bucket == "spot" else "spot"
    leg = {"symbol": symbol, "side": "long", "size": 60, "entry_price": 28,
           "mark_price": 29, "market_type": bucket}
    snapshot = {f"{bucket}_positions": [leg, dict(leg, symbol="UNRELATED", size=100)],
                f"{other_bucket}_positions": [dict(leg, size=999)], "open_orders": []}

    def fetch(**kwargs):
        assert kwargs == {"user_id": 7, "credential_id": 33}
        return snapshot

    monkeypatch.setattr(account_snapshot, "fetch_account_snapshot", fetch)
    db = MagicMock()
    db.__enter__.return_value = db
    cur = db.cursor.return_value

    def query(sql, params):
        assert "s.user_id = %s" in sql and "p.credential_id = %s" in sql
        assert params[0] == 7 and params[2] == 33
        assert other_bucket not in params[1]
        cur.fetchall.return_value = ([{"symbol": symbol, "side": "long", "size": 52.0276,
                                       "strategy_id": 1373}] if ledger_market in params[1] else [])

    cur.execute.side_effect = query
    monkeypatch.setattr(account_positions, "get_db_connection", lambda: db)
    persist = MagicMock()
    refresh = MagicMock()
    monkeypatch.setattr(account_positions, "sync_account_positions", persist)
    monkeypatch.setattr(position_ownership, "refresh_recorded_ownership_states", refresh)

    def reservations(**kwargs):
        assert kwargs == {"user_id": 7, "credential_id": 33, "market_type": bucket}
        return []

    monkeypatch.setattr(position_ownership, "list_reservations", reservations)
    rows, context = routes._load_ownership_rows(1373, 7, fresh=True)
    assert context["market_type"] == bucket
    assert len(rows) == 1
    assert rows[0]["symbol"] == symbol
    assert rows[0]["account_qty"] == 60
    assert rows[0]["strategy_qty"] == pytest.approx(52.0276)
    assert rows[0]["reference_price"] == 29
    assert persist.call_args.kwargs["market_type"] == bucket
    assert persist.call_args.kwargs["credential_id"] == 33
    # L1 stores the whole account; only the strategy's display is filtered.
    assert len(persist.call_args.kwargs["legs"]) == 2
    assert refresh.call_args.kwargs["market_type"] == bucket


@pytest.mark.parametrize("snapshot", [
    {"spot_positions": [], "error": "unavailable"},
    {"spot_positions": [], "partial": True},
    {"spot_positions": [], "warnings": ["orders failed"]},
    {"swap_positions": []},
    {"spot_positions": None},
    {"spot_positions": [{}]},
    {"spot_positions": [{"symbol": "CPRT", "size": None}]},
    {"spot_positions": [{"symbol": "CPRT", "size": 10, "market_type": "swap"}]},
    {"spot_positions": [{"symbol": "CPRT", "size": float("nan")}]},
    {"spot_positions": [{"symbol": "CPRT", "size": "bad"}]},
    {"spot_positions": [{"symbol": "CPRT", "size": -10}]},
    {"spot_positions": [{"symbol": "CPRT", "size": 10, "mark_price": float("inf")}]},
])
def test_incomplete_snapshot_cannot_replace_account_mirror(monkeypatch, snapshot):
    setup_context(monkeypatch, "forthright", "mixed", "CPRT")
    monkeypatch.setattr(account_snapshot, "fetch_account_snapshot", lambda **kw: snapshot)
    persist = MagicMock()
    monkeypatch.setattr(account_positions, "sync_account_positions", persist)
    with pytest.raises(ValueError, match="snapshotUnavailable"):
        routes._load_ownership_rows(1373, 7, fresh=True)
    persist.assert_not_called()


def test_confirmed_empty_account_still_displays_strategy_allocation_shortfall(monkeypatch):
    setup_context(monkeypatch, "forthright", "mixed", "CPRT")
    monkeypatch.setattr(account_snapshot, "fetch_account_snapshot", lambda **kw: {
        "spot_positions": [], "swap_positions": [], "open_orders": []})
    monkeypatch.setattr(account_positions, "list_strategy_allocations_for_account", lambda **kw: [
        {"symbol": "CPRT", "side": "long", "size": 52.0276, "strategy_id": 1373}])
    monkeypatch.setattr(position_ownership, "list_reservations", lambda **kw: [])
    monkeypatch.setattr(position_ownership, "refresh_recorded_ownership_states", lambda **kw: None)
    persist = MagicMock()
    monkeypatch.setattr(account_positions, "sync_account_positions", persist)
    rows, _ = routes._load_ownership_rows(1373, 7, fresh=True)
    assert len(rows) == 1
    assert rows[0]["account_qty"] == 0
    assert rows[0]["strategy_qty"] == pytest.approx(52.0276)
    assert rows[0]["status"] == "drift_blocked"
    assert persist.call_args.kwargs["legs"] == []


@pytest.mark.parametrize("exchange,market", [
    ("forthright", "Futures"), ("ibkr", "swap"), ("binance", "mixed"), ("okx", "HKStock"),
])
def test_unsupported_market_is_not_silently_an_empty_derivative_snapshot(monkeypatch, exchange, market):
    setup_context(monkeypatch, exchange, market, "CPRT")
    fetch = MagicMock()
    monkeypatch.setattr(account_snapshot, "fetch_account_snapshot", fetch)
    with pytest.raises(ValueError, match="snapshotUnavailable"):
        routes._load_ownership_rows(1373, 7, fresh=True)
    fetch.assert_not_called()


def test_missing_credential_cannot_read_other_accounts(monkeypatch):
    setup_context(monkeypatch, "forthright", "mixed", "CPRT")
    monkeypatch.setattr(routes, "get_strategy_service", lambda: SimpleNamespace(
        get_strategy=lambda *args, **kw: {"market_type": "mixed"}))
    monkeypatch.setattr(exchange_execution, "resolve_exchange_config", lambda *args, **kw: {
        "exchange_id": "forthright"})
    with pytest.raises(ValueError, match="snapshotUnavailable"):
        routes._load_ownership_rows(1373, 7, fresh=False)


@pytest.mark.parametrize("exchange,family", [("gate", "stock"), ("bitget", "reality")])
def test_independent_product_wallet_cannot_be_replaced_by_generic_crypto_snapshot(monkeypatch, exchange, family):
    setup_context(monkeypatch, exchange, "spot", "AAPL/USDT")
    monkeypatch.setattr(routes, "get_strategy_service", lambda: SimpleNamespace(
        get_strategy=lambda *args, **kw: {
            "market_type": "spot", "exchange_config": {"credential_id": 33},
            "trading_config": {"instrument_products": [{"api_family": family}]},
        }))
    fetch = MagicMock()
    monkeypatch.setattr(account_snapshot, "fetch_account_snapshot", fetch)
    with pytest.raises(ValueError, match="snapshotUnavailable"):
        routes._load_ownership_rows(1373, 7, fresh=True)
    fetch.assert_not_called()


@pytest.mark.parametrize("exchange", CRYPTO_VENUES)
def test_non_usdt_wallet_pair_is_not_treated_as_zero_inventory(monkeypatch, exchange):
    setup_context(monkeypatch, exchange, "spot", "BTC/USDC")
    with pytest.raises(ValueError, match="snapshotUnavailable"):
        routes._load_ownership_rows(1373, 7, fresh=True)


@pytest.mark.parametrize("exchange", ["forthright", "tiger", "webull", "ibkr"])
def test_equity_adapter_retains_current_price_without_inventing_missing_quotes(monkeypatch, exchange):
    client = SimpleNamespace(is_futures=False, get_positions=lambda **kw: [
        {"symbol": "CPRT", "quantity": 52.0276, "avg_entry_price": 28.63903, "current_price": 27.8},
        {"symbol": "INTC", "quantity": -10, "avg_entry_price": 60, "current_price": float("nan")},
    ], get_orders=lambda **kw: [], get_open_orders=lambda **kw: [])
    monkeypatch.setattr(account_snapshot, "create_client", lambda *args, **kw: client)
    errors = []
    swaps, spots, orders = account_snapshot._fetch_equity_broker_snapshot({"exchange_id": exchange}, errors)
    assert not errors and not swaps and not orders
    assert spots[0]["mark_price"] == 27.8
    assert spots[0]["size"] == 52.0276
    assert spots[1]["side"] == "short" and spots[1]["mark_price"] == 0
