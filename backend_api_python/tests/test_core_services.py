import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.data_sources import DataSourceFactory
from app.data_sources.errors import MarketDataUnavailableError, classify_market_data_failure
from app.services import market_data_service as feeds
from app.services.account_service import account_service
from app.services.kline import KlineService
from app.services.market.quotes import get_single_price
from app.services.market_data_service import FeedRoute, MarketDataService, market_data
from app.services.market_price_stream import PublicMarketPriceFeed
from app.services.shared_market_price_feed import SharedPublicMarketPriceFeedRegistry
from app.services.trade_service import trade_service
from app.utils.cache import CacheManager, MemoryCache
from app.utils.manual_exchange_request import is_manual_exchange_request
from app.utils.request_guard import RequestGuardError, guarded_cached
from app.utils.request_priority import Priority, current_priority


@pytest.mark.parametrize("failure", [RuntimeError("HTTP 429"), TimeoutError(), ConnectionError()])
def test_batch_failure_does_not_multiply_requests(monkeypatch, failure):
    source = SimpleNamespace(get_tickers=Mock(side_effect=failure), get_ticker=Mock())
    monkeypatch.setattr(DataSourceFactory, "_resolve_source", lambda *a, **kw: source)
    symbols = [f"SYMBOL{i}" for i in range(700)]
    assert DataSourceFactory.get_tickers("USStock", symbols) == {}
    source.get_tickers.assert_called_once_with(symbols)
    source.get_ticker.assert_not_called()


@pytest.mark.parametrize("batch_supported", [True, False])
def test_single_quote_fallback_preserves_partial_results_and_stops_on_quota(monkeypatch, batch_supported):
    source = SimpleNamespace(get_ticker=Mock(side_effect=[
        {"last": 1}, ValueError("invalid symbol"), {"last": 2},
        MarketDataUnavailableError(classify_market_data_failure("HTTP 429")),
    ]))
    if batch_supported:
        source.get_tickers = Mock(side_effect=NotImplementedError())
    resolve = Mock(return_value=source)
    monkeypatch.setattr(DataSourceFactory, "_resolve_source", resolve)
    quotes = DataSourceFactory.get_tickers("USStock", ["A", "A", "BAD", "B", "C", "D"])
    assert quotes == {"A": {"last": 1}, "BAD": {"last": 0, "symbol": "BAD"}, "B": {"last": 2}}
    assert source.get_ticker.call_count == 4
    resolve.assert_called_once()


@pytest.mark.parametrize("symbol, expected", [
    ("BTC/USDT", True), ("1000PEPE/USDT", True), ("0/USDT", True),
    ("btc/USDT", False), ("BTC/usdt", False), ("/USDT", False),
    ("BTC//USDT", False), ("BTC/USDT:USDT", False), ("BTC/USDT\n", False),
    ("\u00c9/USDT", False), ("BTC_USDT", False),
    pytest.param("0" * 100000 + "/USDT", True, id="long-valid-base"),
    pytest.param("0" * 100000 + "!", False, id="long-invalid-base"),
])
def test_native_usdt_pair_identity_handles_untrusted_symbols(symbol, expected):
    assert feeds.is_usdt_pair(symbol) is expected


@pytest.fixture
def clean_cache(monkeypatch):
    monkeypatch.setattr("app.services.account_changes.AccountChangeStore", Mock())
    cache = CacheManager()
    monkeypatch.setattr(cache, "_client", MemoryCache())
    monkeypatch.setattr(cache, "_use_redis", False)
    return cache


def test_installed_feed_routes_ticker_batch_kline_and_never_execution(monkeypatch, clean_cache):
    from flask import Flask
    from app.routes import kline

    route = FeedRoute("Crypto", "gate", "spot")
    bars = [dict(time=60, open=2, high=3, low=1, close=2, volume=12)]
    adapter = SimpleNamespace(
        get_ticker=Mock(return_value={"last": 2}),
        get_kline=Mock(return_value=bars),
        get_tickers=Mock(return_value={"X/USDT": {"last": 2}}),
    )
    build = Mock(return_value=adapter)
    plugin = SimpleNamespace(name="alt1", load=lambda: build)
    monkeypatch.setattr(feeds, "entry_points", lambda group: [plugin])
    configured = MarketDataService.configured(json.dumps([{**vars(route), "provider": "alt1"}]))
    monkeypatch.setattr(market_data, "_providers", configured._providers)
    clean_cache.set("kline:Crypto:gate:spot::X/USDT:1m:1", [{"time": 1}], 30)
    assert KlineService().get_kline("Crypto", "X/USDT", "1m", 1, exchange_id="gate", market_type="spot") == bars
    assert get_single_price("Crypto", "X/USDT", "gate", "spot")["price"] == 2
    assert DataSourceFactory.get_tickers("Crypto", ["X/USDT"], "gate", "spot")["X/USDT"]["last"] == 2
    assert market_data.prefix("Crypto", "gate", "swap") == ""
    assert market_data.prefix("Crypto", "okx", "spot") == ""
    assert market_data.execution_price(SimpleNamespace(get_ticker=lambda **kw: {"last": 50}), "X/USDT", "spot") == 50
    build.assert_called_once_with(route)
    adapter.get_ticker.assert_called_once_with("X/USDT")
    adapter.get_kline.assert_called_once()
    monkeypatch.setattr(kline, "validate_watchlist_pair", lambda *_: None)
    with Flask(__name__).test_request_context("/api/indicator/kline", query_string={
        "market": "Crypto", "symbol": "X/USDT", "exchange_id": "gate",
        "market_type": "spot", "timeframe": "1m", "limit": "1",
    }):
        payload = kline.get_kline().get_json()
    assert payload["meta"]["server_feed"] is True
    assert payload["data"] == bars


def test_no_unknown_or_duplicate_provider_fallback(monkeypatch):
    monkeypatch.setattr(feeds, "entry_points", lambda group: [])
    with pytest.raises(ValueError):
        MarketDataService.configured('[{"market":"USStock","provider":"unknown"}]')
    service = MarketDataService()
    service.register(FeedRoute("USStock"), "licensed", lambda: None)
    assert service.prefix("USStock", "", "spot") == "feed:licensed:"
    with pytest.raises(ValueError):
        service.register(FeedRoute("USStock"), "duplicate", lambda: None)


def test_provider_entry_point_discovery_and_concurrent_first_read(tmp_path, monkeypatch):
    package = tmp_path / "qd_example-1.0.dist-info"
    package.mkdir()
    (package / "METADATA").write_text("Name: qd-example\nVersion: 1.0\n", encoding="utf-8")
    (package / "entry_points.txt").write_text(
        "[quantdinger.market_data]\nqd_example = qd_example:build\n", encoding="utf-8"
    )
    (tmp_path / "qd_example.py").write_text(
        "import time\n"
        "class Feed:\n"
        "    def get_ticker(self, symbol): return {'last': 101}\n"
        "    def get_kline(self, *args): return []\n"
        "def build(route):\n"
        "    assert route.market == 'USStock'\n"
        "    time.sleep(0.025)\n"
        "    return Feed()\n", encoding="utf-8"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    configured = MarketDataService.configured('[{"market":"USStock","provider":"qd_example"}]')
    with ThreadPoolExecutor(max_workers=6) as pool:
        sources = list(pool.map(lambda _: configured.resolve("USStock", "", "spot", pytest.fail), range(6)))
    assert all(source is sources[0] for source in sources)
    assert sources[0].get_ticker("AAPL")["last"] == 101
    for invalid in ({"market": "USStok"}, {"market": "Crypto", "venue": "okx"}):
        with pytest.raises(ValueError):
            MarketDataService.configured(json.dumps([{**invalid, "provider": "qd_example"}]))


def test_implicit_swap_fallback_cannot_leak_into_explicit_spot(monkeypatch, clean_cache):
    from app.services.market import quotes

    def price(market, symbol, **kwargs):
        return {"price": 101 if kwargs["market_type"] == "swap" else 0}

    monkeypatch.setattr(quotes.kline_service, "get_realtime_price", price)
    assert get_single_price("Crypto", "XYZ/USDT", "okx")["source_market_type"] == "swap"
    assert get_single_price("Crypto", "XYZ/USDT", "okx", "spot")["price"] == 0
    assert get_single_price("Crypto", "XYZ/USDT", "okx", "swap")["price"] == 101


def test_production_stream_cannot_override_demo_or_stale_execution_price(clean_cache, monkeypatch):
    from app.services.live_trading.okx import OkxClient
    client = object.__new__(OkxClient)
    client.base_url = "https://www.okx.com"
    client.simulated_trading = False
    client.get_ticker = Mock(return_value={"last": 222})
    now = int(time.time() * 1000)
    quote = dict(price=99, received_at_ms=now, event_at_ms=now-100, source="public_websocket")
    market_data.publish_stream("Crypto", "okx", "swap", "BTC/USDT", "BTC-USDT-SWAP", quote)
    assert market_data.execution_price(client, "BTC/USDT", "swap") == 99
    client.get_ticker.assert_not_called()
    client.simulated_trading = True
    assert market_data.execution_price(client, "BTC/USDT", "swap") == 222
    client.simulated_trading = False
    monkeypatch.setattr(feeds.time, "time", lambda: now / 1000 + 2)
    assert market_data.execution_price(client, "BTC/USDT", "swap") == 222
    assert client.get_ticker.call_count == 2


def test_spot_quantity_cannot_be_mistaken_for_notional_on_missing_price():
    from app.services.live_trading.base import LiveTradingError
    with pytest.raises(LiveTradingError, match="sizingUnavailable"):
        trade_service.spot_quote_amount(SimpleNamespace(), symbol="BTC/USDT", base_qty=.01)


@pytest.mark.parametrize("use_redis", [False, True])
def test_public_ticks_are_ordered_and_bound_to_product(monkeypatch, clean_cache, use_redis):
    if use_redis:
        if not os.getenv("QD_TEST_REDIS_URL"):
            pytest.skip("Requires a disposable Redis database")
        import redis
        monkeypatch.setattr(clean_cache, "_client", redis.Redis.from_url(os.environ["QD_TEST_REDIS_URL"]))
        monkeypatch.setattr(clean_cache, "_use_redis", True)
        monkeypatch.setattr(feeds, "_fast_reader", lambda: clean_cache._client)
    symbol = f"{uuid.uuid4().hex[:10].upper()}/USDT"
    route = ("Crypto", "okx", "swap", symbol, "native")
    now = int(time.time() * 1000)
    quote = dict(price=99, received_at_ms=now, event_at_ms=now-100, source="public_websocket")
    market_data.publish_stream(*route, quote)
    for extra in ({"event_at_ms": now-500}, {"stale": True}, {"price": float("nan")},
                  {"event_at_ms": now+60000}, {"received_at_ms": now-10000}):
        market_data.publish_stream(*route, {**quote, "price": 1, **extra})
    result = get_single_price("Crypto", symbol, "okx", "swap", "native")
    assert (result["price"], result["event_at_ms"]) == (99, now-100)
    assert market_data.stream_price(*route, execution=True)["price"] == 99
    assert market_data.stream_price("Crypto", "okx", "spot", symbol, "native") is None
    assert market_data.stream_price("Crypto", "binance", "swap", symbol, "native") is None
    assert market_data.stream_price("Crypto", "okx", "swap", symbol, "other") is None
    monkeypatch.setattr(feeds, "time", SimpleNamespace(time=lambda: now / 1000 + 6))
    assert market_data.stream_price(*route) is None


def test_shared_websocket_does_not_share_account_fallback(monkeypatch):
    monkeypatch.setattr(PublicMarketPriceFeed, "start", lambda self: None)
    monkeypatch.setattr(PublicMarketPriceFeed, "stop", lambda self, timeout=3: None)
    registry = SharedPublicMarketPriceFeedRegistry()
    key = "Crypto:BTC/USDT@binance:swap"
    params = dict(exchange_id="binance", market_type="swap", instruments=[{"key": key, "symbol": "BTC/USDT"}])
    first = registry.acquire(**params, rest_fallback=lambda: {key: 99})
    second = registry.acquire(**params, rest_fallback=lambda: {key: 105})
    try:
        assert first.snapshot().prices[key] == 99
        assert second.snapshot().prices[key] == 105
    finally:
        first.release()
        second.release()


@pytest.mark.parametrize("product,native", [("spot", "BTC-USDT"), ("swap", "BTC-USDT-SWAP")])
def test_okx_execution_uses_exact_instrument(product, native):
    from app.services.live_trading.okx import OkxClient
    client = object.__new__(OkxClient)
    client.get_ticker = Mock(return_value={"instId": native, "last": "200"})
    assert market_data.execution_price(client, "BTC/USDT", product) == 200
    client.get_ticker.assert_called_once_with(inst_id=native)
    client.get_ticker.return_value["instId"] = "ETH-USDT"
    assert market_data.execution_price(client, "BTC/USDT", product) == 0


def test_account_snapshots_invalidate_after_fill_and_refresh_without_stale_fallback(clean_cache):
    kw = dict(user_id=7, credential_id=8, venue="okx", product="swap", identity={"symbol": "BTC/USDT"})
    read = Mock(side_effect=[1, 2, 3, 4, 5, 6, TimeoutError()])
    def get(**overrides):
        return account_service.snapshot("position", read, **{"refresh": False, **kw, **overrides})
    assert get() == get() == 1
    assert get(user_id=9) == 2
    assert get(credential_id=9) == 3
    assert get(product="spot") == 4
    assert get(refresh=True) == get() == 5
    account_service.invalidate(7, 8)
    assert get() == 6
    with pytest.raises(RequestGuardError) as exc:
        get(refresh=True)
    assert exc.value.status_code == 504


def test_fill_revision_from_another_redis_connection_expires_both_snapshots(monkeypatch):
    if not os.getenv("QD_TEST_REDIS_URL"):
        pytest.skip("Requires a disposable Redis database")
    import redis
    from app.services import account_changes

    url = os.environ["QD_TEST_REDIS_URL"]
    with redis.Redis.from_url(url, decode_responses=True) as reader, redis.Redis.from_url(url) as writer:
        cache = CacheManager()
        monkeypatch.setattr(cache, "_client", reader)
        monkeypatch.setattr(cache, "_use_redis", True)
        monkeypatch.setattr(account_changes, "_redis_client", lambda: reader)
        user_id = uuid.uuid4().int % 1000000000 + 1
        inputs = dict(user_id=user_id, credential_id=8, venue="okx", product="swap", identity={}, refresh=False)
        loader = Mock(side_effect=[101, 2, 102, 0])

        def snapshots():
            return [account_service.snapshot(name, loader, **inputs) for name in ("balance", "position")]

        assert snapshots() == snapshots() == [101, 2]
        account_changes.AccountChangeStore(client=writer).publish(user_id, 8)
        assert snapshots() == [102, 0]
        assert loader.call_count == 4


def test_late_account_response_cannot_overwrite_a_post_fill_refresh(clean_cache):
    started, resume = Event(), Event()
    def slow():
        started.set()
        assert resume.wait(5)
        return 100
    def snapshot(loader, refresh=False):
        return account_service.snapshot("balance", loader, user_id=2, credential_id=7,
                                        venue="okx", product="swap", identity={}, refresh=refresh)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(snapshot, slow)
        assert started.wait(3)
        try:
            account_service.invalidate(2, 7)
            assert snapshot(lambda: 75, refresh=True) == 75
        finally:
            resume.set()
        assert pending.result() == 100
    assert snapshot(lambda: pytest.fail("refresh was lost")) == 75


def test_read_pool_inherits_priority_without_manual_bypass(clean_cache):
    with trade_service.command(manual_crypto=True):
        assert is_manual_exchange_request()
        assert guarded_cached("urgency", lambda: (current_priority(), is_manual_exchange_request()),
                              ttl_sec=1) == (Priority.CRITICAL, False)
    assert not is_manual_exchange_request()
    assert current_priority() == Priority.NORMAL


def test_order_book_reuses_only_identical_public_depth(clean_cache):
    book = {"bids": [[90, 1]], "asks": [[91, 2]]}
    loader = Mock(return_value=book)
    for product, limit in (("spot", 10), ("spot", 10), ("swap", 10), ("swap", 20)):
        assert market_data.order_book(None, loader=loader, exchange_id="okx", market_type=product,
                                      symbol="BTC/USDT", limit=limit) == book
    assert loader.call_count == 3
