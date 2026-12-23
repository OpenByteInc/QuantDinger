from app.services.live_trading import account_snapshot


def test_snapshot_only_merges_identified_orders_in_same_market_and_instrument(monkeypatch):
    first = dict(symbol="A/USDT", market_type="spot", exchange_order_id="123")
    other = dict(first, symbol="B/USDT")
    swap = dict(first, market_type="swap")
    anonymous = dict(symbol="A/USDT", market_type="spot", price=1, side="buy")
    another = dict(anonymous, amount=3)
    rows = [first, dict(first), other, swap, anonymous, another]
    monkeypatch.setattr(account_snapshot, "resolve_exchange_config", lambda *a, **kw: {"exchange_id": "gate"})
    monkeypatch.setattr(account_snapshot, "_fetch_multi_crypto_snapshot", lambda *a: ([], [], rows))
    result = account_snapshot.fetch_account_snapshot(user_id=1, credential_id=7)
    assert result["open_orders"] == [first, other, swap, anonymous, another]
