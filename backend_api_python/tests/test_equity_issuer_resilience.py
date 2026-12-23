"""Replay incomplete public feeds and cold professional analysis requests offline."""

import inspect
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from flask import Flask, g

from app.data_providers import asset_events
from app.professional_report.research_note import _margin_path, _valuation_check
from app.professional_report.snapshot import build_evidence_snapshot
from app.research import equity_client, equity_collector as collector
from app.routes import fast_analysis


NOW = datetime(2026, 12, 21, 8, tzinfo=timezone.utc)


@pytest.mark.parametrize("currency,earnings,expected", [
    ("CNY", 237877696, 162.55), (None, 237877696, None), ("HKD", 237877696, None),
    ("CNY", 0, None), ("CNY", -120, None),
])
def test_provider_pe_is_not_a_new_market_cap_calculation(currency, earnings, expected):
    current = {"category": "fundamental", "as_of": "2026-12-21", "currency": "CNY"}
    rows = [
        {**current, "metric": "pe_ratio", "as_of": "2026-11-22", "value": 165.17641548},
        {**current, "metric": "market_cap", "value": 38667026432},
        {**current, "metric": "net_income_ttm", "value": earnings, "currency": currency},
    ]
    assert _valuation_check(rows[:-1]) is None
    check = _valuation_check(rows)
    assert check["provider_as_of"] == "2026-11-22"
    assert check["provider_pe"] == 165.17641548
    assert check["market_cap_as_of"] == "2026-12-21"
    assert check["comparable_pe"] == expected


def test_margin_path_distinguishes_net_change_from_consecutive_declines():
    quarters = [{"unit": "income_comparison", "period_end": end,
                 "value": {"period_type": "quarterly", "net_margin_pct": margin}}
                for end, margin in zip(["2025-12-27", "2026-03-28", "2026-06-27", "2026-09-26"],
                                       [29.2836, 26.6027, 27.2252, 26.8272])]
    annual = {**quarters[-1], "value": {"period_type": "annual", "net_margin_pct": 27.6035}}
    path = _margin_path([annual, *reversed(quarters)])
    assert list(path["net_margin_pct_by_period_end"].values()) == ["29.28%", "26.60%", "27.23%", "26.83%"]
    assert path["changes_in_percentage_points"] == [-2.6809, 0.6225, -0.398]
    assert path["direction"] == "mixed_or_flat"
    assert _margin_path(quarters[:2])["direction"] == "falling"
    assert _margin_path(quarters[1:3])["direction"] == "rising"
    assert _margin_path([quarters[0], quarters[-1]]) is None


@pytest.mark.parametrize("states,expected", [
    (["pending"] * 4 + ["ready"], "b" * 64), (["partial"], "b" * 64),
    (["unavailable"], None), (["pending"] * 6, None),
])
def test_cold_report_joins_collection_before_calling_model_once(monkeypatch, states, expected):
    requests, calls = list(states), []

    def read(market, symbol, snapshot, *, refresh):
        assert refresh and not snapshot
        status = requests.pop(0)
        return {"status": status, "data": {"research_evidence": {"id": "b" * 64}, "news": [{"title": "event"}]}}

    def analyze(**kwargs):
        calls.append(kwargs.get("equity_snapshot_id"))
        return {"professional_report": {"schema_version": "professional_report_v1"}}

    monkeypatch.setattr(equity_client, "enabled", lambda *a: True)
    monkeypatch.setattr(equity_client, "read", lambda *a: {"status": "pending"})
    monkeypatch.setattr(equity_client, "_read", read)
    monkeypatch.setattr(equity_client, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *a, **kw: True)
    monkeypatch.setattr(fast_analysis, "release_inflight", lambda *a: None)
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", lambda: SimpleNamespace(analyze=analyze))
    args = {"market": "HKStock", "symbol": "09636", "response_contract": "professional_report_v1",
            "use_equity_context": True}
    with Flask(__name__).test_request_context(json=args):
        g.user_id = 9
        assert inspect.unwrap(fast_analysis.analyze)().get_json()["code"] == 1
    assert calls == [expected] and not requests


def test_duplicate_submission_does_not_unlock_running_report(monkeypatch):
    releases = []
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *a, **kw: False)
    monkeypatch.setattr(fast_analysis, "release_inflight", releases.append)
    with Flask(__name__).test_request_context(json={
            "market": "USStock", "symbol": "NVDA", "response_contract": "professional_report_v1",
            "prefer_background": True}):
        g.user_id = 9
        assert inspect.unwrap(fast_analysis.analyze)()[1] == 429
    assert releases == []


def test_report_status_only_exposes_owners_envelope(monkeypatch):
    from app.services import analysis_memory
    from contextlib import nullcontext

    state = {"task_status": "processing", "raw_result": {
        "professional_report": {"schema_version": "professional_report_v1"},
        "ai_usage": {"charged_credits": "7.5"}, "memory_id": 1234, "private_data": "hidden"}}
    queries = []
    cur = SimpleNamespace(execute=lambda sql, params: queries.append((sql, params)),
                          fetchone=lambda: state if queries[-1][1] == (77, 9) else None, close=lambda: None)
    monkeypatch.setattr(analysis_memory, "get_db_connection", lambda: nullcontext(SimpleNamespace(cursor=lambda: cur)))
    method = analysis_memory.AnalysisMemory.professional_task
    monkeypatch.setattr(fast_analysis, "get_analysis_memory", lambda: SimpleNamespace(
        professional_task=lambda *a: method(None, *a)))
    with Flask(__name__).test_request_context():
        poll = inspect.unwrap(fast_analysis.professional_task)
        g.user_id = 9
        assert poll(77).get_json()["data"] == {"status": "processing", "task_id": 77}
        assert "WHERE id = %s AND user_id = %s" in queries[-1][0]
        state["task_status"] = "completed"
        body = poll(77).get_json()["data"]
        assert "private_data" not in body and body["runtime"]["memory_id"] == 77
        assert body["ai_usage"]["charged_credits"] == "7.5"
        g.user_id = 10
        assert poll(77).get_json()["data"] is None


@pytest.mark.parametrize("symbol,qualified", [("NVDA", "NVDA.OQ"), ("BRK-B", "BRK.B.N"), ("SPY", "SPY.AM")])
@pytest.mark.parametrize("fault", ["none", "wrong_identity", "wrong_history", "primary"])
def test_us_daily_only_for_identified_instrument(monkeypatch, symbol, qualified, fault):
    calls = []
    rows = [["2011-06-02", 1, 1, 1, 1, 1], ["2026-12-18", 137.69, 141.22, 141.72, 134.57, 380979974],
            ["2026-12-21", 142, 143, 144, 141, 20], ["junk"]]

    def chart(code, count):
        calls.append((code, count))
        wrong = fault == ("wrong_identity" if count == 1 else "wrong_history")
        return {"qt": {"us" + code: ["delay", "Issuer", "OTHER.OQ" if wrong else qualified]},
                "day": rows}

    class Feeds:
        def read(self, source, key, seconds, fn):
            if source == "tencent":
                result = fn()
            elif key[0] == "daily" and fault == "primary":
                result = [dict(time=1797552000, open=1, high=1, low=1, close=1, volume=10)]
            else:
                result = None
            return result, {"status": "available" if result else "failed"}

    monkeypatch.setattr(collector, "_us_chart", chart)
    monkeypatch.setattr(collector, "utc", lambda: NOW)
    batch = collector._Batch(symbol, Feeds())
    data, _ = collector._market_snapshot(batch, "USStock", NOW, ZoneInfo("America/New_York"))
    if fault == "primary":
        assert not calls and data["kline"][0]["source"] == "yahoo"
    elif fault != "none":
        assert not data["kline"]
    else:
        assert calls == [(symbol.replace("-", "."), 1), (qualified, 180)]
        assert len(data["kline"]) == 1 and data["kline"][0]["session"] == "2026-12-18"
        assert data["kline"][0]["close"] == 141.22 and data["kline"][0]["high"] == 141.72
        assert batch.provenance["daily"]["primary"]["status"] == "failed" and "daily" not in batch.gaps
        data["research_evidence"] = {"id": "a" * 64}
        price = equity_client.analysis_data({"status": "partial", "data": data})["price"]
        assert price["basis"] == "daily_close" and price["source"] == "tencent" and price["stale"]


@pytest.mark.parametrize("market,symbol", [("HKStock", "09636.HK"), ("USStock", "NVDA")])
@pytest.mark.parametrize("currency", [None, "CNY", "USD"])
def test_financial_currency_never_borrowed_from_listing(market, symbol, currency):
    period = {"income_statement": {"total_revenue": 1289950000}}
    data = {"market": market, "symbol": symbol, "timeframe": "1D", "fundamental": {
        "financial_currency": currency, "financial_statements": {"latest_report": period}}}
    snapshot = build_evidence_snapshot(data)
    metric = next(row for row in snapshot["observations"] if row["metric"].endswith(".total_revenue"))
    assert metric["currency"] == currency


def test_secondary_search_requires_attributed_titles_and_publisher_links():
    story = {"title": "九方智投控股回购", "date": "2026-12-18 18:13:00",
             "url": "https://finance.eastmoney.com/a/202612183960251258.html"}
    payload = {"result": {"cmsArticleWebOld": [
        story, dict(story, title="无关公司", content="九方智投"),
        dict(story, url="https://finance.eastmoney.com.evil.test/a/1.html")]}}

    def get(url, **kwargs):
        assert json.loads(kwargs["params"]["param"])["keyword"] == "九方智投"
        assert not kwargs["allow_redirects"]
        body = ("cb(" + json.dumps(payload) + ")").encode()
        return SimpleNamespace(content=body, raise_for_status=lambda: None)

    result = asset_events.fetch_issuer_news("HKStock", "09636.HK", "九方智投控股有限公司",
                                            http=SimpleNamespace(get=get))
    assert len(result) == 1 and result[0]["datetime"] == "2026-12-18T10:13:00Z"
    assert result[0]["evidence_depth"] == "headline" and not result[0]["summary"]


@pytest.mark.parametrize("provider,feed", [("rss", "news"), ("rss", "news_snippets"), ("eastmoney", "issuer_news")])
def test_news_keeps_publication_time_on_outage_only(monkeypatch, provider, feed):
    monkeypatch.setenv("RESEARCH_SOURCES", provider)
    clock = [0]
    monkeypatch.setattr(collector, "monotonic", lambda: clock[0])
    service = collector.Sources()
    key = (feed, "09636.HK")
    original = [{"datetime": "2026-12-18T10:13:00Z", "url": "https://example.org/story"},
                {"datetime": "2026-12-10T10:13:00Z", "url": "https://example.org/old"}]

    def offline():
        raise TimeoutError()

    _, meta = service.read(provider, key, 300, lambda: original)
    clock[0] = 301
    items, error = service.read(provider, key, 300, offline)
    assert error["status"] == "failed" and error["cached_at"] == meta["observed_at"]
    assert [row["datetime"] for row in collector._events(items, NOW, 7)] == [original[0]["datetime"]]
    assert service.read(provider, key, 300, offline)[1]["status"] == "cooldown"
    assert not service.read(provider, (feed, "00700.HK"), 300, offline)[0]
    clock[0] = 87000
    assert not service.read(provider, key, 300, offline)[0]
    clock[0] += 1000
    service.read(provider, key, 300, lambda: original)
    clock[0] += 301
    assert service.read(provider, key, 300, list)[1]["status"] == "empty"
    clock[0] += 301
    assert not service.read(provider, key, 300, offline)[0]
    monkeypatch.setenv("RESEARCH_SOURCES", "")
    assert service.read(provider, key, 300, offline) == (None, {"status": "disabled"})
