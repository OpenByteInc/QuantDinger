"""Offline checks for the isolated equity daily window and exchange-local event dates."""

import inspect
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from flask import Flask, g

from app.research import equity_collector as collector
from app.research.equity_context import card, completed_tail, professional_bars, window
from app.routes import ai_chat, fast_analysis
from app.services.ai_market_query import compute_technical_evidence


NOW = datetime(2025, 11, 28, 18, 15, tzinfo=timezone.utc)


def equity(market, symbol, tail):
    bars = []
    for i in reversed(range(205)):
        stamp = NOW - timedelta(days=i, hours=13 if market == "HKStock" else 2)
        bars.append(dict(time=int(stamp.timestamp()), open=10, high=11, low=9, close=10, volume=100))
    rows, missing = window(market, bars, 120, NOW)
    assert not missing
    gap = rows.pop(-tail - 1)
    return {"market": market, "symbol": symbol, "kline": rows,
            "research_evidence": {"status": "ready", "missing_sessions": [gap["session"]], "id": "1" * 64}}


@pytest.mark.parametrize("explicit,observations,selected", [
    (False, ["stale", "ready"], "b"),
    (False, ["stale", "stale", "partial"], "b"),
    (False, ["stale", "unavailable"], "a"),
    (False, ["stale"] * 7, "a"),
    (True, ["stale"], "a"),
    (False, ["ready"], "b"),
])
def test_report_uses_refreshed_news_before_pinning(monkeypatch, explicit, observations, selected):
    client = fast_analysis.equity_client
    pending = list(observations)
    calls = []
    market, symbol = "HKStock", "09636.HK"
    stale_id, current_id = "a" * 64, "b" * 64

    def read(self, url, **kwargs):
        status = pending.pop(0)
        params = kwargs["json"]
        assert (params["market"], params["symbol"]) == (market, symbol)
        assert params.get("snapshot_id") == (stale_id if explicit else None)
        payload = {"status": status}
        if status != "unavailable":
            fresh = status != "stale"
            payload["data"] = {
                "symbol": symbol, "market": market, "news": [{"headline": "Issuer repurchase"}] if fresh else [],
                "research_evidence": {"status": status, "id": current_id if fresh else stale_id},
            }
        return SimpleNamespace(status_code=200, json=lambda: payload)

    monkeypatch.setattr(client, "enabled", lambda *a: True)
    monkeypatch.setenv("EQUITY_RESEARCH_URL", "http://reader.invalid")
    monkeypatch.setattr(client, "credential", lambda *a: "test")
    monkeypatch.setattr(client.requests.Session, "post", read)
    monkeypatch.setattr(client, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *a, **kw: True)
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", lambda: None)
    monkeypatch.setattr(fast_analysis, "get_analysis_memory", lambda: SimpleNamespace(create_pending_task=lambda **kw: 42))
    monkeypatch.setattr(fast_analysis, "start_async_analysis_task", lambda *a, **kw: calls.append(kw))
    args = {"market": market, "symbol": "09636", "response_contract": "professional_report_v1",
            "use_equity_context": True, "async_submit": True}
    if explicit:
        args["equity_snapshot_id"] = stale_id
    with Flask(__name__).test_request_context(json=args):
        g.user_id = 9
        assert inspect.unwrap(fast_analysis.analyze)().get_json()["code"] == 1
        assert calls == [{"equity_snapshot_id": selected * 64, "professional_report": True}]
        pinned = client.read(market, symbol, "professional", selected * 64)
        assert bool(pinned["data"]["news"]) == (selected == "b")
        assert not pending


@pytest.mark.parametrize("market,symbol", [("USStock", "AAPL"), ("HKStock", "00700.HK")])
@pytest.mark.parametrize("tail", [0, 19, 20, 59, 60, 119])
def test_professional_uses_real_observations_across_gaps_before_billing(monkeypatch, market, symbol, tail):
    data = equity(market, symbol, tail)
    data["research_evidence"]["available_at"] = NOW.isoformat()
    assert len(completed_tail(data)) == tail
    assert card(data)["sessions"] == len(professional_bars(data)) == 119
    assert len(data["kline"]) == 119
    monkeypatch.setattr(fast_analysis.equity_client, "enabled", lambda *args: True)
    monkeypatch.setattr(fast_analysis.equity_client, "read", lambda *args: {"status": "ready", "data": data})
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *args, **kwargs: False)
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", pytest.fail)
    with Flask(__name__).test_request_context(json={
        "market": market, "symbol": symbol, "response_contract": "professional_report_v1", "use_equity_context": True,
    }):
        g.user_id = 1
        response = inspect.unwrap(fast_analysis.analyze)()
        assert response[1] == 429 and response[0].get_json()["data"]["in_progress"]
        data["kline"] = data["kline"][-1:]
        assert inspect.unwrap(fast_analysis.analyze)()[1] == 429
        data["kline"] = []
        assert inspect.unwrap(fast_analysis.analyze)()[1] == 429


def test_chat_uses_requested_window_and_keeps_completed_half_day(monkeypatch):
    data = equity("USStock", "MSFT", 20)
    monkeypatch.setattr(ai_chat.equity_client, "enabled", lambda *args: True)
    monkeypatch.setattr(ai_chat.equity_client, "read", lambda *args: {"status": "ready", "data": data})
    opts = {"market": "USStock", "symbol": "MSFT", "snapshot_timeframes": ["1D"],
            "include_price": False, "market_query_plan": {"metrics": ["price"]}}
    frame = ai_chat._build_market_snapshot(dict(opts, snapshot_limit=20))["timeframes"]["1D"]
    assert frame["available"] and frame["technical"]["bars_used"] == 20
    longer = ai_chat._build_market_snapshot(dict(opts, snapshot_limit=21))["timeframes"]["1D"]
    assert longer["available"] and longer["technical"]["bars_used"] == 21
    full = ai_chat._build_market_snapshot(opts)["timeframes"]["1D"]
    assert full["available"] and full["available_bars"] == full["technical"]["bars_used"] == 119
    assert full["requested"] == 120
    bars = completed_tail(data)
    args = {"market": "USStock", "now_ts": NOW.timestamp(), "metrics": ["price"]}
    assert compute_technical_evidence(bars, "1D", **args)["forming_candle_excluded"]
    result = compute_technical_evidence(bars, "1D", **args, completed_sessions=True)
    assert not result["forming_candle_excluded"] and result["latest_closed_time"] == bars[-1]["time"]
    args["market"] = "Crypto"
    assert compute_technical_evidence(bars, "1D", **args, completed_sessions=True)["forming_candle_excluded"]


def test_weekend_hk_report_and_chat_keep_116_observations_across_four_gaps(monkeypatch):
    from app.services.fast_analysis import FastAnalysisService
    from app.services.market.technical_indicators import calculate_indicators

    now = datetime(2026, 12, 20, 10, 42, tzinfo=timezone.utc)
    missing = ["2026-11-02", "2026-11-13", "2026-11-17", "2026-11-23"]
    rows = []
    for i in reversed(range(210)):
        day = now - timedelta(days=i, hours=8)
        if day.date().isoformat() not in missing:
            rows.append(dict(time=int(day.timestamp()), open=24, high=25, low=21, close=24.72 - i / 100, volume=100))
    bars, gaps = window("HKStock", rows, 120, now)
    assert gaps == missing and len(bars) == 116
    data = {"market": "HKStock", "symbol": "09636.HK", "kline": bars, "timeframe": "1D",
            "price": {"stale": True, "price": 25},
            "research_evidence": {"id": "a" * 64, "status": "stale", "missing_sessions": gaps,
                                  "gaps": ["daily_window"], "available_at": now.isoformat()}}
    assert len(completed_tail(data)) == 19
    monkeypatch.setattr(fast_analysis.equity_client, "enabled", lambda *args: True)
    monkeypatch.setattr(fast_analysis.equity_client, "read", lambda *args: {"status": "stale", "data": data})
    chat = ai_chat._build_market_snapshot({"market": "HKStock", "symbol": "09636"})
    assert chat["timeframes"]["1D"]["bars"] == 116 and chat["price"]["stale"]

    def model(messages, **options):
        context = json.loads(messages[1]["content"])
        assert context["price_basis"] == "daily_close" and context["stale_quote"]
        series = context["bars[session_or_timestamp,O,H,L,C,V]"]
        assert [row[0] for row in series] == [bar["session"] for bar in bars]
        assert series[-1][0] == "2026-12-18" and series[-1][4] == 24.7
        metrics = {row[1]: row[2] for row in context["observations[id,metric,value,unit,currency,date]"]}
        assert metrics["indicator.moving_averages.ma20"] == pytest.approx(
            sum(b["close"] for b in bars[-20:]) / 20)
        return json.dumps({"headline": "A stock with trading gaps", "standfirst": "Limited history"})

    service = FastAnalysisService.__new__(FastAnalysisService)
    service.data_collector = SimpleNamespace(_calculate_indicators=calculate_indicators)
    service.llm_service = SimpleNamespace(call_llm_api=model)
    service._store_analysis_memory = lambda *args, **kwargs: None
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", lambda: service)
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *args, **kwargs: True)
    monkeypatch.setattr(fast_analysis, "release_inflight", lambda key: None)
    with Flask(__name__).test_request_context(json={
        "market": "HKStock", "symbol": "09636", "model": "offline",
        "response_contract": "professional_report_v1", "use_equity_context": True,
    }):
        g.user_id = 1
        response = inspect.unwrap(fast_analysis.analyze)()
        assert not isinstance(response, tuple), response[0].get_json()
        payload = response.get_json()
        assert payload["code"] == 1
        report = payload["data"]["report"]
        assert report["research_note"]["headline"] == "A stock with trading gaps"
        assert report["contract_validation"]["valid"]
        evidence = report["evidence_snapshot"]["collection"]["equity"]
        assert evidence["sessions"] == 116 and evidence["missing_sessions"] == gaps
        assert evidence["last_session"] == "2026-12-18" and evidence["price"]["basis"] == "daily_close"
        assert len(report["price_chart"]["bars"]) == 60


@pytest.mark.parametrize("count", [2, 5, 10, 14, 19, 20])
def test_short_listings_only_show_supported_indicators(monkeypatch, count):
    from app.professional_report.builder import _build_price_chart
    from app.services.fast_analysis import FastAnalysisService
    from app.services.market.technical_indicators import calculate_indicators

    data = equity("USStock", "MSFT", 20)
    data["kline"] = data["kline"][-count:]
    monkeypatch.setattr(fast_analysis.equity_client, "read", lambda *args: {"status": "partial", "data": data})
    service = SimpleNamespace(data_collector=SimpleNamespace(_calculate_indicators=calculate_indicators))
    primary = FastAnalysisService._primary_analysis_data(service, "USStock", "MSFT", "1D", "1" * 64)
    indicators = primary["indicators"]
    averages = indicators.get("moving_averages", {})
    assert ("ma10" in averages) == (count >= 10)
    assert ("ma20" in averages) == ("trend" in averages) == ("trend" in indicators) == (count >= 20)
    assert ("volatility" in indicators) == ("trading_levels" in indicators) == (count >= 14)
    assert _build_price_chart(primary)["moving_average_periods"] == [p for p in (5, 10, 20) if p <= count]


def test_date_only_events_respect_listing_timezone_and_age():
    rows = [{"filing_date": day, "url": "https://example.org/" + day} for day in
            ("2025-11-30", "2025-11-29", "2025-11-22", "2025-11-21", "2025-11-20")]
    hong_kong = collector._events(rows, NOW, 7, zone=ZoneInfo("Asia/Hong_Kong"))
    assert [row["filing_date"] for row in hong_kong] == ["2025-11-29", "2025-11-22"]
    assert [row["filing_date"] for row in collector._events(rows, NOW, 7)] == ["2025-11-22", "2025-11-21"]


@pytest.mark.parametrize("rate,failed", [(2.1, False), (0.0, False), (None, True)])
def test_hkma_survives_a_bls_outage(monkeypatch, rate, failed):
    monkeypatch.setattr(collector, "utc", lambda: NOW)

    class Sources:
        def read(self, source, key, seconds, fn):
            if source == "hkma":
                return {"end_of_day": "2025-11-28", "one_month_pct": rate}, {"status": "available"}
            return None, {"status": "failed"}

    data = collector.collect_equity("HKStock", "700", Sources())
    assert ("macro" in data["_meta"]["failed_items"]) is failed
    assert "us_macro" in data["research_evidence"]["gaps"]


def test_hk_research_keeps_ratios_and_separates_growth_basis(monkeypatch):
    import pandas as pd
    from app.data_sources import cn_hk_fundamentals as hk

    calls = []
    def indicators(code, *, use_env_proxy):
        calls.append((code, use_env_proxy))
        return pd.DataFrame([{
            "总市值(港元)": 500, "港股市值(港元)": 200, "市盈率": 12, "市净率": 3,
            "营业总收入": 90, "净利润": 10, "销售净利率(%)": "11.1", "股东权益回报率(%)": 0,
            "总资产回报率(%)": -1, "股息率TTM(%)": 1.2,
            "营业总收入滚动环比增长(%)": -2, "净利润滚动环比增长(%)": 3,
        }])

    class Sources:
        def read(self, source, key, seconds, fn):
            if key[0] == "fundamental":
                return fn(), {"status": "available"}
            return None, {"status": "failed"}

    monkeypatch.setattr(hk, "_hk_financial_indicator_frame", indicators)
    monkeypatch.setattr(collector, "utc", lambda: NOW)
    data = collector.collect_equity("HKStock", "3690", Sources())
    assert calls == [("03690", True)]
    metrics = data["fundamental"]
    meta = metrics["field_metadata"]
    assert metrics["market_cap"] == 500 and metrics["hk_market_cap"] == 200
    assert meta["market_cap"]["currency"] == "HKD" and meta["market_cap"]["unit"] == "currency"
    assert metrics["profit_margin"] == 11.1 and metrics["roe"] == 0 and metrics["roa"] == -1
    assert meta["profit_margin"]["unit"] == "percent" and "period_type" not in meta["profit_margin"]
    assert metrics["revenue_growth_rolling_qoq"] == -2 and metrics["earnings_growth_rolling_qoq"] == 3
    for key in ("revenue_growth_rolling_qoq", "earnings_growth_rolling_qoq"):
        assert meta[key]["unit"] == "percent" and meta[key]["period_type"] == "rolling_qoq"
    assert not {"revenue", "net_income", "gross_margin", "revenue_growth", "earnings_growth"} & metrics.keys()
    assert "annual_revenue" in data["research_evidence"]["gaps"]


def test_hk_research_omits_invalid_metrics(monkeypatch):
    import pandas as pd
    from app.data_sources import cn_hk_fundamentals as hk

    row = {"销售毛利率(%)": 42, "销售净利率(%)": float("inf"), "股东权益回报率(%)": False,
           "总市值(港元)": -10, "营业总收入": 100}
    monkeypatch.setattr(hk, "_hk_financial_indicator_frame", lambda *a, **kw: pd.DataFrame([row]))
    facts = hk.fetch_hk_research_indicators("hk00700")
    assert facts["gross_margin"] == 42 and set(facts["field_metadata"]) == {"gross_margin"}
    row.pop("销售毛利率(%)")
    assert hk.fetch_hk_research_indicators("hk00700") == {}


@pytest.mark.parametrize("market,symbol", [("USStock", "AAPL"), ("HKStock", "09636.HK")])
@pytest.mark.parametrize("status", ["ready", "stale", "partial"])
def test_daily_reports_use_the_same_price_at_submission_and_generation(monkeypatch, market, symbol, status):
    from app.professional_report.prompt import build_professional_analysis_prompt
    from app.services.fast_analysis import FastAnalysisService
    from app.services.market.technical_indicators import calculate_indicators

    data = equity(market, symbol, 75)
    data["timeframe"] = "1D"
    data["research_evidence"].update(status=status, available_at=NOW.isoformat())
    if status != "partial":
        data["price"] = {"price": 12, "source": "test", "timestamp": NOW.isoformat()}
    data["kline"][-1].update(close=11, source="daily")
    snapshot = {"status": status, "data": data}
    client = fast_analysis.equity_client
    monkeypatch.setattr(client, "read", lambda *args: snapshot)
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *args, **kwargs: False)
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", pytest.fail)
    with Flask(__name__).test_request_context(json={
        "market": market, "symbol": symbol, "response_contract": "professional_report_v1",
        "timeframe": "1d", "equity_snapshot_id": data["research_evidence"]["id"],
    }):
        g.user_id = 1
        result = inspect.unwrap(fast_analysis.analyze)()
        assert result[1] == 429 and result[0].get_json()["data"]["in_progress"]
    service = SimpleNamespace(data_collector=SimpleNamespace(_calculate_indicators=calculate_indicators))
    primary = FastAnalysisService._primary_analysis_data(service, market, symbol, "1D", data["research_evidence"]["id"])
    assert primary["price"] == client.projection(snapshot)["price"]
    assert primary["price"]["price"] == (12 if status == "ready" else 11)
    assert primary["indicators"] and data.get("price", {}).get("price") != 11
    if status != "ready":
        assert primary["price"]["stale"] and primary["price"]["changePercent"] == 10
        assert primary["price"]["source"] == "daily"
        _, prompt = build_professional_analysis_prompt(primary, "en-US")
        assert "daily_close=11" in prompt and primary["kline"][-1]["session"] in prompt
