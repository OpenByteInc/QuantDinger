"""Offline checks for research scheduling, cross-symbol isolation and evidence coverage."""

from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import MagicMock, Mock

import pytest
import requests

from app.professional_report.builder import _macro_dimension_code
from app.research import equity_collector, equity_store
from app.services.research_agent import _coverage


@pytest.mark.parametrize("delay,expected", [(None, 60), (360, 60), (4, 4), (0, 0.25)])
def test_idle_listener_reuses_one_connection_and_rechecks_due_jobs(monkeypatch, delay, expected):
    conn = MagicMock()
    conn.notifies = []
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = (delay,)
    job = ("USStock", "MSFT", "lease")
    connect = Mock(return_value=conn)
    wait = Mock(return_value=([conn], [], []))
    monkeypatch.setattr(equity_store, "_connect", connect)
    monkeypatch.setattr(equity_store, "_claim", Mock(side_effect=[None, job]))
    monkeypatch.setattr(equity_store.select, "select", wait)
    jobs = equity_store.jobs()
    try:
        assert next(jobs) == job
        assert conn.autocommit
        assert cur.execute.call_args_list[0].args == ("LISTEN equity_refresh",)
        wait.assert_called_once_with([conn], [], [], expected)
        conn.poll.assert_called_once()
        connect.assert_called_once()
    finally:
        jobs.close()
    conn.close.assert_called_once()


@pytest.mark.parametrize("source", ["sec", "cninfo_pdf"])
@pytest.mark.parametrize("status", [404, 410, 429])
def test_per_document_misses_and_provider_limits(monkeypatch, source, status):
    monkeypatch.setattr(equity_collector, "allowed", lambda *args: True)
    monkeypatch.setattr(equity_collector, "sleep", lambda _: None)
    sources = equity_collector.Sources()
    response = requests.Response()
    response.status_code = status
    fetch = Mock(side_effect=requests.HTTPError(response=response))
    _, first = sources.read(source, "a", 600, fetch)
    sources.read(source, "a", 600, fetch)
    fetch.assert_called_once()
    value, other = sources.read(source, "b", 600, lambda: {"revenue": 42})
    if status == 429:
        assert (first["status"], other["status"]) == ("failed", "cooldown")
        assert value is None
    else:
        assert (first["status"], other["status"]) == ("empty", "available")
        assert value == {"revenue": 42}


@pytest.fixture
def yahoo(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "yahoo")
    monkeypatch.setattr(equity_collector, "monotonic", lambda: 100)
    monkeypatch.setattr(equity_collector, "utc", lambda: datetime(2026, 4, 1, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(equity_collector, "sleep", Mock())
    return equity_collector.Sources()


@pytest.mark.parametrize("dataset", ["financial_periods", "hk_chart"])
@pytest.mark.parametrize("status", [404, 410, 403, 503, None])
def test_optional_hk_failure_keeps_yahoo_quote_and_daily_available(yahoo, dataset, status):
    response = requests.Response()
    response.status_code = status
    failure = requests.HTTPError(response=response) if status else requests.Timeout()
    fetch = Mock(side_effect=failure)
    key = (dataset, "00700.HK")
    missing = status in (404, 410)
    _, meta = yahoo.read("yahoo", key, 600, fetch)
    assert meta["status"] == ("empty" if missing else "failed")
    for feed in ("quote", "daily", "hk_chart" if dataset == "financial_periods" else "financial_periods"):
        assert yahoo.read("yahoo", (feed, "other"), 60, lambda: "available")[0] == "available"
        equity_collector.sleep.assert_called_with(0.5)
    assert yahoo.read("yahoo", key, 600, fetch)[1]["status"] == ("empty" if missing else "cooldown")
    fetch.assert_called_once()
    _, other = yahoo.read("yahoo", (dataset, "00388.HK"), 600, lambda: "ok")
    assert other["status"] == ("available" if missing else "cooldown")


@pytest.mark.parametrize("first", ["financial_periods", "quote", "hk_chart"])
@pytest.mark.parametrize("retry", ["7200", "Wed, 01 Apr 2026 14:00:00 GMT"])
def test_yahoo_rate_limit_and_retry_after_are_shared(yahoo, monkeypatch, first, retry):
    response = requests.Response()
    response.status_code = 429
    response.headers["Retry-After"] = retry
    assert yahoo.read("yahoo", ("quote", "cached"), 60, lambda: "ok")[0] == "ok"
    fetch = Mock(side_effect=requests.HTTPError(response=response))
    assert yahoo.read("yahoo", (first, "limited"), 60, fetch)[1]["status"] == "failed"
    assert yahoo.read("yahoo", ("quote", "cached"), 60, pytest.fail)[0] == "ok"
    monkeypatch.setattr(equity_collector, "monotonic", lambda: 100 + 7100)
    for feed in ("quote", "daily", "hk_chart", "financial_periods"):
        assert yahoo.read("yahoo", (feed, "other"), 60, pytest.fail)[1]["status"] == "cooldown"
    monkeypatch.setattr(equity_collector, "monotonic", lambda: 100 + 7201)
    assert yahoo.read("yahoo", (first, "recovered"), 60, lambda: "ok")[0] == "ok"


def test_yahoo_statements_and_prices_use_one_request_budget(yahoo):
    for i in range(10):
        feed = ("financial_periods", "quote", "hk_chart", "daily")[i % 4]
        assert yahoo.read("yahoo", (feed, i), 60, lambda: "ok")[0] == "ok"
        if i:
            equity_collector.sleep.assert_called_with(0.5)
    for feed in ("quote", "financial_periods"):
        assert yahoo.read("yahoo", (feed, "other"), 60, pytest.fail)[1]["status"] == "budget"


def test_hibor_preserves_available_tenor_and_period():
    payload = {"macro": {"HKMA": {"as_of": "2025-01-01", "three_month_pct": 3.14}}}
    assert _macro_dimension_code(payload, "HKStock")["facts"] == [
        {"metric": "hibor_3m", "value": "3.140", "unit": "%", "period": "2025-01-01"}
    ]


def test_specific_fundamentals_do_not_require_a_five_year_series():
    data = {"market_cap": 100, "financial_statements": {"latest_quarter": {"net_income": 0}},
            "points": [{"year": 2025}]}
    evidence = [{"domain": "fundamentals", "kind": "structured", "data": data, "id": "A"}]

    def check(*fields):
        return _coverage({"domain": "fundamentals", "fields": fields}, evidence, 5)["status"]

    assert check("market_cap", "financial_statements.latest_quarter.net_income") == "supported"
    assert check("financial_statements.latest_quarter.revenue") == "partial"
    assert check("points") == check() == "partial"


def test_slow_disclosure_does_not_block_unrelated_documents(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "cninfo_pdf")
    monkeypatch.setattr(equity_collector, "sleep", lambda _: None)
    sources = equity_collector.Sources()
    slow = Mock(side_effect=TimeoutError("Disclosure download budget exceeded"))
    for _ in range(2):
        assert sources.read("cninfo_pdf", "slow", 3600, slow)[1]["status"] == "timeout"
    slow.assert_called_once()
    assert sources.read("cninfo_pdf", "next", 3600, lambda: "ok")[0] == "ok"


@pytest.mark.parametrize("market,symbol", [("HKStock", "00700"), ("USStock", "AAPL")])
def test_market_and_disclosure_requests_overlap_but_merge_separately(monkeypatch, market, symbol):
    both = Barrier(2, timeout=4)

    class Sources:
        def read(self, source, key, seconds, fn):
            if key[0] in ("quote", "filings", "disclosures"):
                both.wait()
            return None, {"status": "empty"}

    monkeypatch.setattr(equity_collector, "window", lambda *args: ([], ["2025-01-01"]))
    result = equity_collector.collect_equity(market, symbol, Sources())
    evidence = result["research_evidence"]
    assert evidence["status"] == "partial"
    assert "quote" in evidence["gaps"]
    assert ("filings" if market == "USStock" else "disclosures") in evidence["sources"]


def test_budget_delays_only_throttled_job_until_recovery(monkeypatch):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    now = 0
    monkeypatch.setattr(equity_collector, "utc", lambda: start + timedelta(seconds=now))
    monkeypatch.setattr(equity_collector, "monotonic", lambda: now)
    monkeypatch.setattr(equity_collector, "sleep", lambda _: None)
    monkeypatch.setenv("RESEARCH_SOURCES", "sec,tencent")
    sources = equity_collector.Sources()
    for i in range(10):
        now = i
        assert sources.read("sec", i, 300, lambda: "available")[0]
    now = 13
    _, meta = sources.read("sec", 10, 300, pytest.fail)
    assert meta == {"status": "budget", "retry_at": (start + timedelta(minutes=1)).isoformat()}
    assert sources.read("sec", 0, 300, pytest.fail)[0] == "available"
    assert sources.read("tencent", 10, 300, lambda: "ok")[0] == "ok"
    cursor = MagicMock()
    monkeypatch.setattr(equity_store, "cursor", cursor)
    job = ("USStock", "ABC", "original-lease")
    equity_store.complete(job, {"research_evidence": {"sources": {"filings": meta}}})
    execute = cursor.return_value.__enter__.return_value.execute
    execute.assert_called_once()
    sql, args = execute.call_args.args
    assert "UPDATE requests SET lease=NULL" in sql and "AND lease=%s" in sql
    assert "INSERT" not in sql and args == (meta["retry_at"], *job)
    assert equity_store.budget_retry_at({"research_evidence": {"sources": {"news": meta}}}) is None
    now = 60
    assert sources.read("sec", 10, 300, lambda: "ok")[0] == "ok"
