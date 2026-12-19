"""Verify capability routing and failure isolation with the equity reader enabled."""

from unittest.mock import Mock

import pytest

from app.routes import ai_chat
from app.services.research_agent import execute_research


US = {"market": "USStock", "symbol": "AAPL"}
HK = {"market": "HKStock", "symbol": "00700.HK"}


def _bars(count, close):
    return [{"time": 1700000000 + index * 60, "open": close, "high": close + 1, "low": close - 1,
             "close": close, "volume": 100} for index in range(count)]


@pytest.fixture
def sources(monkeypatch):
    monkeypatch.setattr(ai_chat.equity_client, "enabled", lambda *_: True)
    read = Mock(return_value={"status": "unavailable"})
    factory = Mock()
    monkeypatch.setattr(ai_chat.equity_client, "read", read)
    monkeypatch.setattr(ai_chat, "KlineService", factory)
    return read, factory


@pytest.mark.parametrize("target", [US, HK])
@pytest.mark.parametrize("frame,limit", [("5m", 60), ("1H", 100), ("1W", 80), ("1D", 240)])
def test_explicit_history_outside_research_window_keeps_original_source(sources, target, frame, limit):
    read, factory = sources
    history = factory.return_value.get_kline
    history.return_value = _bars(limit, 10)
    result = ai_chat._build_market_snapshot({
        **target, "snapshot_timeframes": [frame], "snapshot_limit": limit, "include_price": False,
    })
    assert result["timeframes"][frame]["bars"] == limit
    assert history.call_args.args == (target["market"], target["symbol"], frame, limit)
    read.assert_not_called()
    factory.return_value.get_realtime_price.assert_not_called()


def test_mixed_windows_apply_completed_session_rule_only_to_research_daily(sources, monkeypatch):
    read, factory = sources
    read.return_value = {"status": "ready", "data": {
        "kline": _bars(120, 10), "research_evidence": {"id": "a" * 64, "missing_sessions": []},
    }}
    factory.return_value.get_kline.return_value = _bars(120, 20)
    monkeypatch.setattr(ai_chat, "compute_technical_evidence", lambda *args, **kw: kw["completed_sessions"])
    result = ai_chat._build_market_snapshot({
        **US, "snapshot_timeframes": ["1d", "1H"], "include_price": False,
        "market_query_plan": {"metrics": ["price"]},
    })
    daily, hourly = result["timeframes"]["1D"], result["timeframes"]["1H"]
    assert daily["last_close"] == 10 and daily["technical"] is True
    assert hourly["last_close"] == 20 and hourly["technical"] is False
    factory.return_value.get_kline.assert_called_once()
    read.assert_called_once_with("USStock", "AAPL", "chat")


def test_reader_outage_does_not_redirect_price_or_daily_history(sources):
    read, factory = sources
    result = ai_chat._build_market_snapshot({**HK, "snapshot_timeframes": ["1D"]})
    assert result["price"] is None and not result["timeframes"]["1D"]["available"]
    read.assert_called_once()
    factory.assert_not_called()


@pytest.mark.parametrize("domain,fields,years", [
    ("options", [], 5), ("short_interest", [], 5), ("insider_activity", [], 5),
    ("analyst_expectations", [], 5), ("ownership", [], 5), ("company_profile", ["officers"], 5),
    ("fundamentals", ["points"], 10), ("fundamentals", ["points", "unit"], 7),
])
def test_us_tools_outside_snapshot_contract_remain_available(domain, fields, years):
    lookup = Mock(return_value={"data": {"source": "company_provider"}})
    run = execute_research(
        US, domain, [domain], {"requirements": [{"domain": domain, "fields": fields}], "years": years},
        equity={"status": "ready", "data": {"company": {"name": "Apple"}}}, lookup=lookup, max_rounds=0,
    )
    assert run["evidence"][0]["data"]["source"] == "company_provider"
    assert lookup.call_args.args == ("AAPL", domain)
    assert lookup.call_args.kwargs["years"] == years


@pytest.mark.parametrize("target,domain,fields", [
    (US, "filings", ["filings"]), (US, "company_profile", ["name"]), (US, "fundamentals", ["points"]),
    (HK, "options", []), (HK, "company_profile", ["officers"]),
])
def test_snapshot_outage_and_hk_queries_do_not_fall_back_to_us_lookup(target, domain, fields):
    lookup = Mock()
    run = execute_research(
        target, domain, [domain], {"requirements": [{"domain": domain, "fields": fields}]},
        equity={"status": "unavailable"}, lookup=lookup, max_rounds=0,
    )
    assert run["evidence"] == []
    lookup.assert_not_called()


@pytest.mark.parametrize("target", [US, HK])
def test_primary_document_discovery_is_preserved_only_for_us(target):
    documents = Mock(return_value={"data": {"documents": [{"title": "Annual report"}]}})
    def planner(_):
        return {"calls": [{"tool": "company.documents", "arguments": {"domain": "filings"}}]}

    run = execute_research(
        target, "annual report", ["filings"], equity={"status": "ready", "data": {}},
        planner=planner, lookup=Mock(return_value={}), documents=documents, search=lambda _: [], max_rounds=1,
    )
    if target == US:
        documents.assert_called_once()
        assert run["evidence"][0]["kind"] == "index"
    else:
        documents.assert_not_called()
