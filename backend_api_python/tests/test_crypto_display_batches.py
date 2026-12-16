from copy import deepcopy

import pytest

from app.data_sources.native_crypto import NativeCryptoPublicClient
from app.services.asset_overview import sources
from app.services.market import crypto_quotes, equity_quotes, quotes


@pytest.mark.parametrize("venue,product,payload", [
    ("binance", "spot", [{"symbol": "BTCUSDT", "lastPrice": "97", "priceChangePercent": "-3"}]),
    ("okx", "swap", {"data": [{"instId": "BTC-USDT-SWAP", "last": "97", "open24h": "100"}]}),
    ("gate", "swap", [{"contract": "BTC_USDT", "last": "97", "change_percentage": "-3"}]),
    ("bybit", "spot", {"result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "97", "price24hPcnt": "-0.03"}]}}),
    ("bitget", "swap", {"data": [{"symbol": "BTCUSDT", "lastPrice": "97", "price24hPcnt": "-0.03"}]}),
    ("htx", "spot", {"data": [{"symbol": "btcusdt", "open": "100", "close": "97"}]}),
])
def test_bulk_tickers_keep_exact_pairs_and_percentage_units(monkeypatch, venue, product, payload):
    client = NativeCryptoPublicClient(venue, product)
    calls = []
    monkeypatch.setattr(client, "_get", lambda url, params: calls.append((url, params)) or payload)
    ticks = client.fetch_tickers(["BTC/USDT", "BTC/USDC", "N/A"])
    assert len(calls) == 1
    assert list(ticks) == ["BTC/USDT"]
    assert ticks["BTC/USDT"]["changePercent"] == -3
    assert ticks["BTC/USDT"]["last"] == 97


def test_holdings_only_send_public_instruments_and_do_not_change_ledger(monkeypatch):
    calls = []

    def crypto(symbols, venue, product):
        calls.append((symbols, venue, product))
        return {"BTC/USDT": {"price": 90, "changePercent": 0 if product == "spot" else None}}

    monkeypatch.setattr(crypto_quotes, "display_crypto_prices", crypto)
    monkeypatch.setattr(equity_quotes, "display_equity_prices", lambda *a, **kw: {"A": {"price": 1, "stale": True}})
    row = dict(market="Crypto", symbol="BTC/USDT", venue="Gate", quantity=3, mark=98, pnl=42)
    accounts = [{"rows": [row, dict(row, contract=True), dict(market="Cash", symbol="USD")]},
                {"rows": [row, dict(market="USStock", symbol="A")]}]
    before = deepcopy(accounts)
    result = sources.research_quotes(accounts)
    assert sorted(calls) == [(["BTC/USDT"], "gate", "spot"), (["BTC/USDT"], "gate", "swap")]
    assert {r["product"]: r["changePercent"] for r in result} == {"spot": 0, "swap": None}
    assert accounts == before
    assert all("quantity" not in r and "pnl" not in r for r in result)


def test_30_watchlist_assets_one_catalog_query_one_venue_batch(monkeypatch):
    rows = {i: dict(market="Crypto", symbol=f"C{i}/USDT", asset_id=i) for i in range(1, 31)}
    catalog, calls = [], []

    def products(ids):
        catalog.append(list(ids))
        return {i: [dict(exchange_id="bitget", market_type="spot")] for i in catalog[-1]}

    def batch(symbols, venue, product):
        calls.append((len(symbols), venue, product))
        return {s: {"price": 10, "changePercent": -1.25} for s in symbols}

    monkeypatch.setattr(quotes, "active_product_contexts", products)
    monkeypatch.setattr(crypto_quotes, "display_crypto_prices", batch)
    result = quotes.load_crypto_batch(rows)
    assert len(catalog) == 1 and calls == [(30, "bitget", "spot")]
    assert len(result) == 30 and result[30][1]["asset_id"] == 30
    assert result[1][1]["source_exchange_id"] == "bitget"


def test_catalog_placeholder_does_not_hide_a_real_crypto_market(monkeypatch):
    from app.services.market.assets import choose_research_instrument

    generic = dict(market="Crypto", exchange_id="", market_type="spot")
    spot = dict(generic, exchange_id="htx", instrument_id="qqqusdt")
    swap = dict(spot, market_type="swap", instrument_id="QQQ-USDT")
    contexts = [generic, spot, swap]
    assert choose_research_instrument(contexts) == spot
    assert choose_research_instrument([generic, swap]) == generic
    assert choose_research_instrument(contexts, "htx", "swap") == swap
    assert choose_research_instrument([generic]) == generic
    monkeypatch.setattr(quotes, "active_product_contexts", lambda ids: {7: contexts})
    monkeypatch.setattr(crypto_quotes, "display_crypto_prices", lambda symbols, venue, product:
                        {s: {"price": 42, "changePercent": 1.5} for s in symbols})
    _, quote = quotes.load_crypto_batch({7: dict(asset_id=7, market="Crypto", symbol="QQQ/USDT")})[7]
    assert (quote["source_exchange_id"], quote["price"], quote["changePercent"]) == ("htx", 42, 1.5)


def test_crypto_display_does_not_share_spot_and_perpetual_or_other_venues(monkeypatch):
    calls = []

    def fetch(market, symbols, **route):
        calls.append((route["exchange_id"], route["market_type"]))
        return {s: {"last": len(calls), "changePercent": 0} for s in symbols}

    monkeypatch.setattr(crypto_quotes.DataSourceFactory, "get_tickers", fetch)
    symbol = "QDCACHE/USDT"
    prices = [crypto_quotes.display_crypto_prices([symbol], venue, product)[symbol]["price"]
              for venue, product in [("gate", "spot"), ("gate", "swap"), ("bitget", "spot")]]
    assert prices == [1, 2, 3]
