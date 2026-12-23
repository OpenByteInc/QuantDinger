from app.services.live_trading.okx import OkxClient
from app.services.quick_trade.orders import enrich_fill
import pytest


def test_quick_trade_calls_okx_wait_for_fill_with_public_signature(monkeypatch):
    client = OkxClient(api_key="key", secret_key="secret", passphrase="passphrase")
    captured = {}

    def fake_wait_for_fill(**kwargs):
        captured.update(kwargs)
        return {"filled": 0.25, "avg_price": 100.0, "state": "filled"}

    monkeypatch.setattr(client, "wait_for_fill", fake_wait_for_fill)

    result = enrich_fill(
        client,
        order_id="order-1",
        symbol="BTC/USDT",
        market_type="swap",
        max_wait_sec=0.1,
    )

    assert captured == {
        "symbol": "BTC/USDT",
        "ord_id": "order-1",
        "market_type": "swap",
        "max_wait_sec": 0.1,
    }
    assert result["filled"] == 0.25
    assert result["status"] == "filled"


def test_okx_wait_for_fill_converts_contracts_to_base_quantity(monkeypatch):
    client = OkxClient(api_key="key", secret_key="secret", passphrase="passphrase")
    monkeypatch.setattr(client, "get_instrument", lambda **_: {"ctVal": "0.01"})
    monkeypatch.setattr(
        client,
        "get_order",
        lambda **_: {"state": "filled", "accFillSz": "9430", "avgPx": "12.5"},
    )
    monkeypatch.setattr(client, "get_order_fills", lambda **_: {"data": []})

    result = client.wait_for_fill(
        symbol="BNB/USDT",
        ord_id="order-2",
        market_type="swap",
        max_wait_sec=0,
    )

    assert result["filled"] == 94.3
    assert result["avg_price"] == 12.5


def test_confirmed_fill_does_not_wait_for_fee_endpoint(monkeypatch):
    client = OkxClient(api_key="key", secret_key="secret", passphrase="passphrase")
    monkeypatch.setattr(client, "get_instrument", lambda **_: {"ctVal": "0.01"})
    monkeypatch.setattr(client, "get_order", lambda **_: {"state": "filled", "accFillSz": "100", "avgPx": "100"})
    calls = []
    def forbidden(**kwargs):
        calls.append(kwargs)
        return {"data": []}
    monkeypatch.setattr(client, "get_order_fills", forbidden)
    result = enrich_fill(client, order_id="filled-order", symbol="BTC/USDT", market_type="swap", include_fees=False)
    assert result["filled"] == 1
    assert result["status"] == "filled"
    assert result["fee_status"] == "pending"
    assert result["fees_by_ccy"] == {}
    assert calls == []


@pytest.mark.parametrize("state", ["live", "partially_filled", "filled", "canceled"])
def test_quick_confirmation_never_queries_fees_even_for_an_unfilled_order(monkeypatch, state):
    client = OkxClient(api_key="key", secret_key="secret", passphrase="passphrase")
    monkeypatch.setattr(client, "get_instrument", lambda **_: {"ctVal": "0.01"})
    monkeypatch.setattr(client, "get_order", lambda **_: {"state": state, "accFillSz": "0", "avgPx": "0"})
    calls = []
    monkeypatch.setattr(client, "get_order_fills", lambda **kwargs: calls.append(kwargs) or {"data": []})
    result = enrich_fill(client, order_id="pending-order", symbol="BTC/USDT", market_type="swap", max_wait_sec=0, include_fees=False)
    assert calls == []
    assert result["filled"] == 0 and result["fee_status"] == "pending"


@pytest.mark.parametrize("phase", ["market", "limit", "reconcile"])
def test_strategy_reconciliation_still_fetches_deferred_fees(monkeypatch, phase):
    from app.services.pending_orders.live_order_phases import wait_live_order_fill
    client = OkxClient(api_key="key", secret_key="secret", passphrase="passphrase")
    monkeypatch.setattr(client, "get_instrument", lambda **_: {"ctVal": "0.01"})
    monkeypatch.setattr(client, "get_order", lambda **_: {"state": "filled", "accFillSz": "100", "avgPx": "100"})
    calls = []
    def fills(**kwargs):
        calls.append(kwargs)
        return {"data": [{"fillSz": "100", "fillPx": "100", "fee": "-0.05", "feeCcy": "USDT"}]}
    monkeypatch.setattr(client, "get_order_fills", fills)
    result = wait_live_order_fill(client=client, symbol="BTC/USDT", order_id="order", client_order_id="",
                                 market_type="swap", exchange_config={}, max_wait_sec=0, phase=phase)
    assert result["filled"] == 1
    assert len(calls) == (1 if phase == "reconcile" else 0)
    assert result["fee"] == (0.05 if phase == "reconcile" else 0)
