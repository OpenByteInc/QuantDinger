"""Bounded company-board evidence for research only."""
import json
from unittest.mock import MagicMock

import pytest

from app.research import hiring
from app.research.equity_collector import Sources


@pytest.fixture
def body(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "hiring")
    stub = MagicMock()
    monkeypatch.setattr(hiring, "_body", stub)
    return stub


def test_no_network_for_missing_consent_or_unmapped_identity(body, monkeypatch):
    for market, symbol in (("HKStock", "09636.HK"), ("USStock", "UNKNOWN"), ("Crypto", "BTC"),
                           ("HKStock", "AAPL"), ("USStock", "https://example.org")):
        assert hiring.collect_hiring(market, symbol, Sources())[0] is None
    monkeypatch.setenv("RESEARCH_SOURCES", "rss")
    assert hiring.collect_hiring("USStock", "COIN", Sources())[1]["status"] == "disabled"
    body.assert_not_called()


def test_deduplication_cache_and_division_scope(body):
    row = {"company_name": "NetEase Games", "title": "Designer", "location": {"name": "Chicago"},
           "internal_job_id": 123, "applicant": "unrelated data"}
    body.return_value = json.dumps({"jobs": [row, {**row, "location": {"name": "London"}}], "meta": {"total": 2}})
    sources = Sources()
    hk, meta = hiring.collect_hiring("HKStock", "9999", sources)
    us, _ = hiring.collect_hiring("USStock", "NTES", sources)
    assert meta["status"] == "available" and hk["source"] == "greenhouse"
    assert hk["title"] == "NetEase Games" and hk["symbol"] == "09999.HK" and us["symbol"] == "NTES"
    assert hk["display_url"] == "https://job-boards.greenhouse.io/neteasegames"
    assert hk["source_url"] == "https://boards-api.greenhouse.io/v1/boards/neteasegames/jobs"
    assert hk["count"] == 1 and hk["observed_postings"] == 2
    assert hk["locations"] == ["Chicago", "London"] and hk["roles"] == ["Designer"]
    assert "applicant" not in str(hk)
    body.assert_called_once_with("https://boards-api.greenhouse.io/v1/boards/neteasegames/jobs")


@pytest.mark.parametrize("company,total,job_id", [("Other", 1, 11), ("Coinbase", 2, 11), ("Coinbase", 1, None)])
def test_never_save_wrong_issuer_partial_or_bad_ids_as_valid_counts(body, company, total, job_id):
    body.return_value = json.dumps({"jobs": [{"company_name": company, "internal_job_id": job_id}],
                                    "meta": {"total": total}})
    assert hiring.collect_hiring("USStock", "COIN", Sources())[0] is None


def test_public_first_page_keeps_only_listing_examples_and_total(body):
    page = {"searchResults": [{"postingTitle": "Engineer", "locations": [{"name": "Austin"}]}],
            "totalRecords": 316, "queryParams": {"page": "1"}, "filters": {}}
    body.return_value = json.dumps(json.dumps(page, separators=(",", ":")))
    apple, _ = hiring.collect_hiring("USStock", "aapl", Sources())
    assert apple["roles"] == ["Engineer"] and apple["locations"] == ["Austin"] and apple["count"] == 316
    body.return_value = json.dumps({"Code": 200, "Data": {"Count": 140, "Posts": [
        {"RecruitPostName": "Developer", "LocationName": "Shenzhen"}]}})
    tencent, _ = hiring.collect_hiring("HKStock", "HK700", Sources())
    assert tencent["count"] == 140 and tencent["sample_size"] == 1
    assert tencent["roles"] == ["Developer"] and tencent["locations"] == ["Shenzhen"]
    assert tencent["display_url"] == "https://careers.tencent.com/en-us/search.html"
    assert tencent["source_url"] == hiring._TENCENT


def test_public_api_failure_is_not_a_zero(body):
    for bad in ("{}", '{"Code":200,"Data":{"Count":0,"Posts":null}}', "<html>busy</html>"):
        body.return_value = bad
        assert hiring.collect_hiring("HKStock", "700", Sources())[0] is None
    body.return_value = '{"Code":200,"Data":{"Count":0,"Posts":[]}}'
    assert hiring.collect_hiring("HKStock", "700", Sources())[0]["count"] == 0


def test_trends_match_observed_scope_and_do_not_mutate_cached_source():
    now = {"market": "USStock", "symbol": "COIN", "source": "greenhouse", "scope": "test", "basis": "ids",
           "source_url": "https://boards-api.greenhouse.io/v1/boards/coinbase/jobs",
           "as_of": "2026-04-10T12:00:00Z", "count": 9}
    old = {**now, "as_of": "2026-04-02T15:00:00Z", "count": 12}
    invalid = [{**old, "symbol": "NET"}, {**old, "basis": "posts"}, {**old, "count": None},
               {**old, "as_of": "2026-04-11T12:00:00Z"}, {**old, "as_of": "2026-01-11T12:00:00Z"}, now]
    assert not hiring.with_trend(now, invalid)["comparisons"]
    valid = [old, old, {**old, "count": 0, "as_of": "2026-04-09T02:00:00Z"}]
    prior, earlier = hiring.with_trend(now, valid)["comparisons"]
    assert prior["change_pct"] is None and prior["change"] == 9
    assert earlier["change_pct"] == -25 and earlier["days_between"] == 8
    assert "comparisons" not in now


def test_no_redirect_or_unbounded_download(monkeypatch):
    get = MagicMock()
    monkeypatch.setattr(hiring.requests, "get", get)
    response = get.return_value.__enter__.return_value
    response.status_code = 302
    with pytest.raises(ValueError):
        hiring._body(hiring._TENCENT)
    assert get.call_args.kwargs["allow_redirects"] is False
    response.status_code = 200
    response.iter_content.return_value = iter([b"X" * 65536] * 32)
    with pytest.raises(ValueError):
        hiring._body(hiring._TENCENT)
