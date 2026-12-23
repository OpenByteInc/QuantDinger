"""Exercise ownership lookup and sizing together, without broker submissions."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.services.live_trading import account_positions, alpaca_ownership
from app.services.openapi_brokers.forthright import ForthrightClient


@pytest.mark.parametrize("exchange,market,symbol,quantity", [
    ("forthright", "HKStock", "06808.HK", 7500),
    ("forthright", "USStock", "INTC", 0.0706),
    ("tiger", "hkstock", "06808.HK", 7500),
    ("webull", "usstock", "INTC", 10),
    ("ibkr", "usstock", "INTC", 10),
    ("alpaca", "usstock", "INTC", 10),
    ("forthright", "spot", "06808.HK", 7500),
])
def test_broker_exit_sees_asset_class_fill_ledger(monkeypatch, exchange, market, symbol, quantity):
    db = MagicMock()
    db.__enter__.return_value = db
    cur = db.cursor.return_value

    def query(sql, params):
        assert "s.user_id = %s" in sql and "p.credential_id = %s" in sql
        assert params[0] == 7 and params[2] == 33
        rows = [
            {"strategy_id": 1376, "side": "long", "size": quantity, "symbol": symbol},
            {"strategy_id": 2, "side": "long", "size": quantity, "symbol": symbol},
        ]
        cur.fetchall.return_value = rows if market.lower() in params[1] else []

    cur.execute.side_effect = query
    monkeypatch.setattr(account_positions, "get_db_connection", lambda: db)
    monkeypatch.setattr(alpaca_ownership, "ensure_alpaca_settled", lambda **kw: None)
    monkeypatch.setattr(alpaca_ownership, "evaluate_and_record_ownership", lambda **kw: SimpleNamespace(allowed=True))
    client = object.__new__(ForthrightClient)
    client.is_futures = False
    monkeypatch.setattr(client, "get_instrument_rules", lambda *a: {"lot_size": 500})
    monkeypatch.setattr(client, "get_positions", lambda **kw: [
        {"symbol": symbol, "quantity": quantity * 3, "salable_qty": quantity * 3},
    ])
    monkeypatch.setattr(client, "get_orders", lambda **kw: [])

    result = alpaca_ownership.guarded_alpaca_quantity(
        client=client, strategy_id=1376, user_id=7, credential_id=33,
        symbol=symbol, signal_type="close_long", amount=quantity * 3,
        order_id=270645, exchange_id=exchange,
    )
    assert result == pytest.approx(quantity)


@pytest.mark.parametrize("exchange,market,expected", [
    ("forthright", "swap", ["swap"]),
    ("forthright", "futures", ["swap"]),
    ("binance", "spot", ["spot"]),
    ("alpaca", "spot", ["spot", "usstock", "crypto"]),
])
def test_equity_aliases_do_not_mix_other_execution_markets(monkeypatch, exchange, market, expected):
    db = MagicMock()
    db.__enter__.return_value = db
    db.cursor.return_value.fetchall.return_value = []
    monkeypatch.setattr(account_positions, "get_db_connection", lambda: db)
    account_positions.list_strategy_allocations_for_account(
        user_id=7, credential_id=33, market_type=market, exchange_id=exchange,
    )
    assert db.cursor.return_value.execute.call_args.args[1][1] == expected
