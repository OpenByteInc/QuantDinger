"""Portfolio news coverage through the actual report assembly, without any external calls."""
import json
from collections import Counter
from datetime import datetime
from threading import Event

import pytest

from app.data_providers import asset_events
from app.services.asset_overview import book, briefing, daily, insights, report_format, valuation
from app.services.asset_overview.notification_locales import LABELS, NEWS_COVERAGE

NOW = int(datetime.fromisoformat("2026-12-17T00:04:47+00:00").timestamp())
SYMBOLS = ("600498", "002436", "000001", "000002")


def story(headline, age=3600, **kwargs):
    return dict(headline=headline, source="Publisher", datetime=daily.utc(NOW - age),
                asset_relevance="direct", **kwargs)


def feed(*items, status="available", providers=None):
    return dict(news=list(items), collection=dict(status=status, providers=providers or {}))


def portfolio(at=NOW):
    rows = [dict(market="CNStock", symbol=s, quantity=10, currency="CNY", mark=70, value=100, pnl=5)
            for s in SYMBOLS]
    live = dict(id="private", paper=False, total=400, rows=rows)
    paper = dict(id="private-paper", paper=True, total=1, rows=[dict(rows[0], symbol="PAPER")])
    accounts = [live, paper]
    snap = dict(at=at, fxTime=at, accounts=accounts, rates={"CNY": 1 / 7},
                paper=valuation.summarize(accounts, 30, True), **valuation.summarize(accounts, 30, False))
    daily.roll_days(snap, book.empty(), {})
    return snap


@pytest.fixture
def captured(monkeypatch):
    contexts = []
    monkeypatch.setattr(daily, "_search_names", lambda *_: {})
    monkeypatch.setattr(daily, "financial_evidence", lambda *_: [])

    def model(uid, instruction, content):
        assert "private" not in content and "PAPER" not in content
        contexts.append(json.loads(content))
        return "600498 has an order update."

    monkeypatch.setattr(insights, "ask", model)
    return contexts


def test_four_holdings_multiple_events_and_repeat_suppression(captured, monkeypatch):
    calls = []
    monkeypatch.setattr(daily, "_search_names", lambda *_: {("CNStock", "600498"): "烽火通信"})
    feeds = {s: feed(story("Operating margin change", age=5 * daily.DAY)) for s in SYMBOLS}
    feeds[SYMBOLS[0]]["news"].extend([
        story("New supply deal for the next quarter"), story("New supply deal for the next quarter - Publisher"),
        story("Expired acquisition", age=8 * daily.DAY), story("Future earnings", age=-60)])
    def collect(market, symbol, name=""):
        if symbol == "600498":
            assert name == "烽火通信"
        calls.append((market, symbol))
        return feeds[symbol]
    monkeypatch.setattr(asset_events, "collect_asset_events", collect)
    summary = {}
    first = portfolio()
    first["accounts"][0]["rows"].append(dict(first["accounts"][0]["rows"][0]))
    text = insights.daily_review(7, first, "zh-CN", 30, summary=summary)
    assert Counter(calls) == Counter(("CNStock", s) for s in SYMBOLS)
    items = captured[0]["news"]["items"]
    assert len(items) == 5 and {r["symbol"] for r in items[:4]} == set(SYMBOLS)
    assert all(s in text.splitlines()[-1] for s in SYMBOLS)
    assert "烽火通信 (600498) 2 条" in text
    assert [r["newEvents"] for r in summary["newsCoverage"]] == [2, 1, 1, 1]
    assert items[0]["exposure"]["net"] == 1400
    assert "basis" not in json.dumps(captured)
    feeds[SYMBOLS[2]]["news"].append(story("Board approves dividend", age=-3600))
    previous = dict(at=NOW, summary=summary)
    insights.daily_review(7, portfolio(NOW + daily.DAY), "en-US", 30, previous=previous)
    news = captured[-1]["news"]
    assert {(i["symbol"], i["headline"]) for i in news["items"]} == {
        ("600498", "Future earnings"), ("000001", "Board approves dividend")}
    assert sum(r["newEvents"] for r in news["coverage"]) == 2


def test_mixed_outcomes_are_visible_even_when_model_only_writes_one_symbol(captured, monkeypatch):
    def fetch(market, symbol):
        if symbol == "002436":
            return feed(status="checked_empty")
        if symbol == "000001":
            raise ConnectionError()
        if symbol == "000002":
            return feed(story("Regulatory investigation"), providers={
                "news_rss": {"status": "fetch_failed"}, "cninfo_disclosures": {"status": "available"}})
        return feed(story("Issuer wins supply deal"))
    monkeypatch.setattr(asset_events, "collect_asset_events", fetch)
    snap = portfolio()
    snap["accounts"][0]["rows"][3].update(value=None, mark=None)
    summary = {}
    report = insights.daily_review(7, snap, "zh-CN", 30, summary=summary)
    news = captured[0]["news"]
    assert news["checked"] == ["600498", "002436", "000002"] and news["failed"] == ["000001"]
    assert next(i for i in news["items"] if i["symbol"] == "000002")["exposure"] is None
    assert [r["status"] for r in summary["newsCoverage"]] == ["complete", "complete", "failed", "partial"]
    assert "未发现新线索 002436" in report and "查询失败 000001" in report and "部分来源不可用 000002" in report
    assert "有新线索 600498 1 条, 000002 1 条" in report
    assert set(NEWS_COVERAGE) == set(LABELS)
    for locale in LABELS:
        line = report_format.news_coverage(summary["newsCoverage"], locale)
        assert all(s in line for s in SYMBOLS)


def test_timeout_preserves_finished_searches_and_excludes_cash(monkeypatch, captured):
    blocker = Event()
    def fetch(market, symbol):
        if symbol == "002436":
            blocker.wait(3)
        return feed(story("Issuer announces earnings"))
    monkeypatch.setattr(daily, "NEWS_TIMEOUT", 0.3)
    monkeypatch.setattr(asset_events, "collect_asset_events", fetch)
    rows = [dict(market="CNStock", symbol=s) for s in SYMBOLS]
    rows.extend([dict(market="Cash", symbol="CNY"), dict(market="Other", symbol="ITEM")])
    try:
        news = daily.headlines(rows, NOW)
    finally:
        blocker.set()
    assert len(news["items"]) == 3 and news["failed"] == ["002436"]
    assert [r["status"] for r in news["coverage"]] == ["complete", "timeout", "complete", "complete", "unsupported"]


def test_same_ticker_in_two_markets_never_shares_lookup_state(monkeypatch, captured):
    def fetch(market, symbol):
        if market == "Crypto":
            return feed(status="fetch_failed")
        return feed(story("Quarterly earnings release"))
    monkeypatch.setattr(asset_events, "collect_asset_events", fetch)
    snap = portfolio()
    rows = snap["accounts"][0]["rows"]
    rows[:] = [dict(rows[0], market=m, symbol="ABC") for m in ("USStock", "Crypto")]
    report = insights.daily_review(7, snap, "en-US", 30)
    assert "New items USStock/ABC" in report
    assert "Lookup failed Crypto/ABC" in report
    assert [e["market"] for e in captured[0]["news"]["items"]] == ["USStock"]


def test_compact_input_keeps_every_instrument_and_story(monkeypatch, captured):
    def fetch(market, symbol):
        return feed(*(story(f"Quarterly earnings update {i}", age=i + 1) for i in range(8)))

    monkeypatch.setattr(asset_events, "collect_asset_events", fetch)
    positions = [dict(market="CNStock", symbol=str(600000 + i), value=100) for i in range(300)]
    news = daily.headlines(positions, NOW)
    payload = dict(positions=positions, news=news)
    raw = briefing.model_input(payload)
    packed = json.loads(raw)

    def restored(table):
        return [{**table["shared"], **dict(zip(table["columns"], row))} for row in table["rows"]]

    assert restored(packed["positions"]) == positions
    assert restored(packed["news"]["coverage"]) == news["coverage"]
    items = restored(packed["news"]["items"])
    assert items == news["items"]
    assert Counter(i["symbol"] for i in items) == {p["symbol"]: 8 for p in positions}
    assert len(raw) < len(json.dumps(payload, separators=(",", ":")))
