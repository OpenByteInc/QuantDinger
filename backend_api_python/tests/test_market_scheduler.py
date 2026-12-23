"""End-to-end public market routing with local deterministic adapters."""

import multiprocessing
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.data_sources import DataSourceFactory
from app.services import global_market_data, market_data_service
from app.services.asset_overview import sources, valuation
from app.services.kline import KlineService
from app.services.market import equity_quotes, quotes
from app.services.market_data_service import FeedRoute, MarketDataService, market_data
from app.services.market_scheduler import MarketScheduler, market_scheduler
from app.utils.cache import CacheManager, MemoryCache
from app.utils.request_priority import Priority, request_priority


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    cache = CacheManager()
    monkeypatch.setattr(cache, "_client", MemoryCache())
    monkeypatch.setattr(cache, "_use_redis", False)
    monkeypatch.setattr(market_scheduler, "_cooldown", {})
    monkeypatch.setattr(market_data, "_providers", {})
    monkeypatch.setattr(market_data, "namespace", "")


def bind(market, name, batch):
    adapter = SimpleNamespace(get_tickers=Mock(side_effect=batch), get_ticker=Mock(), get_kline=Mock())
    market_data.register(FeedRoute(market), name, lambda: adapter)
    return adapter


@pytest.mark.parametrize("count", [1, 101])
def test_display_cleanup_releases_lane_without_swallowing_errors(monkeypatch, count):
    scheduler = MarketScheduler(window=0)
    submit = Mock()
    monkeypatch.setattr(scheduler._pool, "submit", submit)
    load = Mock(side_effect=TimeoutError())
    monkeypatch.setattr(scheduler, "display_failure", Mock(side_effect=RuntimeError("cooldown failed")))

    symbols = [f"S{i}" for i in range(count)]
    assert scheduler.display("USStock", "feed", symbols, load, timeout=0) == {}
    drain, lane, loader = submit.call_args.args
    jobs = list(scheduler._symbols[lane].values())
    with pytest.raises(RuntimeError, match="cooldown failed"):
        drain(lane, loader)
    assert all(job.result(timeout=0) is None for job in jobs)
    assert lane not in scheduler._queued
    assert lane not in scheduler._symbols


def test_asset_watchlist_and_chart_share_overlapping_batch(monkeypatch):
    monkeypatch.setattr(market_scheduler, "_window", 0.12)
    barrier = Barrier(3)

    def fetch(symbols):
        return {s: dict(last=10, quote_time=1234567890, quote_source="custom") for s in symbols}

    adapter = bind("CNStock", "alpha", fetch)

    def start(fn, *args):
        barrier.wait(timeout=3)
        return fn(*args)

    with ThreadPoolExecutor(3) as pool:
        a = pool.submit(start, sources.quotes, {("CNStock", "A"), ("CNStock", "B")})
        b = pool.submit(start, quotes.get_price_map, [dict(market="CNStock", symbol=s) for s in ("B", "C")])
        c = pool.submit(start, KlineService().get_realtime_price, "CNStock", "D")
        assert {key[1] for key in a.result()} == {"A", "B"}
        assert {r["symbol"] for r in b.result() if r["price"] == 10} == {"B", "C"}
        assert c.result()["price"] == 10
    assert sources.quotes({("CNStock", "C")})["CNStock", "C"]["source"] == "custom"
    adapter.get_tickers.assert_called_once_with(["A", "B", "C", "D"])
    adapter.get_ticker.assert_not_called()


def test_swap_provider_isolates_quotes_bar_cache_and_persisted_marks(monkeypatch):
    first = bind("CNStock", "alpha", lambda _: {"X": {"last": 11}})
    first.get_kline.return_value = [dict(time=60, close=11)]
    key = ("CNStock", "X")
    kline = KlineService()
    assert kline.get_realtime_price(*key)["price"] == 11
    assert kline.get_kline(*key, "1m", 1)[0]["close"] == 11
    cfg = dict(id="m", name="manual")
    pos = dict(market="CNStock", symbol="X", currency="CNY", quantity=1)
    prior = valuation.manual_account(cfg, [pos], {}, {"CNY": 1}, sources.quotes({key}), 10)
    assert prior["total"] == 11
    monkeypatch.setattr(market_data, "_providers", {})
    second = bind("CNStock", "beta", lambda _: {"X": {"last": 22}})
    second.get_kline.return_value = [dict(time=60, close=22)]
    assert valuation.manual_account(cfg, [pos], prior, {"CNY": 1}, None, 20)["total"] is None
    assert kline.get_realtime_price(*key)["price"] == 22
    assert kline.get_kline(*key, "1m", 1)[0]["close"] == 22
    assert not quotes._fallback_rows([dict(market="USStock", symbol="X")], "missing")[0]["price"]


def test_timeout_does_not_duplicate_or_starve_other_markets():
    started, release = Event(), Event()

    def slow(symbols):
        started.set()
        assert release.wait(4)
        return {s: dict(last=11) for s in symbols}

    us = bind("USStock", "slow", slow)
    bind("HKStock", "fast", lambda _: {"A": {"last": 22}})
    try:
        assert equity_quotes.display_equity_prices("USStock", ["A"], timeout=0.05) == {}
        assert started.wait(1)
        assert equity_quotes.display_equity_prices("USStock", ["A"], timeout=0.02) == {}
        assert equity_quotes.display_equity_prices("HKStock", ["A"], timeout=1)["A"]["price"] == 22
    finally:
        release.set()
    assert equity_quotes.display_equity_prices("USStock", ["A"])["A"]["price"] == 11
    us.get_tickers.assert_called_once_with(["A"])


def test_rate_limit_skips_remaining_batches_and_does_not_poison_other_routes(monkeypatch):
    adapter = bind("CNStock", "slow", RuntimeError("HTTP 429"))
    assert equity_quotes.display_equity_prices("CNStock", [str(i) for i in range(250)]) == {}
    assert equity_quotes.display_equity_prices("CNStock", ["X"]) == {}
    assert len(adapter.get_tickers.call_args.args[0]) == 100
    assert adapter.get_tickers.call_count == 1
    adapter.get_ticker.assert_not_called()
    monkeypatch.setattr(market_data, "_providers", {})
    bind("CNStock", "fast", lambda _: {"X": dict(last=99)})
    assert equity_quotes.display_equity_prices("CNStock", ["X"])["X"]["price"] == 99


def test_invalid_and_missing_ticks_do_not_trigger_bar_or_single_retries():
    def incomplete(symbols):
        return {"A": dict(last=1), "B": dict(last=float("nan")), "C": dict(last=2, stale=True),
                "D": dict(last=2, change=float("inf")), "F": dict(last=0)}

    adapter = bind("HKStock", "partial", incomplete)
    result = quotes.get_price_map([dict(market="HKStock", symbol=s) for s in "ABCDEF"])
    assert {row["symbol"] for row in result if row["price"]} == {"A"}
    assert len(result) == 6
    adapter.get_ticker.assert_not_called()
    adapter.get_kline.assert_not_called()
    assert len(sources.quotes({("HKStock", "A")})) == 1
    adapter.get_tickers.assert_called_once()


def test_regular_mark_uses_separate_session_and_validates_configured_timestamps(monkeypatch):
    from app.services import market_schedule
    monkeypatch.setattr(market_schedule, "valid_us_portfolio_mark", lambda stamp: stamp == 1700000000)
    native = SimpleNamespace(get_regular_tickers=Mock(return_value={
        s: dict(last=9, quote_time=1700000000) for s in "AB"
    }), get_tickers=Mock(return_value={"A": dict(last=12, quote_time=1700000200)}))
    monkeypatch.setattr(DataSourceFactory, "get_source", lambda _: native)
    assert equity_quotes.display_equity_prices("USStock", ["A"])["A"]["price"] == 12
    keys = {("USStock", s) for s in "AB"}
    assert sources.quotes(keys)["USStock", "A"]["price"] == 9
    native.get_regular_tickers.assert_called_once_with(["A", "B"])
    bind("USStock", "custom", lambda _: {
        "A": dict(last=13, timestamp=1700000000000), "B": dict(last=2, timestamp=1700000200000),
    })
    marks = sources.quotes(keys)
    assert list(marks) == [("USStock", "A")]
    assert marks["USStock", "A"]["at"] == 1700000000


@pytest.mark.parametrize("market", ["CNStock", "HKStock"])
def test_paced_display_waits_for_the_batch_but_honors_explicit_deadlines(monkeypatch, market):
    dispatch = Mock(return_value={})
    monkeypatch.setattr(market_scheduler, "display", dispatch)
    monkeypatch.setattr(equity_quotes, "QUOTE_FETCH_TIMEOUT_SEC", 8)
    equity_quotes.display_equity_prices(market, ["Q1"])
    equity_quotes.display_equity_prices(market, ["Q2"], timeout=1)
    equity_quotes.display_equity_prices("USStock", ["Q3"])
    accounts = [{"rows": [{"market": market, "symbol": "Q5"}]}]
    sources.research_quotes(accounts)
    bind(market, "licensed", lambda _: {})
    equity_quotes.display_equity_prices(market, ["Q4"])
    sources.research_quotes(accounts)
    assert [call.kwargs["timeout"] for call in dispatch.call_args_list] == [5, 1, 2, 5, 2, 3]


@pytest.mark.parametrize("market", ["CNStock", "HKStock"])
def test_live_wait_accounts_for_paced_chunks_only_for_large_native_scans(monkeypatch, market):
    dispatch = Mock(return_value={})
    monkeypatch.setattr(market_scheduler, "read", dispatch)
    symbols = [str(i) for i in range(2000)]
    DataSourceFactory.get_tickers(market, symbols[:720])
    with request_priority(Priority.LIVE_DATA):
        for count in (30, 720, 2000):
            DataSourceFactory.get_tickers(market, symbols[:count])
        bind(market, "other", lambda _: {})
        DataSourceFactory.get_tickers(market, symbols[:720])
    assert [call.kwargs["timeout"] for call in dispatch.call_args_list] == [15, 15, 25, 30, 15]


def test_scheduler_reserves_live_capacity_and_respects_venue_boundaries():
    scheduler = MarketScheduler(concurrency=1)
    started, release = Event(), Event()

    def slow():
        started.set()
        assert release.wait(3)
        return 12

    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(scheduler.read, "Crypto", "ticker", "A", slow, venue="okx", product="spot")
        try:
            assert started.wait(1)
            for symbol in ("A", "B"):
                with pytest.raises(TimeoutError):
                    scheduler.read("Crypto", "ticker", symbol, lambda: 0, venue="okx", product="spot", timeout=0.01)
            with request_priority(Priority.LIVE_DATA):
                assert scheduler.read("Crypto", "ticker", "A", lambda: 15, venue="okx", product="spot") == 15
            assert scheduler.read("Crypto", "ticker", "A", lambda: 14, venue="okx", product="swap") == 14
            assert scheduler.read("Crypto", "ticker", "A", lambda: 13, venue="gate", product="spot") == 13
        finally:
            release.set()
        assert pending.result() == 12


def test_overview_plugin_replaces_all_sections_and_isolates_cache(monkeypatch):
    from app.data_providers import get_cached, set_cached
    set_cached("market_overview:indices", {"rows": [{"price": 999}], "timestamp": 1})
    plugin = SimpleNamespace(get_market_overview=Mock(side_effect=lambda key: [{"price": 10, "name": key}]))
    entry = SimpleNamespace(name="licensed", load=lambda: lambda route: plugin)
    monkeypatch.setattr(market_data_service, "entry_points", lambda group: [entry])
    configured = MarketDataService.configured('[{"market":"Overview","provider":"licensed"}]')
    monkeypatch.setattr(market_data, "_providers", configured._providers)
    monkeypatch.setattr(market_data, "namespace", configured.namespace)
    monkeypatch.setattr(global_market_data, "_overview_jobs", {})
    data = global_market_data.compute_market_overview()
    for key in ("indices", "forex", "crypto", "commodities"):
        assert data[key] == [{"price": 10, "name": key}]
    assert global_market_data.compute_market_overview() == data
    assert plugin.get_market_overview.call_count == 4
    assert get_cached("stock_indices") == data["indices"]


def _redis_worker(url, identity, barrier, results, live):
    import redis
    client = redis.Redis.from_url(url, decode_responses=True)
    cache = CacheManager()
    cache._client, cache._use_redis = client, True

    def fetch(symbols):
        generation = client.incr(identity)
        time.sleep(0.12)
        if live:
            if generation == 2:
                raise TimeoutError("Test provider unavailable")
            return {"A": {"last": generation, "quote_time": 1700000000}}
        return {symbols[0]: {"last": 100, "source": "partial"}}

    bind("CNStock", identity, fetch)
    if live:
        with request_priority(Priority.LIVE_DATA):
            for _ in range(3):
                index = barrier.wait(timeout=20)
                results.put(DataSourceFactory.get_tickers("CNStock", ["A", "B"] if index else ["B", "A"]))
        return
    barrier.wait(timeout=20)
    prices = equity_quotes.display_equity_prices("CNStock", ["A", "B"], timeout=4)
    results.put({s: p["price"] for s, p in prices.items()})


@pytest.mark.skipif(not os.getenv("QD_TEST_REDIS_URL"), reason="Requires disposable Redis")
@pytest.mark.parametrize("live", [False, True])
def test_separate_processes_share_partial_provider_batch(live):
    import redis
    url = os.environ["QD_TEST_REDIS_URL"]
    identity = "qa_" + uuid.uuid4().hex
    client = redis.Redis.from_url(url)
    ctx = multiprocessing.get_context("spawn")
    barrier, results = ctx.Barrier(2), ctx.Queue()
    workers = [ctx.Process(target=_redis_worker, args=(url, identity, barrier, results, live)) for _ in range(2)]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=35)
            assert worker.exitcode == 0
        if live:
            for generation in range(1, 4):
                expected = {} if generation == 2 else {"A": {"last": generation, "quote_time": 1700000000}}
                assert [results.get(timeout=1) for _ in workers] == [expected, expected]
            assert int(client.get(identity)) == 3
        else:
            assert [results.get(timeout=1) for _ in workers] == [{"A": 100}, {"A": 100}]
            assert int(client.get(identity)) == 1
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=2)
        client.delete(identity)


def test_live_batches_bypass_unavailable_redis_without_retrying_provider_failure(monkeypatch):
    cache = CacheManager()
    client = Mock()
    client.eval.side_effect = ConnectionError("No Redis")
    monkeypatch.setattr(cache, "_client", client)
    monkeypatch.setattr(cache, "_use_redis", True)
    adapter = bind("USStock", "outage", [{"A": {"last": 11}}, TimeoutError("Provider unavailable")])
    with request_priority(Priority.LIVE_DATA):
        assert DataSourceFactory.get_tickers("USStock", ["A"]) == {"A": {"last": 11}}
        assert DataSourceFactory.get_tickers("USStock", ["A"]) == {}
    assert adapter.get_tickers.call_count == 2
    adapter.get_ticker.assert_not_called()


@pytest.mark.skipif(not os.getenv("QD_TEST_REDIS_URL"), reason="Requires disposable Redis")
def test_rest_reuses_stream_and_cross_worker_cooldown(monkeypatch):
    import redis
    from app.services.market.quote_stream import QuoteSnapshotStore
    cache = CacheManager()
    client = redis.Redis.from_url(os.environ["QD_TEST_REDIS_URL"], decode_responses=True)
    monkeypatch.setattr(cache, "_client", client)
    monkeypatch.setattr(cache, "_use_redis", True)
    name = "qa_" + uuid.uuid4().hex
    adapter = bind("CNStock", name, RuntimeError("HTTP 429"))
    row = dict(asset_id=45, market="CNStock", symbol="A")
    store = QuoteSnapshotStore(client)
    store.write(store.key(row), dict(row, price=123, received_at_ms=int(time.time() * 1000)))
    assert quotes.get_price_map([row])[0]["price"] == 123
    adapter.get_tickers.assert_not_called()
    assert equity_quotes.display_equity_prices("CNStock", ["B"]) == {}
    market_scheduler._cooldown.clear()
    assert equity_quotes.display_equity_prices("CNStock", ["C"]) == {}
    adapter.get_tickers.assert_called_once_with(["B"])


@pytest.mark.skipif("qd_governance_test_" not in os.getenv("DATABASE_URL", ""), reason="Requires isolated SQL")
def test_catalog_batch_resolves_only_active_equities():
    from app.services.fundamental_sync import query
    ids = []
    rows = []
    try:
        for active in (1, 1, 0):
            symbol = "QA" + uuid.uuid4().hex[:7].upper()
            asset_id = query(
                "INSERT INTO qd_market_symbols(market,symbol,exchange,asset_class,is_active) "
                "VALUES('USStock',%s,'TEST','equity',%s) RETURNING asset_id", (symbol, active),
            )["asset_id"]
            ids.append(asset_id)
            rows.append(dict(market="USStock", symbol=symbol, asset_id=asset_id))
        adapter = bind("USStock", "catalog", lambda keys: {s: dict(last=12) for s in keys})
        result = {q["asset_id"]: q for q in quotes.get_price_map(rows)}
        assert [result[i]["price"] for i in ids] == [12, 12, 0]
        assert result[ids[0]]["source_exchange_id"] == "test"
        adapter.get_tickers.assert_called_once_with(sorted(r["symbol"] for r in rows[:2]))
    finally:
        for asset_id in ids:
            query("DELETE FROM qd_market_symbols WHERE asset_id=%s RETURNING id", (asset_id,))
            query("DELETE FROM qd_market_assets WHERE id=%s RETURNING id", (asset_id,))


def test_scanner_and_forced_portfolio_refresh_use_one_batch_each(monkeypatch):
    from app.data_providers.opportunities import fetch_local_stock_opportunity_prices
    from app.services.portfolio.pricing import fetch_price_map
    from app.data import market_symbols_seed
    monkeypatch.setattr(market_symbols_seed, "get_hot_symbols", lambda *args, **kwargs: [])
    adapter = bind("USStock", "scanner", lambda keys: {s: dict(last=7, changePercent=3) for s in keys})
    rows = fetch_local_stock_opportunity_prices("USStock", limit=10)
    assert len(rows) == 10 and rows[0]["change"] == 3
    keys = [("USStock", row["symbol"]) for row in rows]
    assert len(fetch_price_map(keys)) == 10
    adapter.get_tickers.assert_called_once()
    assert len(fetch_price_map(keys, force_refresh=True)) == 10
    assert adapter.get_tickers.call_count == 2
    adapter.get_ticker.assert_not_called()

def test_missing_batch_uses_one_stale_lookup_and_no_unbounded_retries(monkeypatch):
    adapter = bind("HKStock", "sparse", lambda _: {})
    cache = CacheManager()
    cache.set(quotes.quote_cache_key("HKStock", "00003", stale=True), {"price": 2}, 60)
    reads = []
    original = cache.get_many

    def inspect(keys):
        keys = list(keys)
        if any("WATCHLIST_QUOTE_STALE" in key for key in keys):
            reads.append(len(keys))
        return original(keys)

    monkeypatch.setattr(cache, "get_many", inspect)
    rows = [dict(market="HKStock", symbol=f"{i:05}") for i in range(202)]
    prices = quotes.get_price_map(rows)
    assert reads == [202]
    assert [len(call.args[0]) for call in adapter.get_tickers.call_args_list] == [100, 100, 2]
    assert [(q["symbol"], q["price"], q["stale"]) for q in prices if q["price"]] == [("00003", 2, True)]
    assert not sources.quotes({("HKStock", "00003")})
    adapter.get_ticker.assert_not_called()
