"""Offline checks for the US/HK research boundary."""

import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
import yaml
from flask import Flask
from werkzeug.test import Client

from app.data_providers import company_research, economic_calendar, sentiment
from app.professional_report.builder import build_professional_report
from app.professional_report.prompt import build_professional_analysis_prompt
from app.professional_report.snapshot import build_evidence_snapshot
from app.research import equity_client as client, equity_collector as collector
from app.research.equity_context import canonical, card, window
from app.research.equity_service import api
from app.routes import ai_chat
from app.services.research_agent import execute_research

NOW = datetime(2025, 11, 28, 18, 15, tzinfo=timezone.utc)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("RESEARCH_ENABLED", "true")
    monkeypatch.setenv("RESEARCH_EGRESS_APPROVED", "true")
    monkeypatch.setenv("RESEARCH_MARKETS", "USStock,HKStock")
    monkeypatch.setenv("RESEARCH_ENTRIES", "stock,chat,professional")
    monkeypatch.setenv("RESEARCH_TOKEN", "fixture")
    monkeypatch.setenv("EQUITY_RESEARCH_URL", "http://research-api:8080")


@pytest.mark.parametrize("market,code,expected", [
    ("USStock", "brk.b", "BRK-B"), ("HKStock", "hk00700", "00700.HK"),
    ("HKStock", "700.hk", "00700.HK"), ("USStock", "BABA", "BABA"),
])
def test_instrument_identity(market, code, expected):
    assert canonical(market, code) == expected


@pytest.mark.parametrize("market,code", [("CNStock", "600000"), ("HKStock", "00000"),
                                          ("HKStock", "AAPL"), ("USStock", "09988.HK"),
                                          ("USStock", "../AAPL")])
def test_reject_cross_listing_and_invalid_inputs(market, code):
    with pytest.raises(ValueError):
        canonical(market, code)


def test_explicit_listings_do_not_resolve_to_us_aliases(enabled, monkeypatch):
    monkeypatch.setattr(ai_chat, "_local_symbol_rows_for_term", lambda *a, **k: [])
    rows = ai_chat._requested_symbol_candidates("00700.HK 和 HK09988 还有 BRK.B")
    assert [row["symbol"] for row in rows] == ["00700.HK", "09988.HK", "BRK-B"]


def bar(t, close=10):
    return dict(time=int(t.timestamp()), open=10, high=11, low=9, close=close, volume=100)


def test_exchange_cutoff_half_day_holiday_and_bad_rows():
    rows = [bar(NOW - timedelta(days=i, hours=2)) for i in range(10)]
    ready, missing = window("USStock", rows, 3, NOW)
    assert [r["session"] for r in ready] == ["2025-11-25", "2025-11-26", "2025-11-28"]
    assert not missing
    before, _ = window("USStock", rows, 3, NOW - timedelta(seconds=1))
    assert before[-1]["session"] == "2025-11-26"
    bad = [rows[0], dict(rows[0], close=11), dict(rows[2], volume=-1), dict(rows[3], low=float("nan"))]
    assert window("USStock", bad, 3, NOW) == ([], ["2025-11-25", "2025-11-26", "2025-11-28"])


def test_hong_kong_day_and_us_dst():
    stamp = datetime(2025, 3, 9, 16, tzinfo=timezone.utc)
    assert window("HKStock", [bar(stamp)], 1, stamp + timedelta(hours=17))[0][0]["session"] == "2025-03-10"
    assert window("USStock", [bar(stamp + timedelta(hours=22))], 1, stamp + timedelta(hours=28, minutes=15))[0]


def test_no_forecast_or_missing_market_series(monkeypatch):
    event = economic_calendar._normalize_finnhub_event(
        {"event": "US CPI", "country": "US", "actual": 3.1, "prev": 3.2}, 0)
    assert event["forecast"] == "-" and event["previous"] != "-"
    monkeypatch.setattr(sentiment, "_closes", lambda *a: (_ for _ in ()).throw(TimeoutError()))
    assert not sentiment.fetch_vix()
    assert not sentiment.fetch_dollar_index()
    assert not sentiment.fetch_put_call_ratio()


def test_hk_research_preserves_egress_without_changing_default_calls(monkeypatch):
    from app.data_sources import cn_hk_fundamentals as hk

    seen = []
    proxy = "http://proxy.invalid:8080"

    def observe(*, symbol):
        seen.append((symbol, os.getenv("HTTPS_PROXY")))
        return None

    monkeypatch.setenv("HTTPS_PROXY", proxy)
    monkeypatch.setattr(hk, "_HK_INDICATOR_CACHE", {})
    monkeypatch.setitem(sys.modules, "akshare", SimpleNamespace(
        stock_hk_company_profile_em=observe, stock_hk_financial_indicator_em=observe))
    for fetch in (hk.fetch_hk_company_extras, hk.fetch_hk_fundamental_akshare):
        fetch("hk00700")
        assert os.getenv("HTTPS_PROXY") == proxy
        fetch("hk00700", use_env_proxy=True)
    assert seen == [("00700", None), ("00700", proxy)] * 2


def test_unapproved_source_and_circuit_break(monkeypatch):
    sources = collector.Sources()
    monkeypatch.delenv("RESEARCH_SOURCES", raising=False)
    assert sources.read("bls", "a", 0, pytest.fail)[1]["status"] == "disabled"
    monkeypatch.setenv("RESEARCH_SOURCES", "bls")
    for status in (403, 429):
        sources = collector.Sources()
        def fail():
            raise requests.HTTPError(response=SimpleNamespace(status_code=status))
        assert sources.read("bls", "a", 0, fail)[1]["error"] == str(status)
        assert sources.read("bls", "b", 0, pytest.fail)[1]["status"] == "cooldown"


def test_no_evidence_from_future_or_duplicated_events():
    item = {"url": "https://static.cninfo.com.cn/sample", "datetime": NOW.isoformat(), "headline": "A"}
    future = {**item, "url": "https://example.com", "datetime": (NOW + timedelta(days=1)).isoformat()}
    rows = collector._events([item, future, item], NOW)
    changed = collector._events([{**item, "headline": "B"}], NOW)
    assert len(rows) == 1 and rows[0]["event_id"] == changed[0]["event_id"]
    assert rows[0]["revision"] != changed[0]["revision"]


def test_disabled_entries_and_api_auth(monkeypatch, enabled):
    monkeypatch.setenv("RESEARCH_ENTRIES", "stock")
    monkeypatch.setattr(requests.Session, "post", pytest.fail)
    assert client.read("USStock", "AAPL", "chat")["status"] == "disabled"
    assert client.read("CNStock", "600000", "stock")["status"] == "disabled"
    assert Client(api).post("/research/v1/context", json={}).status_code == 403


def test_internal_reader_accepts_only_authenticated_service_requests(enabled, monkeypatch):
    from app.research import equity_store

    monkeypatch.setattr(equity_store, "query", pytest.fail)
    reader = Client(api, use_cookies=False)
    endpoint = "/research/v1/context"
    payload = {"market": "USStock", "symbol": "AAPL"}
    headers = {"Authorization": "Bearer " + os.environ["RESEARCH_TOKEN"]}
    for browser in ({"Origin": "https://example.com"}, {"Sec-Fetch-Site": "cross-site"}, {"Cookie": "session=x"}):
        assert reader.post(endpoint, json=payload, headers={**headers, **browser}).status_code == 403
    assert reader.post(endpoint, json=payload, headers={"Authorization": "Bearer invalid"}).status_code == 403
    assert reader.post(endpoint, json={"symbol": "x" * 2048}, headers=headers).status_code == 413
    assert reader.post(endpoint, data=payload, headers=headers).status_code == 400
    assert reader.get(endpoint, headers=headers).status_code == 405
    assert reader.post("/other", json=payload, headers=headers).status_code == 404
    with monkeypatch.context() as patch:
        patch.setattr("app.research.equity_service.credential", lambda name: "")
        assert reader.post(endpoint, json=payload, headers=headers).status_code == 403
    monkeypatch.setattr(equity_store, "query", lambda **kwargs: {"status": "pending"})
    assert reader.post(endpoint, json=payload, headers=headers).get_json() == {"status": "pending"}


def test_cached_snapshot_probe_never_queues_new_research(monkeypatch, enabled):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from app.research import equity_store

    reader = Client(api, use_cookies=False)
    cur = Mock()
    cur.fetchone.return_value = None
    monkeypatch.setattr(equity_store, "cursor", lambda **kw: nullcontext(cur))
    headers = {"Authorization": "Bearer " + os.environ["RESEARCH_TOKEN"]}
    payload = {"market": "USStock", "symbol": "AAPL", "cached_only": "1"}
    assert reader.post("/research/v1/context", json=payload, headers=headers).get_json() == {"status": "pending"}
    cur.execute.assert_called_once()
    assert "FROM evidence" in cur.execute.call_args.args[0]
    payload.pop("cached_only")
    reader.post("/research/v1/context", json=payload, headers=headers)
    assert "request_refresh" in cur.execute.call_args_list[1].args[0]


def test_scoped_headlines_require_auth_and_filter_dates(monkeypatch, enabled):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from app.research import equity_store

    endpoint = "/research/v1/headlines"
    reader = Client(api, use_cookies=False)
    payload = {"market": "USStock", "symbols": ["AAPL", "AAPL"]}
    headers = {"Authorization": "Bearer " + os.environ["RESEARCH_TOKEN"]}
    cur = Mock()
    cursor = Mock(return_value=nullcontext(cur))
    monkeypatch.setattr(equity_store, "cursor", cursor)
    assert reader.post(endpoint, json=payload).status_code == 403
    for symbols in ([], ["AAPL"] * 1201, ["../AAPL"], ["00700.HK"], [1]):
        assert reader.post(endpoint, json=dict(payload, symbols=symbols), headers=headers).status_code == 400
    cursor.assert_not_called()
    cur.fetchall.return_value = [
        ("AAPL", NOW, {"headline": "New", "datetime": "2025-11-27T06:00:00Z"},
         {"headline": "Stale", "filing_date": "2024-11-27"}),
    ]
    assert reader.post(endpoint, json=payload, headers=headers).get_json() == {
        "coverage": 1, "items": [["AAPL", "2025-11-27", "news", "New"]]}
    cursor.assert_called_once_with(reader=True)
    assert cur.execute.call_args.args[1] == (["AAPL"], "USStock")
    cur.fetchall.return_value = [
        ("00700.HK", NOW, {"headline": "Future", "datetime": "2025-11-30"},
         {"headline": "Notice", "filing_date": "2025-11-22"}),
    ]
    assert equity_store.headlines("HKStock", ["00700.HK"])["items"] == [
        ["00700.HK", "2025-11-22", "filing", "Notice"]]


def test_reader_failure_does_not_contact_broker_or_shared_factory(monkeypatch, enabled):
    monkeypatch.setattr(ai_chat, "KlineService", pytest.fail)
    def offline(*args, **kwargs):
        raise requests.Timeout()
    monkeypatch.setattr(requests.Session, "post", offline)
    snap = ai_chat._build_market_snapshot({"market": "USStock", "symbol": "AAPL"})
    assert snap["price"] is None and snap["equity_status"] == "unavailable"
    assert not any(x["available"] for x in snap["timeframes"].values())


def test_hk_first_turn_and_field_level_references(monkeypatch, enabled):
    event = {"headline": "Interim\uff0cresults", "url": "https://static.cninfo.com.cn/file", "source": "CNINFO",
             "datetime": NOW.isoformat(), "evidence_depth": "headline"}
    data = {"market": "HKStock", "symbol": "00700.HK", "collected_at": NOW.isoformat(),
            "price": {"price": 10, "timestamp": NOW.isoformat(), "source": "tencent"},
            "research_evidence": {"id": "a" * 64, "status": "ready", "missing_sessions": []},
            "hkex_announcements": [event], "kline": [dict(bar(NOW), session="2025-11-28")] * 120}
    calls = []
    def read(self, url, **kwargs):
        calls.append(kwargs["json"])
        return SimpleNamespace(status_code=200, json=lambda: {"status": "ready", "data": data})
    monkeypatch.setattr(requests.Session, "post", read)
    with Flask(__name__).test_request_context():
        result = client.read("HKStock", "700", "stock")
        client.pin("HKStock", "0700", "a" * 64)
        run = execute_research({"market": "HKStock", "symbol": "0700"}, "filings", ["filings"],
                               equity=client.read("HKStock", "00700.HK", "chat"), planner=lambda _: {},
                               lookup=pytest.fail, documents=pytest.fail, search=lambda _: [], max_rounds=1)
        assert run["evidence"][0]["data"]["filings"] == [event]
        pinned = client.read("HKStock", "700", "professional", "a" * 64)
        assert len(calls) == 1
    snapshot = build_evidence_snapshot(pinned["data"])
    assert client.projection(result) == snapshot["collection"]["equity"] == card(data)
    report = build_professional_report(pinned["data"], {"decision": "HOLD", "confidence": 50})
    assert report["evidence_snapshot"]["collection"]["equity"] == card(data)
    citation = next(obs for obs in snapshot["observations"] if obs["metric"] == "disclosure.0")
    assert citation["unit"] == "headline" and citation["source_url"] == event["url"]
    assert citation["evidence_id"] in "".join(build_professional_analysis_prompt(data, "en-US"))


class SampleSources:
    def __init__(self, datasets):
        self.datasets = datasets

    def read(self, source, key, seconds, fn):
        value = self.datasets.get(key[0] if isinstance(key, tuple) else key)
        return value, {"status": "available" if value else "empty", "observed_at": NOW.isoformat()}


def test_us_collect_preserves_period_and_rejects_foreign_issuer(monkeypatch):
    monkeypatch.setattr(collector, "utc", lambda: NOW)
    point = {"value": 111, "period_start": "2024-01-01", "period_end": "2024-12-31", "unit": "USD",
             "filed": "2025-02-05", "accession": "1", "source_url": "https://www.sec.gov/Archives/edgar/data/1/1/"}
    samples = SampleSources({
        "quote": {"last": 10, "quote_time": NOW.timestamp()},
        "filings": {"identity": {"ticker": "ABC", "cik": "0000000001"}},
        "financials": {"points": [point, dict(point, filed="2026-01-01"),
                                      dict(point, source_url="https://www.sec.gov/Archives/edgar/data/2/1/")]},
    })
    data = collector.collect_equity("USStock", "ABC", samples)
    assert card(data)["revenue"] == [point]
    assert "daily_window" in card(data)["gaps"]
    assert "annual_revenue" in card(data)["gaps"]
    observation = next(x for x in build_evidence_snapshot(data)["observations"]
                       if x["metric"] == "annual_revenue.2024-12-31")
    assert observation["value"] == 111 and observation["currency"] == "USD"
    assert observation["period_end"] == point["period_end"]
    assert observation["source_url"] == point["source_url"]


def test_sec_quarter_and_bls_reach_prompt_and_report_without_an_annual_filing(monkeypatch):
    monkeypatch.setattr(collector, "utc", lambda: NOW)
    row = {"start": "2025-07-01", "end": "2025-09-30", "filed": "2025-11-07", "form": "10-Q",
           "accn": "0000000001-25-000123", "val": 150}
    facts = {"Revenues": {"units": {"USD": [
        dict(row, start="2025-01-01", val=999),
        dict(row, start="2024-07-01", end="2024-09-30", val=100),
        dict(row, form="10-Q/A", filed="2025-12-03", accn="0000000001-25-000124", val=321),
        row,
    ]}}, "NetIncomeLoss": {"units": {"USD": [dict(row, val=30)]}},
        "Assets": {"units": {"USD": [dict(row, accn="0000000001-25-000120", val=1000)]}}}
    monkeypatch.setattr(company_research.us, "_request_json",
                        lambda *args, **kwargs: {"cik": 1, "facts": {"us-gaap": facts}})
    assert not company_research.sec_financials("0000000002", NOW.date())
    financials = company_research.sec_financials("0000000001", NOW.date())
    quarter = financials["latest_quarter"]
    assert not quarter["balance_sheet"]
    assert quarter["derived"]["revenue_growth"] == 50
    assert quarter["prior_year_quarter"]["total_revenue"] == 100
    samples = SampleSources({
        "quote": {"last": 10, "quote_time": NOW.timestamp()},
        "filings": {"identity": {"ticker": "ABC", "cik": "0000000001"}},
        "financials": financials,
        "us_macro": [{"series": code, "value": value, "unit": unit, "period": "2025-10",
                      "source_url": "https://data.bls.gov/timeseries/" + code}
                     for code, value, unit in (("CUUR0000SA0", 330.0, "index_1982_84_100"),
                                               ("CES0000000001", 159209, "thousand_persons"))],
    })
    data = collector.collect_equity("USStock", "ABC", samples)
    view = card(data)
    assert "annual_revenue" in view["gaps"] and not view["revenue"]
    assert "financials" not in view["gaps"]
    assert view["fundamental"]["financial_statements"]["latest_quarter"]["income_statement"]["net_income"] == 30
    prompt = "\n".join(build_professional_analysis_prompt(data, "en-US"))
    report = build_professional_report(data, {"language": "en-US", "market": "USStock", "symbol": "ABC",
                                              "timeframe": "1D", "decision": "HOLD"})
    snapshot = report["evidence_snapshot"]
    assert snapshot["collection"]["equity"] == view
    metrics = {item["metric"]: item for item in snapshot["observations"]}
    for metric in ("financial.latest_quarter.income_statement.total_revenue",
                   "financial.latest_quarter.income_statement.net_income",
                   "macro.bls.CUUR0000SA0", "macro.bls.CES0000000001"):
        assert metric in metrics and metric in prompt
    revenue = metrics["financial.latest_quarter.income_statement.total_revenue"]
    assert revenue["value"] == 150 and revenue["period_end"] == row["end"]
    assert revenue["source_url"] == quarter["source_url"]
    macro = next(item for item in report["dimensions"] if item["key"] == "macro")
    assert len(macro["evidence_refs"]) == len(macro["narrative_code"]["facts"]) == 2
    assert "CPI-U 330" in macro["narrative"] and "159,209" in macro["narrative"]


def test_hk_quarantine_unknown_quote_and_published_title(monkeypatch):
    monkeypatch.setattr(collector, "utc", lambda: NOW)
    event = {"headline": "Update", "url": "https://static.cninfo.com.cn/a", "source": "CNINFO",
             "datetime": NOW.isoformat(), "evidence_depth": "headline"}
    samples = SampleSources({
        "quote": {"last": 8, "symbol": "700", "quote_time": NOW.timestamp() + 5},
        "security": {"listing_date": "2004-06-16", "symbol": "00700"},
        "company": {"founded_date": "1999-11-23"},
        "directory": {"date": "2025-12-01", "quarantine": "Future"},
        "disclosures": [event, dict(event, datetime="2001-01-01T00:00:00Z", url="https://example.com/")],
    })
    summary = card(collector.collect_equity("HKStock", "700", samples))
    assert summary["status"] == "partial" and not summary["price"]
    assert summary["sources"]["directory"]["status"] == "quarantined"
    assert summary["company"]["ipo_date"] != summary["company"]["founded_date"]
    assert len(summary["events"]) == 1 and summary["events"][0]["evidence_depth"] == "headline"
    assert not summary["revenue"]


def test_invalid_pdf_does_not_disable_next_document(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "cninfo_pdf")
    monkeypatch.setattr(collector, "sleep", lambda _: None)
    sources = collector.Sources()
    def unreadable():
        raise ValueError("No usable disclosure text")
    assert sources.read("cninfo_pdf", "a", 30, unreadable)[1]["status"] == "unreadable"
    assert sources.read("cninfo_pdf", "b", 30, lambda: {"pages": 3})[0] == {"pages": 3}


def test_unavailable_explicit_snapshot_stops_before_billing(enabled, monkeypatch):
    import inspect
    from flask import g
    from app.routes import fast_analysis
    monkeypatch.setattr(client, "read", lambda *args: {"status": "pending"})
    monkeypatch.setattr(fast_analysis, "get_fast_analysis_service", pytest.fail)
    monkeypatch.setattr(fast_analysis, "acquire_inflight", pytest.fail)
    with Flask(__name__).test_request_context(json={
        "market": "USStock", "symbol": "AAPL", "response_contract": "professional_report_v1", "use_equity_context": True,
        "equity_snapshot_id": "a" * 64,
    }):
        g.user_id = 1
        result = inspect.unwrap(fast_analysis.analyze)().get_json()
        assert result["code"] == 0 and result["data"]["status"] == "pending"


@pytest.mark.parametrize("key,value", [
    ("RESEARCH_ENABLED", "false"), ("RESEARCH_EGRESS_APPROVED", "false"), ("EQUITY_RESEARCH_URL", ""),
])
def test_workers_without_reader_and_opt_out_do_not_access_research(enabled, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(client.requests, "Session", pytest.fail)
    assert client.read("USStock", "MSFT", "chat") == {"status": "disabled"}


@pytest.mark.parametrize("parameters", [
    {}, {"response_contract": "professional_report_v1"},
    {"response_contract": "professional_report_v1", "timeframe": "1h", "use_equity_context": True},
])
def test_legacy_and_intraday_do_not_depend_on_daily_research(enabled, monkeypatch, parameters):
    import inspect
    from flask import g
    from app.routes import fast_analysis
    monkeypatch.setattr(client, "read", pytest.fail)
    monkeypatch.setattr(fast_analysis, "acquire_inflight", lambda *args, **kwargs: False)
    with Flask(__name__).test_request_context(json={"market": "USStock", "symbol": "AAPL", **parameters}):
        g.user_id = 1
        response, status = inspect.unwrap(fast_analysis.analyze)()
        assert status == 429 and response.get_json()["data"]["in_progress"]


def test_research_credentials_are_independent_and_stable(tmp_path, monkeypatch):
    from app.research import equity_secrets as keys
    monkeypatch.setattr(keys, "ROOT", tmp_path)
    names = ("RESEARCH_TOKEN", "RESEARCH_READ_PASSWORD", "RESEARCH_DB_PASSWORD")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    for role in ("token", "reader", "writer"):
        (tmp_path / role).mkdir()
    keys.initialize()
    values = [keys.credential(name) for name in names]
    assert len(set(values)) == 3 and all(len(value) == 64 for value in values)
    assert values == [(tmp_path / role / "key").read_text() for role in ("token", "reader", "writer")]
    keys.initialize()
    assert values == [keys.credential(name) for name in names]
    path = tmp_path / "writer" / "key"
    path.chmod(0o600)
    path.write_bytes(b"")
    with pytest.raises(RuntimeError, match="Empty research credential"):
        keys.initialize()
    assert path.read_bytes() == b""


def test_zero_sentinels_do_not_enter_overview_cache(monkeypatch):
    from app.services import global_market_data as market
    monkeypatch.setattr(market, "section_quotes", lambda *args: [{"price": 1}, {"price": 0}])
    cached = []
    monkeypatch.setattr(market, "set_cached", lambda name, rows, ttl: cached.append(rows))
    assert market._overview_section("indices", "stock_indices", None)["rows"] == [{"price": 1}]
    assert cached == [[{"price": 1}]]


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.ghcr.yml"])
def test_default_compose_limits_research_to_interactive_services(filename):
    root = Path(__file__).resolve().parents[2]
    config = yaml.safe_load((root / filename).read_text(encoding="utf-8"))
    services = config["services"]
    assert config["networks"]["research-read"]["internal"]
    assert config["networks"]["research-store"]["internal"]
    assert services["research-init"]["network_mode"] == "none"
    assert set(services["research-api"]["networks"]) == {"research-read", "research-store"}
    assert set(services["research-collector"]["networks"]) == {"research-store", "research-egress"}
    assert services["research-db"]["networks"] == ["research-store"]
    for name, service in services.items():
        if name.startswith("research-"):
            assert not any(key in service for key in ("ports", "profiles", "env_file"))
            assert all(":/app/.env" not in mount for mount in service["volumes"])
            assert "quantdinger-network" not in service.get("networks", [])
            continue
        assert not any(dep.startswith("research-") for dep in service.get("depends_on", {}))
        if name in ("backend", "celery-worker"):
            assert "research-read" in service["networks"]
            assert "research_token:/run/research/token:ro" in service["volumes"]
            assert "USStock,HKStock" in str(service["environment"])
            assert "stock,chat,professional" in str(service["environment"])
        else:
            assert not any(net.startswith("research-") for net in service.get("networks", []))
            assert not any(vol.startswith("research_") for vol in service.get("volumes", []))
            assert "EQUITY_RESEARCH_URL" not in str(service.get("environment", {}))
