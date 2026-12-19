"""Offline checks for the isolated equity daily window and exchange-local event dates."""

import inspect
from datetime import datetime, timedelta, timezone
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


@pytest.mark.parametrize("market,symbol", [("USStock", "AAPL"), ("HKStock", "00700.HK")])
@pytest.mark.parametrize("tail", [0, 59, 60, 119])
def test_professional_checks_only_the_contiguous_tail_before_billing(monkeypatch, market, symbol, tail):
    data = equity(market, symbol, tail)
    data["research_evidence"]["available_at"] = NOW.isoformat()
    monkeypatch.setattr(fast_analysis.equity_client, "utc", lambda: NOW)
    assert card(data)["sessions"] == len(completed_tail(data)) == tail
    assert len(professional_bars(data)) == (tail if tail >= 60 else 0)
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
        if tail >= 60:
            assert response[1] == 429 and response[0].get_json()["data"]["in_progress"]
        else:
            assert response.get_json()["msg"] == "equityResearch.notReady"


def test_chat_uses_requested_window_and_keeps_completed_half_day(monkeypatch):
    data = equity("USStock", "MSFT", 20)
    monkeypatch.setattr(ai_chat.equity_client, "enabled", lambda *args: True)
    monkeypatch.setattr(ai_chat.equity_client, "read", lambda *args: {"status": "ready", "data": data})
    opts = {"market": "USStock", "symbol": "MSFT", "snapshot_timeframes": ["1D"],
            "include_price": False, "market_query_plan": {"metrics": ["price"]}}
    frame = ai_chat._build_market_snapshot(dict(opts, snapshot_limit=20))["timeframes"]["1D"]
    assert frame["available"] and frame["technical"]["bars_used"] == 20
    longer = ai_chat._build_market_snapshot(dict(opts, snapshot_limit=21))["timeframes"]["1D"]
    assert not longer["available"] and longer["available_bars"] == 20
    bars = completed_tail(data)
    args = {"market": "USStock", "now_ts": NOW.timestamp(), "metrics": ["price"]}
    assert compute_technical_evidence(bars, "1D", **args)["forming_candle_excluded"]
    result = compute_technical_evidence(bars, "1D", **args, completed_sessions=True)
    assert not result["forming_candle_excluded"] and result["latest_closed_time"] == bars[-1]["time"]
    args["market"] = "Crypto"
    assert compute_technical_evidence(bars, "1D", **args, completed_sessions=True)["forming_candle_excluded"]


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


@pytest.mark.parametrize("age,allowed", [(0, True), (1200, True), (1201, False), (None, False)])
def test_explicit_snapshot_age_checked_before_submission(monkeypatch, age, allowed):
    data = equity("USStock", "AAPL", 75)
    if age is not None:
        data["research_evidence"]["available_at"] = (NOW - timedelta(seconds=age)).isoformat()
    monkeypatch.setattr(fast_analysis.equity_client, "utc", lambda: NOW)
    monkeypatch.setattr(fast_analysis.equity_client, "read", lambda *args: {"status": "ready", "data": data})
    monkeypatch.setattr(fast_analysis, "acquire_inflight", (lambda *args, **kwargs: False) if allowed else pytest.fail)
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", pytest.fail)
    with Flask(__name__).test_request_context(json={
        "market": "USStock", "symbol": "AAPL", "response_contract": "professional_report_v1",
        "timeframe": "1d", "equity_snapshot_id": data["research_evidence"]["id"],
    }):
        g.user_id = 1
        result = inspect.unwrap(fast_analysis.analyze)()
        if allowed:
            assert result[1] == 429 and result[0].get_json()["data"]["in_progress"]
        else:
            assert result.get_json()["msg"] == "equityResearch.notReady"
        assert card(data)["status"] == "ready"
