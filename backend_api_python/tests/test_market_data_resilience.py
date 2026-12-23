"""Regression coverage for public quote ordering, cache isolation and recovery."""

import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import pandas as pd
import pytest

from app.data_sources.us_stock import USStockDataSource
from app.services.market.quote_stream import update_snapshot_age
from app.services.market_price_stream import PublicMarketPriceFeed
from app.services.shared_market_price_feed import SharedPublicMarketPriceFeedRegistry
from app.services.strategy_runtime.price_freshness import filter_execution_prices
from app.services.strategy_v2 import equity_data
from app.utils import request_guard
from app.utils.market_cache import shared_fill


BTC = dict(key="btc", symbol="BTC/USDT", instrument_id="BTC-USDT-SWAP")
ETH = dict(key="eth", symbol="ETH/USDT", instrument_id="ETH-USDT-SWAP")


def tick(venue, price, at):
    return json.dumps({
        "binance": {"data": {"E": at, "s": "BTCUSDT", "p": price}},
        "bitget": {"data": [{"ts": str(at), "symbol": "BTCUSDT", "markPrice": price}]},
        "bybit": {"ts": at, "data": {"symbol": "BTCUSDT", "markPrice": price}},
        "okx": {"data": [{"ts": str(at), "instId": "BTC-USDT-SWAP", "markPx": price}]},
        "gate": {"time_ms": at, "result": [{"contract": "BTC_USDT", "mark_price": price}]},
        "htx": {"ts": at, "ch": "market.BTC-USDT.detail", "tick": {"close": price}},
    }[venue])


@pytest.mark.parametrize("venue", ["binance", "bitget", "bybit", "okx", "gate", "htx"])
def test_market_event_age_survives_network_delivery(venue):
    feed = PublicMarketPriceFeed(exchange_id=venue, market_type="swap", instruments=[BTC],
                                 rest_fallback=lambda: {})
    now = int(time.time() * 1000)
    feed._handle_message(None, tick(venue, 50, now - 60000))
    assert not feed.snapshot().prices
    feed._handle_message(None, tick(venue, 100, now - 2000))
    feed._handle_message(None, tick(venue, 75, now - 3000))
    feed._handle_message(None, tick(venue, 200, now + 60000))
    snap = feed.snapshot()
    assert snap.prices == {"btc": 100}
    assert snap.age_ms >= 1990
    assert time.monotonic() - snap.observed_at["btc"] >= 1.99
    assert not feed.snapshot(max_age_seconds=1).prices


def test_subset_reuses_only_public_prices(monkeypatch):
    monkeypatch.setattr(PublicMarketPriceFeed, "start", lambda self: None)
    registry = SharedPublicMarketPriceFeedRegistry()
    options = dict(exchange_id="okx", market_type="swap")
    main = registry.acquire(**options, instruments=[BTC, ETH], rest_fallback=lambda: {"btc": 1})
    child = registry.acquire(**options, instruments=[BTC], rest_fallback=lambda: {"btc": 2, "eth": 3})
    main._entry.feed._update("ETH-USDT-SWAP", 4)
    assert registry.snapshot() == {"feeds": 1, "references": 2}
    assert main.snapshot().prices == {"btc": 1, "eth": 4}
    assert child.snapshot().prices == {"btc": 2}
    main.release()
    child._entry.feed._update("BTC-USDT-SWAP", 5)
    assert child.snapshot().prices == {"btc": 5}
    child.release()
    assert registry.snapshot()["feeds"] == 0


def test_combined_subscription_uses_existing_streams_and_one_private_fallback(monkeypatch):
    monkeypatch.setattr(PublicMarketPriceFeed, "start", lambda self: None)
    registry = SharedPublicMarketPriceFeedRegistry()
    options = dict(exchange_id="okx", market_type="swap")
    btc = registry.acquire(**options, instruments=[BTC], rest_fallback=lambda: {"btc": 10})
    eth = registry.acquire(**options, instruments=[ETH], rest_fallback=lambda: {"eth": 11})
    calls = []

    def fallback():
        calls.append(True)
        return {"btc": 2, "eth": 3, "other": 12}

    both = registry.acquire(**options, instruments=[ETH, BTC], rest_fallback=fallback)
    assert registry.snapshot() == {"feeds": 2, "references": 4}
    btc._entry.feed._update("BTC-USDT-SWAP", 5)
    assert eth.snapshot().prices == {"eth": 11}
    assert both.snapshot().prices == {"btc": 5, "eth": 3}
    btc.release()
    eth.release()
    eth._entry.feed._update("ETH-USDT-SWAP", 4)
    assert both.snapshot().prices == {"btc": 5, "eth": 4}
    assert calls == [True]
    both.release()
    both.release()
    assert registry.snapshot() == {"feeds": 0, "references": 0}


def test_partial_cover_never_combines_products_or_leaks_references(monkeypatch):
    monkeypatch.setattr(PublicMarketPriceFeed, "start", lambda self: None)
    registry = SharedPublicMarketPriceFeedRegistry()
    options = dict(exchange_id="okx", rest_fallback=lambda: {})
    btc = registry.acquire(**options, market_type="swap", instruments=[BTC])
    eth = registry.acquire(**options, market_type="spot", instruments=[ETH])
    both = registry.acquire(**options, market_type="swap", instruments=[ETH, BTC])
    assert registry.snapshot() == {"feeds": 3, "references": 3}
    for handle in (btc, eth, both):
        handle.release()
    assert registry.snapshot()["feeds"] == 0


def test_new_stream_tick_wins_during_rest_request():
    def load():
        feed._update("BTC-USDT-SWAP", 150, time.time() * 1000)
        return {"btc": 98, "eth": "NaN"}

    feed = PublicMarketPriceFeed(exchange_id="okx", market_type="swap",
                                 instruments=[BTC, ETH], rest_fallback=load)
    snap = feed.snapshot()
    assert snap.prices == {"btc": 150}
    assert snap.source == "public_websocket"


def test_repeated_read_preserves_original_fallback_age(monkeypatch):
    monkeypatch.setattr(PublicMarketPriceFeed, "start", lambda self: None)
    registry = SharedPublicMarketPriceFeedRegistry()
    handle = registry.acquire(exchange_id="okx", market_type="swap", instruments=[BTC],
                              rest_fallback=lambda: {"btc": 2})
    original = handle.snapshot()
    assert handle.snapshot().observed_at["btc"] == original.observed_at["btc"]
    handle.release()


def test_market_http_shares_public_sockets_and_isolates_request_state():
    from concurrent.futures import ThreadPoolExecutor
    from app.services.live_trading.http_transport import get_exchange_http_adapter
    from app.utils.market_http import public_session

    first = public_session()
    first.cookies.set("test-cookie", "value")
    assert not public_session().cookies
    with ThreadPoolExecutor(max_workers=1) as executor:
        second = executor.submit(public_session).result()
    assert second is not first
    adapter = first.get_adapter("https://example.test/")
    assert second.get_adapter("https://example.test/") is adapter
    assert get_exchange_http_adapter() is not adapter
    assert adapter.max_retries.total == 0


def test_recent_receipt_does_not_hide_old_quote():
    quote = {"received_at_ms": 3600000, "event_at_ms": 1000}
    update_snapshot_age(quote, 3600001)
    assert quote["stale"] and quote["age_ms"] == 3599001


def test_adapter_timestamp_and_explicit_stale_flag():
    now = pd.Timestamp("2026-12-11 14:31:00Z")
    prices = {"USStock:META": 100.0}
    quote = {"last": 100, "timestamp": int(now.timestamp() * 1000)}
    options = dict(now=now, execution_mode="live")
    assert filter_execution_prices(prices, {"USStock:META": quote}, **options) == prices
    quote["stale"] = True
    assert not filter_execution_prices(prices, {"USStock:META": quote}, **options)


@pytest.fixture
def stock(monkeypatch):
    monkeypatch.setenv("US_STOCK_QUOTE_BATCH_WINDOW_MS", "0")
    monkeypatch.setattr("app.services.market_schedule.equity_order_session_error", lambda *_: "")
    source = USStockDataSource.__new__(USStockDataSource)
    source.clear_quote_cache()
    yield source
    source.clear_quote_cache()


def test_partial_batch_preserves_good_quotes_and_repairs_expired(stock):
    stock._fetch_yfinance_batch_quotes = lambda _: {
        "META": {"last": 110, "quote_time": time.time()},
        "INTC": {"last": 90, "quote_time": time.time() - 7200},
    }

    def fallback(symbol):
        if symbol != "INTC":
            raise TimeoutError
        return {"last": 100, "quote_time": time.time()}

    stock._fetch_ticker = fallback
    quotes = stock.get_tickers(["INTC", "META", "MISSING"])
    assert {symbol: row["last"] for symbol, row in quotes.items()} == {"META": 110, "INTC": 100, "MISSING": 0}


def test_bulk_outage_does_not_create_unbounded_serial_calls(stock):
    stock._fetch_yfinance_batch_quotes = Mock(side_effect=TimeoutError)
    stock._fetch_ticker = Mock(side_effect=TimeoutError)
    symbols = [f"STOCK{i:02}" for i in range(100)]
    assert len(stock.get_tickers(symbols)) == 100
    assert stock._fetch_ticker.call_count == 4
    stock._quote_cache.clear()
    stock.get_tickers(symbols)
    assert [call.args[0] for call in stock._fetch_ticker.call_args_list] == symbols[:8]


def test_equity_adapter_requires_actions_and_uses_own_cache(monkeypatch):
    frame = pd.DataFrame(dict(open=[10], high=[11], low=[9], close=[10], volume=[300]),
                         index=pd.DatetimeIndex(["2025-07-01"]))
    adapter = SimpleNamespace(get_raw_equity_history=Mock(return_value=frame))
    monkeypatch.setattr(equity_data.market_data, "resolve", lambda *_: adapter)
    monkeypatch.setattr(equity_data.market_data, "prefix", lambda *_: "feed:demo:")
    monkeypatch.setattr(equity_data, "_equity_cache", equity_data.KlineCache())
    monkeypatch.setattr(equity_data, "_market_bar_cutoff", lambda *_: frame.index[0])
    monkeypatch.setenv("CACHE_ENABLED", "false")
    args = ("USStock", "DEMO", "1d", "2025-07-01", "2025-07-03")
    with pytest.raises(ValueError, match="equityActionsUnavailable"):
        equity_data.load_raw_frame(*args)
    frame["cash_dividend"] = 1
    frame["split_ratio"] = 2
    assert equity_data.load_raw_frame(*args).split_ratio.iloc[0] == 2
    assert equity_data.load_raw_frame(*args).cash_dividend.iloc[0] == 1
    assert adapter.get_raw_equity_history.call_count == 2
    assert adapter.get_raw_equity_history.call_args.args[-1] == frame.index[0]
    monkeypatch.setattr(equity_data.market_data, "prefix", lambda *_: "feed:other:")
    frame["cash_dividend"] = 3
    assert equity_data.load_raw_frame(*args).cash_dividend.iloc[0] == 3


@pytest.mark.parametrize("upstream", [Mock(return_value=[]), Mock(side_effect=TimeoutError)])
def test_fallback_candles_are_marked_stale(monkeypatch, upstream):
    cache = Mock(redis_client=None)
    cache.get.side_effect = lambda key: [{"close": 10}] if key.startswith("guard:stale:") else None
    monkeypatch.setattr(request_guard, "_cache", cache)
    meta = {}
    assert request_guard.guarded_cached(uuid4().hex, upstream, ttl_sec=3, cache_if=bool,
                                        namespace="indicator_kline", cache_status=meta) == [{"close": 10}]
    assert meta == {"stale": True, "cache": "stale"}
    cache.set.assert_not_called()


@pytest.mark.parametrize("market,limit,before,provider,expected", [
    ("USStock", 100, "", "", 500),
    ("Crypto", 100, "", "", 300),
    ("Crypto", 400, "", "", 400),
    ("USStock", 200, "1700000000", "", 200),
    ("USStock", 100, "", "external", 100),
    ("USStock", 5, "", "", 5),
])
def test_chart_tail_sharing_keeps_paging_and_adapter_bounds(monkeypatch, market, limit, before, provider, expected):
    from flask import Flask
    from app.routes import kline

    monkeypatch.setattr(kline.market_data, "prefix", lambda *_: provider)
    monkeypatch.setattr(kline, "validate_watchlist_pair", lambda *_: None)
    monkeypatch.setattr(kline, "guarded_cached", lambda key, loader, **kwargs: loader())
    fetch = Mock(side_effect=lambda **kw: [{"time": t} for t in range(kw["limit"])])
    monkeypatch.setattr(kline.kline_service, "get_kline", fetch)
    args = dict(symbol="BTC/USDT" if market == "Crypto" else "META",
                market=market, limit=limit, before_time=before)
    with Flask(__name__).test_request_context("/api/indicator/kline", query_string=args):
        response = kline.get_kline().get_json()
    assert fetch.call_args.kwargs["limit"] == expected
    assert response["meta"]["bar_count"] == limit
    assert [row["time"] for row in response["data"]] == list(range(expected - limit, expected))


def test_public_fill_lease_cannot_delete_successor():
    from app.config.redis_urls import cache_key
    import hashlib
    import redis

    url = os.getenv("QD_TEST_REDIS_URL")
    if not url:
        pytest.skip("requires isolated Redis")
    client = redis.Redis.from_url(url)
    identity = uuid4().hex
    key = cache_key("public-fill:v1:" + hashlib.sha256(identity.encode()).hexdigest())
    try:
        with shared_fill(client, identity, lambda: None, timeout=1, path="indicator_kline"):
            assert client.pttl(key) > 0
            client.set(key, "successor", ex=5)
        assert client.get(key) == b"successor"
        with pytest.raises(TimeoutError):
            with shared_fill(client, identity, lambda: None, timeout=0.01, path="indicator_kline"):
                pytest.fail("worker must not hit upstream after its caller times out")
    finally:
        client.delete(key)


def test_alpaca_reconciliation_backoff_does_not_block_manual_requests(monkeypatch):
    from app.services.alpaca_trading.client import AlpacaClient, AlpacaConfig
    from app.services.alpaca_trading.prepared import reconciliation_scope, ReconciliationDeferred

    sdk = {key: MagicMock() for key in ("TradingClient", "StockHistoricalDataClient", "CryptoHistoricalDataClient")}
    monkeypatch.setattr("app.services.alpaca_trading.client._ensure_alpaca", lambda: sdk)
    account = sdk["TradingClient"].return_value.get_account
    account.side_effect = RuntimeError("unauthorized")
    client = AlpacaClient(AlpacaConfig(api_key="PKtest", secret_key="dummy", paper=True))
    with reconciliation_scope(True):
        assert not client.connect()
        with pytest.raises(ReconciliationDeferred):
            client.connect()
    assert account.call_count == 1
    account.side_effect = None
    account.return_value = SimpleNamespace(id="paper", status="ACTIVE")
    assert client.connect()
    assert account.call_count == 2
    assert not client._auth_retry_at
