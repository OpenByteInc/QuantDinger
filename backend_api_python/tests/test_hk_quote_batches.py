"""HK provider timestamps and bounded quote collection for large universes."""

from concurrent.futures import ThreadPoolExecutor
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

    monkeypatch.setattr(tencent.requests, "get", get)
    monkeypatch.setattr(tencent, "assert_fd_available", lambda *_: None)
    monkeypatch.setattr(tencent, "get_tencent_limiter", lambda: SimpleNamespace(wait=lambda: waits.append(1)))
    result = tencent.fetch_quotes(["HK00700", "HK00005", "HK00001", "HK00003", "hk00700"])
    assert set(result) == {"HK00700", "HK00005"}
    assert result["HK00005"][3] == "100"
    assert len(calls) == len(waits) == 1
    assert calls[0][0].endswith("q=hk00700,hk00005,hk00001,hk00003")
    assert calls[0][1]["timeout"] == 5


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
