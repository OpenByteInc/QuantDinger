"""Cold market cards should not inherit a stalled provider's latency."""

from threading import Event

import pandas as pd

from app.data_providers import indices
from app.services import global_market_data as overview


def test_market_sections_return_early_and_complete_without_another_upstream_call(monkeypatch):
    started, release = Event(), Event()
    calls, cache, jobs = [], {}, {}

    def slow():
        calls.append("forex")
        started.set()
        assert release.wait(3)
        return [{"price": 2}]

    def cached(key, fetch, **kwargs):
        cache[key] = fetch()
        return cache[key]

    monkeypatch.setattr(overview, "_overview_jobs", jobs)
    monkeypatch.setattr(overview, "_OVERVIEW_WAIT", 0.15)
    monkeypatch.setattr(overview, "get_cached", cache.get)
    monkeypatch.setattr(overview, "set_cached", lambda key, data, ttl: cache.update({key: data}))
    monkeypatch.setattr(overview, "cached_or_compute", cached)
    monkeypatch.setattr(overview, "fetch_forex_pairs", slow)
    for name in ("fetch_stock_indices", "fetch_crypto_prices", "fetch_commodities"):
        monkeypatch.setattr(overview, name, lambda: [{"price": 1}])
    try:
        result = overview.compute_market_overview()
        assert started.is_set() and result["indices"] == [{"price": 1}] and not result["forex"]
        assert "forex_pairs" not in cache and not jobs["forex"].done()
        assert overview.compute_market_overview()["crypto"] == [{"price": 1}]
        assert calls == ["forex"]
    finally:
        release.set()
    jobs["forex"].result(timeout=2)
    assert overview.compute_market_overview()["forex"] == [{"price": 2}]
    assert calls == ["forex"]


def test_failed_sections_back_off_without_caching_zero_prices(monkeypatch):
    calls, cache = [], {}
    monkeypatch.setattr(overview, "_overview_jobs", {})
    monkeypatch.setattr(overview, "get_cached", cache.get)
    monkeypatch.setattr(overview, "set_cached", lambda key, data, ttl: cache.update({key: data}))
    monkeypatch.setattr(overview, "cached_or_compute", lambda key, *args, **kwargs: calls.append(key))
    assert overview.compute_market_overview()["timestamp"] == 0
    assert not overview.compute_market_overview()["indices"]
    assert len(calls) == 4 and all(k.endswith(":retry") for k in cache)
    overview.compute_market_overview(force=True)
    assert len(calls) == 8


def test_index_history_grouped_once_handles_partial_and_unaligned_closes(monkeypatch):
    import yfinance
    calls = []
    first, second = [row["symbol"] for row in indices.INDICES[:2]]

    def download(symbols, **kwargs):
        calls.append(symbols)
        return pd.DataFrame({(first, "Close"): [10, None, 11], (second, "Close"): [None, 5, None]})

    monkeypatch.setattr(yfinance, "download", download)
    rows = indices.fetch_stock_indices()
    assert calls == [[row["symbol"] for row in indices.INDICES]]
    assert rows[0]["price"] == 11 and rows[0]["change"] == 10
    assert rows[1]["price"] == 5 and rows[1]["change"] == 0
    assert rows[2]["price"] == 0
