"""Exercise HK quote and daily fallback without requesting external services."""

from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from app.research import equity_collector as collector


NOW = datetime(2025, 11, 28, 9, 30, tzinfo=timezone.utc)
ZONE = ZoneInfo("Asia/Hong_Kong")


def _stamp(day, hour=1):
    return int(datetime(2025, 11, day, hour, 30, tzinfo=timezone.utc).timestamp())


def _response(**metadata):
    meta = {
        "exchangeName": "HKG", "symbol": "0700.HK", "currency": "HKD", "longName": "Example",
        "regularMarketPrice": 105, "regularMarketTime": _stamp(28, 8),
        "chartPreviousClose": 49, "previousClose": 51,
        **metadata,
    }
    quote = {
        "open": [95, 98, 102], "high": [98, 103, 109], "low": [90, 97, 100],
        "close": [96, 100, 104], "volume": [10, 20, 30],
    }
    result = {"meta": meta, "timestamp": [_stamp(26), _stamp(27), _stamp(28)], "indicators": {"quote": [quote]}}
    return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"chart": {"result": [result]}})


@pytest.mark.parametrize("wrong", [
    {"symbol": "0701.HK"}, {"currency": "USD"}, {"exchangeName": "NMS"}, {"currency": None},
])
def test_hk_chart_rejects_unverified_identity(wrong):
    def get(url, **kwargs):
        assert url == "https://query1.finance.yahoo.com/v8/finance/chart/0700.HK"
        assert kwargs["allow_redirects"] is False and kwargs["params"]["interval"] == "1d"
        return _response(**wrong)

    assert not collector._hk_daily_fallback("00700", http_get=get)


def _primary():
    return {
        "quote": {"symbol": "00700", "quote_time": _stamp(28, 8), "last": 210, "previousClose": 200,
                  "change": 10, "changePercent": 5},
        "daily": [dict(time=_stamp(day), open=190, high=215, low=185, close=close, volume=100)
                  for day, close in ((27, 200), (28, 210))],
    }


def _snapshot(monkeypatch, primary, *, chart=None):
    calls = []

    class Sources:
        def read(self, source, key, seconds, fn):
            dataset = key[0]
            if dataset == "hk_chart":
                calls.append(source)
                value = fn()
            else:
                value = primary.get(dataset)
            return value, {"status": "available" if value else "empty"}

    monkeypatch.setattr(collector, "utc", lambda: NOW)
    monkeypatch.setattr("requests.get", lambda *args, **kwargs: chart or _response())
    batch = collector._Batch("00700.HK", Sources())
    data, _ = collector._market_snapshot(batch, "HKStock", NOW, ZONE)
    return data, batch, calls


def test_complete_primary_pair_avoids_yahoo_chart(monkeypatch):
    data, batch, calls = _snapshot(monkeypatch, _primary())
    assert not calls and "hk_chart" not in batch.provenance
    assert data["price"]["source"] == "tencent" and data["price"]["price"] == 210
    assert [row["close"] for row in data["kline"]] == [200, 210]
    assert all(row["source"] == "tencent" and row["adjustment"] == "qfq" for row in data["kline"])


@pytest.mark.parametrize("failed", ["quote", "daily", "wrong_symbol", "both", "zero", "future", "missing_time"])
def test_incomplete_primary_switches_entire_pair_and_uses_prior_session_close(monkeypatch, failed):
    primary = _primary()
    if failed == "wrong_symbol":
        primary["quote"]["symbol"] = "00388"
    elif failed == "zero":
        primary["quote"]["last"] = 0
    elif failed == "future":
        primary["quote"]["quote_time"] = _stamp(29)
    elif failed == "missing_time":
        del primary["quote"]["quote_time"]
    elif failed == "both":
        primary.clear()
    else:
        del primary[failed]
    data, batch, calls = _snapshot(monkeypatch, primary)
    assert calls == ["yahoo"]
    for key in ("quote", "daily"):
        assert batch.provenance[key]["provider"] == "yahoo"
        assert batch.provenance[key]["primary"]["provider"] == "tencent"
        assert key not in batch.gaps
    assert all(row["source"] == "yahoo" and row["adjustment"] == "yahoo_close" for row in data["kline"])
    assert [row["close"] for row in data["kline"]] == [96, 100, 104]
    assert data["company"]["name"] == "Example" and data["company"]["source"] == "yahoo"
    price = data["price"]
    assert price["source"] == "yahoo" and price["price"] == 105
    assert price["previousClose"] == 100 and price["change"] == 5 and price["changePercent"] == 5


def test_missing_prior_session_never_uses_an_older_close(monkeypatch):
    chart = _response()
    chart.json()["chart"]["result"][0]["indicators"]["quote"][0]["close"][1] = None
    data, _, _ = _snapshot(monkeypatch, {}, chart=chart)
    assert [row["close"] for row in data["kline"]] == [96, 104]
    assert data["price"]["price"] == 105
    assert not {"previousClose", "change", "changePercent"}.intersection(data["price"])


def test_invalid_fallback_preserves_only_valid_primary_data(monkeypatch):
    primary = _primary()
    del primary["daily"]
    data, batch, calls = _snapshot(monkeypatch, primary, chart=_response(currency="USD"))
    assert calls == ["yahoo"] and "daily" in batch.gaps
    assert data["price"]["source"] == "tencent" and data["price"]["price"] == 210
    assert not data["kline"]
