from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from app.services.asset_overview import book, evidence, executions as ex
from app.services.live_trading import factory


def test_owner_and_scope(monkeypatch):
    db = Mock()
    monkeypatch.setattr(ex.storage, "get_db_connection", lambda: nullcontext(db))
    cursor = db.cursor.return_value
    a = dict(kind="api", id="abc", enabled=True, paper=True)
    cursor.fetchone.return_value = dict(bindings=[a], observed=[a])
    assert ex._account(44, "paper", "abc") == (a, a)
    assert cursor.execute.call_args.args[1] == (44,)
    for scope, key in [("both", "abc"), ("live", "abc"), ("paper", "other")]:
        with pytest.raises(book.Invalid):
            ex._account(44, scope, key)
    a["enabled"] = False
    with pytest.raises(book.Invalid):
        ex._account(44, "paper", "abc")


def test_real_fills_only_scope_recheck_and_duplicates(monkeypatch):
    monkeypatch.setattr(ex, "_account", lambda *_: (dict(paper=False), {}))
    monkeypatch.setattr(ex.sources, "connection_config", lambda *_: (1, {}, "alpaca", True))
    trade = dict(id="x", symbol="TEST", filled_amount=1, avg_fill_price=5, side="buy", raw="private",
                 filled_at="2026-01-10T11:30:00Z")
    client = Mock()
    client.get_fill_history.return_value = [trade, trade, dict(trade, id="y", filled_amount=0)]
    create = Mock(return_value=client)
    monkeypatch.setattr(factory, "create_client", create)
    with pytest.raises(book.Invalid):
        ex.recent(1, "live", "a")
    create.assert_not_called()
    result = ex.recent(1, "paper", "a")
    assert len(result["items"]) == 1 and result["status"] == "partial"
    assert "private" not in str(result) and result["items"][0]["currency"] == "USD"


def test_contract_units_and_spot_price():
    _, gate = ex._entry(dict(id=7, contract="XYZ_USDT", size=-3, price="72.4"), "swap", "gate")
    assert gate["contracts"] and gate["quantity"] == 3 and gate["side"] == "sell"
    _, bitget = ex._entry(dict(tradeId=7, symbol="XYZUSDT", size=2, priceAvg="45", side="buy"), "spot", "bitget")
    assert not bitget["contracts"] and bitget["quantity"] == 2 and bitget["price"] == 45
    assert bitget["currency"] == "USDT"


def test_symbol_limited_history_returns_latest_per_product(monkeypatch):
    from app.services.quick_trade import trade_history

    observed = dict(rows=[dict(market="Crypto", symbol=s) for s in ("A/USDT", "B/USDT")])
    monkeypatch.setattr(ex, "_account", lambda *_: (dict(paper=True), observed))
    monkeypatch.setattr(ex.sources, "connection_config", lambda *_: (1, {}, "binance", True))
    monkeypatch.setattr(factory, "create_client", Mock())
    monkeypatch.setattr(factory, "exchange_market_scope", lambda cfg: "spot")

    def history(client, symbol, **kwargs):
        trades = [dict(id=i, symbol=symbol, side="buy", filled_amount=1, avg_fill_price=5,
                       created_at=1700000000 + i) for i in range(80)]
        return dict(supported=True, trades=trades)

    monkeypatch.setattr(trade_history, "exchange_trade_history", history)
    data = ex.recent(1, "paper", "a")
    assert data["restricted"] and len(data["items"]) == 100
    assert data["items"][-1]["time"] == ex._stamp(1700000030)
    observed["rows"].clear()
    assert ex.recent(1, "paper", "a")["status"] != "ok"


def test_market_exposure_is_signed_across_pages():
    items = [dict(market="Cash", value=1000), dict(market="Crypto", contract=True, side="short", notional=30),
             dict(market="Other", value=None)] + [dict(market="Crypto", value=2)] * 25
    result = evidence.scope_facts({}, False, [dict(rows=items)])
    assert result["net_exposure_usd_by_market"] == {"Crypto": 20}
    assert result["unpriced_exposure_count"] == 1
