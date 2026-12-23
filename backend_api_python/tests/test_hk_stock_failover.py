from types import SimpleNamespace

import pytest
import requests

from app.data_sources import hk_stock, rate_limiter, tencent


@pytest.fixture(autouse=True)
def reset(monkeypatch):
    monkeypatch.setattr(hk_stock.HKStockDataSource, "_tencent_blocked_until", 0)
    monkeypatch.setattr(hk_stock, "fetch_twelvedata_klines", lambda **kw: [])
    monkeypatch.setattr(tencent, "get_tencent_limiter", lambda: SimpleNamespace(wait=lambda: None))
    monkeypatch.setattr(rate_limiter, "time", SimpleNamespace(sleep=lambda _: None))


def _response(status):
    response = requests.Response()
    response.status_code = status
    response.url = "https://example.org/private-query"
    response._content_consumed = True
    response._content = b'{}'
    return response


@pytest.mark.parametrize("status", [429, 501, 403])
def test_blocked_tencent_falls_back_and_cools_down_across_symbols(monkeypatch, caplog, status):
    calls = []
    def blocked(url, **kw):
        calls.append(kw)
        return _response(status)
    rows = [{"time": 1795600000, "open": 10, "high": 11, "low": 9, "close": 10, "volume": 100}]
    monkeypatch.setattr(tencent, "public_get", blocked)
    monkeypatch.setattr(hk_stock, "fetch_yfinance_klines", lambda **kw: rows)
    source = hk_stock.HKStockDataSource()
    assert source.get_kline("00700", "1D", 10) == rows
    assert source.get_kline("00005", "1D", 10) == rows
    assert len(calls) == 1
    assert f"HTTP {status}" in caplog.text
    assert "private-query" not in caplog.text


@pytest.mark.parametrize("symbol,status", [("hk00700", 503), ("SH600519", 403)])
def test_other_tencent_failures_keep_existing_retries(monkeypatch, caplog, symbol, status):
    responses = [_response(status), _response(status), _response(200)]
    monkeypatch.setattr(tencent, "public_get", lambda *a, **kw: responses.pop(0))
    assert tencent.fetch_kline(symbol, "day", 30) == []
    assert not responses
    assert "private-query" not in caplog.text


def test_provider_timeout_falls_through_but_is_not_global_symbol_ban(monkeypatch):
    calls = []
    def timeout(**kw):
        calls.append(kw)
        raise requests.Timeout("timed out")
    monkeypatch.setattr(hk_stock, "fetch_kline", timeout)
    monkeypatch.setattr(hk_stock, "fetch_yfinance_klines", lambda **kw: [])
    for symbol in ("00700", "00005"):
        with pytest.raises(requests.Timeout):
            hk_stock.HKStockDataSource().get_kline(symbol, "1D", 10)
    assert len(calls) == 2


def test_primary_failure_can_recover_from_tencent(monkeypatch):
    def failed(**kw):
        raise requests.Timeout()
    monkeypatch.setattr(hk_stock, "fetch_twelvedata_klines", failed)
    monkeypatch.setattr(hk_stock, "fetch_kline", lambda **kw: [["2026-11-25", "10", "11", "12", "9", "100"]])
    monkeypatch.setattr(hk_stock, "fetch_yfinance_klines", lambda **kw: pytest.fail("unexpected fallback"))
    assert hk_stock.HKStockDataSource().get_kline("00700", "1D", 10)
