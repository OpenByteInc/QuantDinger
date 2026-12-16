"""HK provider timestamps and bounded quote collection for large universes."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pandas as pd
import pytest
import requests

from app.data_sources import hk_stock, tencent
from app.data_sources.factory import DataSourceFactory
from app.services.strategy_runtime.price_freshness import filter_execution_prices


def parts(code="00700", timestamp="2026/11/30 11:50:10", price="355.8"):
    values = [""] * 35
    values[1:6] = ["Test", code, price, "350", "351"]
    values[30] = timestamp
    return values


@pytest.fixture(autouse=True)
def reset_cache(monkeypatch):
    monkeypatch.setattr(hk_stock.HKStockDataSource, "_quote_cache", {})
    monkeypatch.delenv("EQUITY_QUOTE_MAX_AGE_MINUTES", raising=False)


@pytest.mark.parametrize("stamp", [
    "2026/11/30 11:50:10", "20261130115010", "2026-11-30 11:50:10",
])
def test_hk_and_cn_timestamp_formats_preserve_provider_time(stamp):
    quote = tencent.parse_quote_to_ticker(parts(timestamp=stamp))
    assert quote["quote_time"] == pd.Timestamp("2026-11-30T03:50:10Z").timestamp()


@pytest.mark.parametrize("stamp", ["", "garbage", "2026/02/30 10:00:00", "11:50:10"])
def test_invalid_time_stays_unknown(stamp):
    assert tencent.parse_quote_to_ticker(parts(timestamp=stamp))["quote_time"] == 0
    assert tencent.parse_quote_to_ticker(parts()[:6])["quote_time"] == 0


def test_batch_response_identity_missing_and_unrequested_symbols(monkeypatch):
    body = '\n'.join([
        'v_sz000001="' + '~'.join(parts("000001", price="30")) + '";',
        'v_sh600000="' + '~'.join(parts("600001")) + '";',
        'v_hk00005="' + '~'.join(parts("00005", price="100")) + '";',
        'v_hk00700="' + '~'.join(parts()) + '";',
        'v_hk00001="' + '~'.join(parts("00002")) + '";',
        'v_hk00999="' + '~'.join(parts("00999")) + '";',
        'v_hk00003="";',
    ])
    calls, waits = [], []

    class Response:
        text = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            pass

    def get(url, **kwargs):
        calls.append((url, kwargs))
        return Response()

    monkeypatch.setattr(tencent, "public_get", get)
    monkeypatch.setattr(tencent, "assert_fd_available", lambda *_: None)
    monkeypatch.setattr(tencent, "get_tencent_limiter", lambda: SimpleNamespace(wait=lambda: waits.append(1)))
    result = tencent.fetch_quotes(["HK00700", "HK00005", "HK00001", "HK00003", "hk00700"])
    assert set(result) == {"HK00700", "HK00005"}
    assert result["HK00005"][3] == "100"
    assert len(calls) == len(waits) == 1
    assert calls[0][0].endswith("q=hk00700,hk00005,hk00001,hk00003")
    assert calls[0][1]["timeout"] == 5
    cn = tencent.fetch_quotes(["SZ000001", "SH600000"])
    assert list(cn) == ["SZ000001"] and cn["SZ000001"][3] == "30"
    with pytest.raises(ValueError):
        tencent.fetch_quotes(["SH600000/invalid"])


def test_manual_marks_group_cn_quotes_and_respect_bound_feeds(monkeypatch):
    from app.data_sources import cn_stock
    from app.services.asset_overview import sources
    from app.services.market import quotes
    monkeypatch.setattr(quotes._market_cache, "get", lambda *_: None)
    monkeypatch.setattr(quotes._market_cache, "set", lambda *_: None)
    from app.services.market_data_service import market_data
    calls = []

    def fetch(codes):
        calls.append(codes)
        return {"SZ000001": parts("000001", price="30"), "SH600000": parts("600000", price="29")}

    monkeypatch.setattr(cn_stock, "fetch_quotes", fetch)
    monkeypatch.setattr(market_data, "prefix", lambda *_: "")
    keys = {("CNStock", "000001"), ("CNStock", "600000.SH")}
    result = sources.quotes(keys)
    assert calls == [["SZ000001", "SH600000"]]
    assert result["CNStock", "000001"]["price"] == 30
    assert result["CNStock", "600000.SH"]["price"] == 29
    assert result["CNStock", "000001"]["at"] == pd.Timestamp("2026-11-30T03:50:10Z").timestamp()
    monkeypatch.setattr(market_data, "prefix", lambda *_: "provider")
    bound = []
    def provider(market, symbols):
        bound.append((market, symbols))
        return {symbol: dict(last=10, source="provider") for symbol in symbols}

    monkeypatch.setattr(DataSourceFactory, "get_tickers", provider)
    monkeypatch.setattr(sources, "portfolio_quote", lambda *_: pytest.fail("unexpected single"))
    assert sources.quotes(keys)["CNStock", "000001"]["price"] == 10
    assert bound == [("CNStock", ["000001", "600000.SH"])]
    assert len(calls) == 1


def test_slow_benchmarks_never_block_or_starve_interactive_marks(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from app.services.asset_overview import sources
    from app.services.market_data_service import market_data

    calls, release, started = [], Event(), Event()

    def fetch(market, symbol):
        calls.append(symbol)
        if symbol == "BTC/USDT":
            started.set()
            assert release.wait(5)
        return dict(price=10, source="provider")

    monkeypatch.setattr(sources, "_benchmark_jobs", {})
    monkeypatch.setattr(sources, "portfolio_quote", fetch)
    monkeypatch.setattr(market_data, "prefix", lambda *_: "")
    key = ("USStock", "AAPL")
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            first = pool.submit(sources.quotes, {key}, benchmark_wait=0)
            assert started.wait(2)
            assert first.result(timeout=1)[key]["price"] == 10
            for _ in range(4):
                assert sources.quotes({key}, benchmark_wait=0)[key]["price"] == 10
            assert sources.quotes({key}) == {key: dict(price=10, source="provider", at=None)}
        finally:
            release.set()
    assert sources.quotes(set(), benchmark_wait=2).keys() == sources._BENCHMARKS
    assert calls.count("BTC/USDT") == calls.count("SPY") == 1
    assert sources.quotes({("USStock", "SPY")}, benchmark_wait=0)["USStock", "SPY"]["price"] == 10
    assert calls.count("SPY") == 2


def test_equities_share_fresh_marks_across_watchlist_collector_and_portfolio(monkeypatch):
    from app.services.asset_overview import sources
    from app.services.market import quotes
    from app.services.market.quote_collector import WatchlistQuoteCollector

    cache, calls, written = {}, [], {}
    monkeypatch.setattr(quotes._market_cache, "get", cache.get)
    monkeypatch.setattr(quotes._market_cache, "set", lambda key, value, ttl: cache.update({key: value}))
    monkeypatch.setattr(quotes.market_data, "prefix", lambda *_: "")
    monkeypatch.setattr(quotes, "active_product_contexts", lambda ids: {i: [dict(market_type="spot")] for i in ids})
    monkeypatch.setattr(quotes, "get_single_price", lambda *a, **kw: pytest.fail("single request"))

    def batch(market, symbols):
        calls.append((market, sorted(symbols)))
        return {s: dict(last=11, quote_time=1234567890, quote_source="tencent:quote") for s in symbols}

    monkeypatch.setattr(DataSourceFactory, "get_tickers", batch)
    rows = [dict(market=m, symbol=s, asset_id=i+1) for i, (m, s) in enumerate([
        ("CNStock", "000001"), ("CNStock", "600036"), ("HKStock", "00700"), ("HKStock", "00005"),
    ])]
    results = quotes.get_price_map(rows)
    assert {x["asset_id"] for x in results} == {1, 2, 3, 4}
    assert all(x["price"] == 11 and x["event_at_ms"] == 1234567890000 for x in results)
    expected = [("CNStock", ["000001", "600036"]), ("HKStock", ["00005", "00700"])]
    assert sorted(calls) == expected
    marks = sources.quotes({(r["market"], r["symbol"]) for r in rows})
    assert len(marks) == 4 and marks["CNStock", "000001"]["at"] == 1234567890
    assert len(calls) == 2
    calls.clear()
    cache.clear()
    store = SimpleNamespace(active=lambda: dict(enumerate(rows)), write=lambda key, value: written.update({key: value}))
    collector = WatchlistQuoteCollector(store=store)
    with ThreadPoolExecutor(2) as pool:
        collector._pools = {"other": pool}
        collector.tick()
        assert len({future for _, future in collector._pending.values()}) == 2
        for _, future in collector._pending.values():
            future.result(timeout=2)
        collector.tick()
    assert len(written) == 4 and sorted(calls) == expected
    assert all(written[i]["asset_id"] == i + 1 for i in range(4))


def test_equity_batch_partial_failure_preserves_identity_without_retry_fanout(monkeypatch):
    from app.services.market import quotes
    monkeypatch.setattr(quotes.market_data, "prefix", lambda *_: "")
    monkeypatch.setattr(quotes._market_cache, "get", lambda *_: None)
    monkeypatch.setattr(quotes._market_cache, "set", lambda *_: None)
    monkeypatch.setattr(DataSourceFactory, "get_tickers", lambda *a: {"000001": dict(last=11)})
    monkeypatch.setattr(quotes, "get_single_price", lambda *a, **kw: pytest.fail("single retry"))
    rows = [dict(market="CNStock", symbol=s) for s in ["000001", "600036"]]
    result = quotes.get_price_map(rows)
    assert {r["symbol"]: r["price"] for r in result} == {"000001": 11, "600036": 0}
    assert not quotes.batch_equity(dict(rows[0], instrument_id="qualified"))
    monkeypatch.setattr(quotes.market_data, "prefix", lambda *_: "bound")
    assert quotes.batch_equity(rows[0])


def test_702_quotes_use_eight_batches_through_factory(monkeypatch):
    calls = []

    def fetch(codes):
        calls.append(codes)
        return {code: parts(code[2:]) for code in codes}

    monkeypatch.setattr(hk_stock, "fetch_quotes", fetch)
    monkeypatch.setattr(hk_stock, "fetch_quote", lambda *_: pytest.fail("single-symbol fallback"))
    symbols = [f"{number:05d}.HK" for number in range(1, 703)]
    quotes = DataSourceFactory.get_tickers("HKStock", symbols)
    assert len(quotes) == 702
    assert [len(batch) for batch in calls] == [100] * 7 + [2]
    assert all(quote["quote_time"] > 0 for quote in quotes.values())
    assert quotes["00001.HK"]["symbol"] == "HK00001"


def test_missing_quotes_do_not_expand_into_single_requests(monkeypatch):
    calls = []

    def fetch(codes):
        calls.append(codes)
        return {"HK00700": parts()}

    monkeypatch.setattr(hk_stock, "fetch_quotes", fetch)
    monkeypatch.setattr(hk_stock, "fetch_quote", lambda *_: pytest.fail("single-symbol fallback"))
    result = DataSourceFactory.get_tickers("HKStock", ["00700.HK", "00005.HK"])
    assert len(calls) == 1
    assert result["00700.HK"]["last"] == 355.8
    assert result["00005.HK"]["last"] == 0


def test_failed_batch_preserves_completed_batch_and_stops_fanout(monkeypatch):
    calls = []

    def fetch(codes):
        calls.append(codes)
        if len(calls) == 2:
            raise requests.Timeout()
        return {code: parts(code[2:]) for code in codes}

    monkeypatch.setattr(hk_stock, "fetch_quotes", fetch)
    monkeypatch.setattr(hk_stock, "fetch_quote", lambda *_: pytest.fail("single-symbol fallback"))
    result = DataSourceFactory.get_tickers("HKStock", [f"{i:05d}.HK" for i in range(1, 703)])
    assert len(calls) == 2
    assert sum(quote["last"] > 0 for quote in result.values()) == 100


def test_cache_shared_across_instances_preserves_observation_and_expires(monkeypatch):
    clock, calls = [100.0], []
    monkeypatch.setattr(hk_stock.time, "monotonic", lambda: clock[0])

    def fetch(codes):
        calls.append(codes)
        return {code: parts(code[2:]) for code in codes}

    monkeypatch.setattr(hk_stock, "fetch_quotes", fetch)
    first = hk_stock.HKStockDataSource().get_tickers(["700", "00700.HK"])
    assert calls == [["HK00700"]]
    first["700"]["last"] = 1
    clock[0] += 14
    again = hk_stock.HKStockDataSource().get_tickers(["00700.HK"])["00700.HK"]
    assert len(calls) == 1
    assert again["last"] == 355.8
    assert again["quote_time"] == first["00700.HK"]["quote_time"]
    clock[0] += 2
    hk_stock.HKStockDataSource().get_tickers(["00700.HK"])
    assert len(calls) == 2


def test_concurrent_consumers_share_one_batch(monkeypatch):
    calls = []

    def fetch(codes):
        calls.append(codes)
        return {code: parts(code[2:]) for code in codes}

    monkeypatch.setattr(hk_stock, "fetch_quotes", fetch)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: hk_stock.HKStockDataSource().get_tickers(["00700.HK"]), range(4)))
    assert len(calls) == 1
    assert all(result["00700.HK"]["last"] == 355.8 for result in results)


def test_partial_batch_debounces_only_missing_rows_and_retries_after_expiry(monkeypatch):
    clock, calls = [0.0], []
    monkeypatch.setattr(hk_stock.time, "monotonic", lambda: clock[0])

    def fetch(codes):
        calls.append(codes)
        return {codes[0]: parts(codes[0][2:])}

    monkeypatch.setattr(hk_stock, "fetch_quotes", fetch)
    source = hk_stock.HKStockDataSource()
    symbols = ["00700", "00005"]
    assert source.get_tickers(symbols)["00005"]["last"] == 0
    assert source.get_tickers(symbols)["00005"]["last"] == 0
    assert len(calls) == 1
    clock[0] += 2.1
    assert source.get_tickers(symbols)["00005"]["last"] > 0
    assert calls[-1] == ["HK00005"]


def test_completed_chunk_visible_during_slow_universe_scan(monkeypatch):
    started, release = Event(), Event()

    def fetch(codes):
        if codes == ["HK00101"]:
            started.set()
            assert release.wait(5)
        return {code: parts(code[2:]) for code in codes}

    monkeypatch.setattr(hk_stock, "fetch_quotes", fetch)
    source = hk_stock.HKStockDataSource()
    with ThreadPoolExecutor(max_workers=2) as pool:
        scan = pool.submit(source.get_tickers, [str(i) for i in range(1, 102)])
        try:
            assert started.wait(3)
            hit = pool.submit(source.get_tickers, ["00001"])
            assert hit.result(timeout=1)["00001"]["last"] == 355.8
        finally:
            release.set()
        assert len(scan.result()) == 101


def test_parsed_hk_quote_passes_freshness_but_old_or_unknown_time_does_not():
    key = "HKStock:00700.HK"
    now = pd.Timestamp("2026-11-30T03:51:00Z")
    for stamp, accepted in [("2026/11/30 11:50:10", True), ("2026/11/30 11:30:00", False), ("", False)]:
        quote = hk_stock.HKStockDataSource._quote_from_parts("HK00700", parts(timestamp=stamp))
        result = filter_execution_prices({key: quote["last"]}, {key: quote}, now=now, execution_mode="live")
        assert bool(result) is accepted


def test_unknown_time_is_retried_and_runtime_recovers(monkeypatch):
    from app.services.trading_executor import TradingExecutor
    from app.services.strategy_runtime.price_freshness import daily_signal_wait_reason

    timestamp = [""]
    monkeypatch.setattr(hk_stock, "fetch_quotes", lambda codes: {
        code: parts(code[2:], timestamp=timestamp[0]) for code in codes
    })
    members = [{"key": "HKStock:00700.HK", "market": "HKStock", "symbol": "00700.HK"}]
    now = pd.Timestamp("2026-11-30T03:51:00Z")
    quotes = {}
    prices = TradingExecutor._live_prices(members, equity_quotes=quotes)
    accepted = filter_execution_prices(prices, quotes, now=now, execution_mode="live")
    reason = daily_signal_wait_reason(members, accepted, {}, clock=1, max_age=960, quotes=quotes, now=now)
    assert "1/1" in reason and "age=unknown" in reason
    timestamp[0] = "2026/11/30 11:50:10"
    prices = TradingExecutor._live_prices(members, equity_quotes=quotes)
    accepted = filter_execution_prices(prices, quotes, now=now, execution_mode="live")
    assert accepted == {"HKStock:00700.HK": 355.8}
    assert daily_signal_wait_reason(members, accepted, {"HKStock:00700.HK": 1},
                                    clock=1, max_age=960, quotes=quotes, now=now) == ""
