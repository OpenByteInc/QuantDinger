from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import requests
from flask import Flask, g

from app.data_providers import asset_events
from app.professional_report.contracts import EvidenceSnapshotV1
from app.professional_report.quality import assess_snapshot_quality
from app.professional_report.research_note import _facts
from app.professional_report.snapshot import build_evidence_snapshot
from app.research import equity_client, equity_collector, equity_store
from app.services import research_web
from app.services.search import SearchService


@pytest.mark.parametrize("market,symbol,suffix", [
    ("USStock", "EXM", "Incorporated"),
    ("HKStock", "09636.HK", "Holdings  Ltd."),
])
def test_issuer_suffix_matches_only_at_word_boundary_after_separators(market, symbol, suffix):
    full = "Example, Group" + "," * 4096 + " \t" + suffix
    terms = asset_events.asset_terms(market, symbol, full, aliases=("Everinc", "Other Inc. Services"))
    assert "Example, Group" in terms
    assert "Example" not in terms
    assert "Other" not in terms
    assert "Ever" not in terms


def test_name_variants_keep_issuer_news_without_matching_bare_numbers():
    http = Mock()
    titles = ["九方智投回购", "JF SmartInvest reports earnings", "九方智投控股（09636.HK）",
              "Another company acquired 9636 shares"]
    http.get.return_value.content = ("<rss><channel>" + "".join(
        f"<item><title>{title}</title></item>" for title in titles) + "</channel></rss>").encode()
    rows = asset_events.fetch_news_rss("HKStock", "09636.HK", "九方智投控股有限公司",
                                      aliases=("九方智投控股", "JF SmartInvest Holdings Ltd"), http=http)
    assert [row["headline"] for row in rows] == titles[:3]
    query = http.get.call_args.kwargs["params"]["q"]
    assert all(value in query for value in ('"九方智投"', '"09636.HK"', '"JF SmartInvest"', "when:7d"))
    http.get.assert_called_once()


def test_collector_keeps_filing_periods_and_recent_news_in_model_input(monkeypatch):
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(equity_collector, "utc", lambda: now)
    monkeypatch.setattr(equity_collector, "window", lambda *a: ([], ["2026-12-18"]))
    sample = {"period_end": "2026-06-30", "period_type": "interim", "source": "eastmoney",
              "total_revenue": 120, "currency": "CNY", "revenue_yoy_pct": 20, "net_margin_pct": 5,
              "source_url": "https://example.org/periods", "ttm": {"net_income": 14}}
    monkeypatch.setattr(equity_collector, "collect_periods", lambda *a, **k: [
        sample, dict(sample, period_end="2025-06-30", total_revenue=100)])
    news = {"datetime": "2026-12-18T10:00:00Z", "headline": "Issuer earnings",
            "url": "https://example.org/news", "source": "Wire"}
    datasets = {"company": {"full_name": "Issuer Holdings Ltd"},
                "hk_income": [sample], "fundamental": {"revenue_growth_rolling_qoq": -2},
                "news": [news, dict(news, url="https://example.org/old", datetime="2024-01-01T00:00:00Z"),
                         dict(news, url="https://example.org/future", datetime="2026-12-22T10:00:00Z")]}

    class Sources:
        def read(self, source, key, seconds, fn):
            data = datasets.get(key[0])
            return data, {"status": "available" if data else "empty", "observed_at": now.isoformat()}

    data = equity_collector.collect_equity("HKStock", "1234", Sources())
    assert data["fundamental"]["revenue_growth"] == 20
    assert data["fundamental"]["revenue_growth_rolling_qoq"] == -2
    assert data["fundamental"]["field_metadata"]["profit_margin"]["period_type"] == "interim"
    assert len(data["news"]) == 1
    facts, sources, _ = _facts(data)
    assert facts["latest_news_published_at"][:10] == "2026-12-18"
    assert facts["news_status"] == "headline_only"
    assert facts["latest_financial_period_end"] == "2026-06-30"
    periods = [r for r in facts["observations[id,metric,value,unit,currency,date]"] if r[3] == "income_comparison"]
    assert periods[0][2]["ttm"]["net_income"] == 14
    assert [sources[r[0]]["date"] for r in periods] == ["2026-06-30", "2025-06-30"]
    assert not periods[0][2]["publication_time_known"]


def test_multiple_reports_on_one_financial_page_keep_their_filing_dates():
    sample = {"source": "eastmoney", "source_url": "https://example.org/financials",
              "period_type": "interim", "currency": "CNY", "total_revenue": 100}
    data = {"market": "HKStock", "symbol": "09636.HK", "timeframe": "1D", "research_evidence": {"status": "ready"},
            "financial_periods": [dict(sample, period_end="2026-06-30", filed="2026-08-31"),
                                  dict(sample, period_end="2025-06-30", filed="2025-08-26")]}
    facts, sources, _ = _facts(data)
    periods = [r for r in facts["observations[id,metric,value,unit,currency,date]"] if r[3] == "income_comparison"]
    assert [sources[r[0]]["date"] for r in periods] == ["2026-08-31", "2025-08-26"]
    assert facts["latest_financial_period_end"] == "2026-06-30"


def test_standalone_trailing_data_keeps_its_own_period_in_the_prompt():
    data = {"market": "HKStock", "symbol": "00001.HK", "timeframe": "1D", "research_evidence": {"status": "ready"},
            "financial_periods": [{"source": "yahoo", "currency": "HKD", "period_type": "ttm",
                                   "period_end": "2026-06-30", "total_revenue": 100}]}
    context, _, _ = _facts(data)
    assert context["latest_financial_period_end"] == "2026-06-30"
    assert "income_comparison.ttm.2026-06-30" in str(context)
    assert "income_comparison.interim" not in str(context)


def test_recent_fetch_does_not_make_old_financials_fresh():
    data = {"market": "HKStock", "symbol": "09636.HK", "collected_at": "2026-12-20T12:00:00Z",
            "price": {"price": 25}, "research_evidence": {"status": "ready"},
            "_meta": {"news_collection": {"status": "checked_empty"}},
            "financial_periods": [{"source": "yahoo", "currency": "CNY", "period_type": "annual",
                                   "period_end": "2025-12-31", "net_income": 100}]}
    snap = build_evidence_snapshot(data)
    snap["required_metrics"] = ["quote.price"]
    quality = assess_snapshot_quality(EvidenceSnapshotV1.model_validate(snap))
    assert {"insufficient_coverage", "stale_data"} <= set(quality.warnings)
    assert quality.overall_score <= 75
    assert quality.directional_conclusion_allowed
    assert len(quality.stale_evidence_ids) == 1


def test_symbol_cache_reused_across_users_and_copied_for_each_request(monkeypatch):
    app = Flask(__name__)
    monkeypatch.setattr(equity_client, "enabled", lambda *a: True)
    monkeypatch.setattr(equity_client, "credential", lambda *_: "test")
    monkeypatch.setenv("EQUITY_RESEARCH_URL", "http://test.invalid")
    monkeypatch.setenv("RESEARCH_MARKETS", "HKStock")
    now = datetime.now(timezone.utc)
    data = {"market": "HKStock", "symbol": "09636.HK", "financial_periods": [{"net_income": 100}],
            "research_evidence": {"id": "a" * 64, "status": "ready"}}
    cur = Mock()
    cur.fetchone.return_value = (data, now)

    @contextmanager
    def cursor(reader):
        assert reader
        yield cur

    def post(url, json, **kwargs):
        assert json == {"market": "HKStock", "symbol": "09636.HK"}
        result = equity_store.query(**json)
        return SimpleNamespace(status_code=200, json=lambda: result)

    monkeypatch.setattr(equity_store, "cursor", cursor)
    session = MagicMock()
    session.return_value.__enter__.return_value.post.side_effect = post
    monkeypatch.setattr(equity_client.requests, "Session", session)
    for user, symbol in ((1, "09636"), (2, "9636.HK")):
        with app.test_request_context():
            g.user_id = user
            result = equity_client.read("HKStock", symbol, "professional")
            assert result["data"]["financial_periods"][0]["net_income"] == 100
            result["data"]["financial_periods"].clear()
            assert equity_client.read("HKStock", symbol, "chat")["data"]["financial_periods"]
    assert session.call_count == 2
    lookups = [call.args[1] for call in cur.execute.call_args_list if "FROM evidence" in call.args[0]]
    assert [params[:2] for params in lookups] == [("HKStock", "09636.HK")] * 2


def test_independent_cache_expiry_and_provider_backoff(monkeypatch):
    clock = [0]
    monkeypatch.setenv("RESEARCH_SOURCES", "eastmoney,rss")
    monkeypatch.setattr(equity_collector, "monotonic", lambda: clock[0])
    monkeypatch.setattr(equity_collector, "sleep", lambda delay: None)
    sources = equity_collector.Sources()
    income, news = Mock(return_value=[1]), Mock(return_value=[2])
    for t in (0, 600, 901, 21601):
        clock[0] = t
        batch = equity_collector._Batch("09636.HK", sources)
        batch.fetch("hk_income", "eastmoney", income, 21600)
        batch.fetch("news", "rss", news, 900)
    assert income.call_count == 2 and news.call_count == 3
    error = requests.HTTPError(response=SimpleNamespace(status_code=500, headers={}))
    batch.fetch("hk_report_periods", "eastmoney", Mock(side_effect=error))
    assert batch.fetch("fundamental", "eastmoney", lambda: {"ok": True}) == {"ok": True}


def test_research_search_uses_news_only_when_general_providers_miss():
    service = SearchService.__new__(SearchService)
    service._config = {}
    fallback = Mock(return_value=SimpleNamespace(success=True, results=[1], to_list=lambda: [{"title": "event"}]))
    general = Mock(return_value=SimpleNamespace(success=False, results=[]))
    service._providers = [SimpleNamespace(name="GDELT", is_available=True, search=fallback),
                          SimpleNamespace(name="DuckDuckGo", is_available=True, search=general)]
    assert service.search_research("issuer") == [{"title": "event"}]
    general.assert_called_once()
    assert fallback.call_args.kwargs["days"] == 90
    service._providers = []
    assert service.search_research("issuer") == []


def test_web_read_pdf_is_limited_to_verified_disclosure_paths(monkeypatch):
    monkeypatch.setattr(research_web, "public_target", lambda url: ("www1.hkexnews.hk", "8.8.8.8"))
    pool = MagicMock()
    monkeypatch.setattr(research_web.urllib3, "HTTPSConnectionPool", pool)
    response = pool.return_value.request.return_value
    response.status, response.headers = 200, {"Content-Type": "application/pdf"}
    response.read.return_value = b"%PDF-1.5"
    parser = Mock(return_value="verified report")
    monkeypatch.setattr(research_web, "extract_disclosure_text", parser)
    url = "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0831/2026083102720.pdf"
    assert research_web.read_public_document(url)["text"] == "verified report"
    with pytest.raises(ValueError):
        research_web.read_public_document(url.replace("www1.hkexnews.hk", "example.org"))
    with pytest.raises(ValueError):
        research_web.read_public_document(url, max_bytes=4)
    parser.assert_called_once()
