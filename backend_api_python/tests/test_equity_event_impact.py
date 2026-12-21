"""Research news and trading-session event windows without network requests."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock
from urllib.parse import quote
from xml.sax.saxutils import escape

import pytest

from app.data_providers import asset_events
from app.research import equity_collector
from app.research.event_impact import _window, fetch_news_snippets, rank_events


NOW = datetime(2025, 12, 4, 12, tzinfo=timezone.utc)
ARTICLE = "https://publisher.example/abc?lang=en&topic=results"
CLICK = "https://www.bing.com/news/apiclick.aspx?url="


def _item(title, summary="ACME earnings beat estimates", link=CLICK + quote(ARTICLE, safe=""),
          stamp="Fri, 28 Nov 2025 09:30:00 GMT"):
    return (
        f"<item><title>{escape(title)}</title><description>{escape(summary)}</description>"
        f"<pubDate>{stamp}</pubDate><link>{escape(link)}</link><news:Source>Example Wire</news:Source></item>"
    )


def _feed(*items):
    return ('<rss xmlns:news="urn:news"><channel>' + "".join(items) + "</channel></rss>").encode()


def _http(content, status=200):
    http = MagicMock()
    response = http.get.return_value.__enter__.return_value
    response.status_code = status
    response.iter_content.return_value = [content[:37], content[37:]]
    return http


def test_news_snippets_are_attributable_dated_and_limited_to_one_feed_request():
    http = _http(_feed(
        _item("<b>Results</b>", "ACME reported <i>earnings</i>"),
        _item("Unrelated firm", "Macme outlets expanded"),
        _item("ACME", summary=""),
        _item("ACME", stamp="unknown"),
        _item("ACME", link=ARTICLE),
        _item("ACME", link=CLICK + "http://publisher.example/"),
        _item("ACME", link=CLICK + "https://user@publisher.example/"),
    ))
    rows = fetch_news_snippets("USStock", "ACME", "Acme Inc.", http=http)
    assert len(rows) == 1
    assert rows[0] == {
        "headline": "Results", "summary": "ACME reported earnings", "source": "Example Wire",
        "url": ARTICLE, "datetime": "2025-11-28T09:30:00Z", "asset_relevance": "direct",
        "event_kind": "news", "evidence_depth": "snippet", "sentiment": "unknown",
    }
    http.get.assert_called_once()
    assert http.get.call_args.args == ("https://www.bing.com/news/search",)
    assert http.get.call_args.kwargs["allow_redirects"] is False


def test_hk_news_requires_an_issuer_name_and_skips_numeric_matches():
    http = _http(_feed(_item("700 users", "700 units"), _item("Example launches product", "New orders")))
    assert not fetch_news_snippets("HKStock", "00700.HK", "", http=http)
    http.get.assert_not_called()
    rows = fetch_news_snippets("HKStock", "00700.HK", "Example Holdings Limited", http=http)
    assert http.get.call_args.kwargs["params"]["q"] == "Example"
    assert [row["headline"] for row in rows] == ["Example launches product"]


@pytest.mark.parametrize("body,status", [
    (b"<!DOCTYPE rss>" + _feed(_item("ACME")), 200),
    (_feed(_item("ACME")) + b" " * 1_000_000, 200),
    (_feed(_item("ACME")), 302),
    (_feed(), 200),
], ids=["doctype", "oversized", "redirect", "empty"])
def test_unusable_feed_has_no_evidence(body, status):
    assert fetch_news_snippets("USStock", "ACME", "ACME", http=_http(body, status)) == []


def test_rank_events_rejects_noise_and_prefers_snippets_over_duplicate_titles():
    rows = [
        {"headline": "Acme announces results - Wire", "source": "Wire"},
        {"headline": "ACME announces results!", "summary": "Quarterly earnings", "source": "Issuer"},
        {"headline": "An interview"},
        {"headline": "Acme stock price today"},
        {"headline": "ACME (ACME.DE) earnings"},
        {"headline": "Example 異動快報"},
        {"headline": ""},
    ]
    chosen = rank_events(rows, "USStock", [], NOW)
    assert [row["topic"] for row in chosen] == ["earnings", "other"]
    assert chosen[0]["source"] == "Issuer"
    assert all("observed_window" not in row for row in chosen)
    assert len(rank_events([{"headline": f"News {i}"} for i in range(25)], "USStock", [], NOW)) == 10
    assert rank_events([], "HKStock", [], NOW) == []


def test_weekly_feed_does_not_lose_breaking_news_in_second_half_or_match_publisher():
    http = Mock()
    http.get.return_value.content = _feed(
        *[_item(f"Unrelated {i}") for i in range(98)],
        "<item><title>Peer announces earnings - Acme</title><source>Acme</source></item>",
        _item("Acme appoints new CEO", stamp="Thu, 4 Dec 2025 11:30:00 GMT"),
    )
    rows = asset_events.fetch_news_rss("USStock", "ACME", "Acme Inc.", http=http)
    assert [row["headline"] for row in rows] == ["Acme appoints new CEO"]
    assert rows[0]["datetime"] == "2025-12-04T11:30:00Z"


def test_issuer_headlines_add_one_cached_mainland_title_search_when_hk_feed_empty(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "rss")
    monkeypatch.setattr(equity_collector, "sleep", lambda _: None)
    http = Mock()
    http.side_effect = [
        Mock(content=_feed()),
        Mock(content=_feed(_item("测试科技斥资回购股份"), _item("无关公司业绩"))),
    ]
    monkeypatch.setattr(asset_events.requests, "get", http)
    sources = equity_collector.Sources()
    for _ in range(2):
        batch = equity_collector._Batch("01234.HK", sources)
        rows, feeds = equity_collector._issuer_headlines(batch, "HKStock", "测试科技控股有限公司", ())
        assert [row["headline"] for row in rows] == ["测试科技斥资回购股份"]
        assert feeds["news"]["status"] == "empty"
        assert feeds["news_mainland"]["status"] == "available"
    assert http.call_count == 2
    assert http.call_args.kwargs["params"] == {
        "hl": "zh-CN", "gl": "CN", "ceid": "CN:zh-Hans", "q": 'intitle:"测试科技" when:7d',
    }


def test_day_feed_uses_same_budget_and_failure_keeps_weekly_results(monkeypatch):
    monkeypatch.setenv("RESEARCH_SOURCES", "rss")
    monkeypatch.setattr(equity_collector, "sleep", lambda _: None)
    http = Mock(side_effect=[Mock(content=_feed(*[_item(f"Acme {i}") for i in range(12)])), TimeoutError()])
    monkeypatch.setattr(asset_events.requests, "get", http)
    sources = equity_collector.Sources()
    rows, feeds = equity_collector._issuer_headlines(
        equity_collector._Batch("ACM", sources), "USStock", "Acme Inc.", ())
    assert len(rows) == 12
    assert feeds["news_day"]["status"] == "failed"
    assert len(sources.calls["rss"]) == 2
    assert http.call_args.kwargs["params"]["q"] == '("Acme" OR "ACM") when:1d'
    monkeypatch.setenv("RESEARCH_SOURCES", "")
    rows, feeds = equity_collector._issuer_headlines(
        equity_collector._Batch("01234.HK", sources), "HKStock", "测试科技", ())
    assert not rows and list(feeds) == ["news"]
    assert feeds["news"]["status"] == "disabled"
    assert http.call_count == 2


def test_compact_headlines_keep_latest_news_and_distinct_recent_risks():
    def row(title, hours):
        return {"headline": title, "datetime": (NOW - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")}

    rows = [row("Old board asks for resignation", 97), row("Company update", 1),
            *[row(f"Supply update {i}", i + 2) for i in range(12)],
            row("Board consulted officials on executive return", 62),
            row("Regulator opens probe", 18), row("Related investigation", 19)]
    chosen = rank_events(rows, "USStock", [], NOW)
    assert [entry["headline"] for entry in chosen[:3]] == [
        "Company update", "Regulator opens probe", "Board consulted officials on executive return"]
    assert len(chosen) == 10
    assert all("Old board" not in entry["headline"] for entry in chosen)
    assert all("sentiment" not in entry for entry in chosen)


def test_compact_news_diversifies_coverage_and_full_feed_keeps_recent_summary():
    def row(title, hour, source="Wire"):
        return {"headline": title, "source": source, "datetime": f"2025-12-04T{hour:02d}:00:00Z"}

    rows = [row("Company update", 11), row("公司回購股份", 10), row("公司回购股份", 9),
            row("Earnings report", 8, "Other wire"), *[row(f"More news {i}", 7) for i in range(20)],
            row("Issuer interview - Wire", 2),
            dict(row("Issuer interview", 1, "Original"), summary="Issuer comments on expansion",
                 evidence_depth="snippet", url=ARTICLE)]
    chosen = rank_events(rows, "HKStock", [], NOW)
    assert len(chosen) == 10
    assert [event["headline"] for event in chosen[:4]] == [
        "Company update", "公司回購股份", "Earnings report", "Issuer interview"]
    assert chosen[3]["source"] == "Original" and chosen[3]["url"] == ARTICLE
    assert chosen[3]["datetime"] == "2025-12-04T01:00:00Z"
    assert any(event["headline"] == "公司回购股份" for event in chosen)


@pytest.mark.parametrize(("title", "topic"), [
    ("公司發布盈警，盈利將下滑", "guidance"),
    ("監管機構調查新合資項目", "regulation"),
    ("Acme to form joint venture", "deal"),
    ("股份回購", "capital_return"),
    ("Company announces convertible debt", "financing"),
    ("公告新訂單", "operations"),
    ("董事會要求首席執行官辭任", "governance"),
    ("Acme denies reports its CEO will step down", "governance"),
    ("Acme appoints new CEO", "governance"),
    ("Acme launches a new circuit board", "operations"),
])
def test_event_topics_and_priority(title, topic):
    event, = rank_events([{"headline": title}], "HKStock", [], NOW)
    assert event["topic"] == topic


@pytest.mark.parametrize("market,prior,close", [
    ("USStock", "2025-11-26", "2025-11-28T13:00:00-05:00"),
    ("HKStock", "2025-11-27", "2025-11-28T16:00:00+08:00"),
])
@pytest.mark.parametrize("seconds", [-18000, -1, 0, 3600])
def test_first_close_strictly_after_publication_including_short_days_and_weekends(market, prior, close, seconds):
    sessions = [prior, "2025-11-28", "2025-12-01", "2025-12-02", "2025-12-03"]
    bars = [{"session": day, "close": price, "adjustment": "test"}
            for day, price in zip(sessions, [100, 110, 99, 125, 121])]
    stamp = datetime.fromisoformat(close) + timedelta(seconds=seconds)
    row = {"headline": "Results", "datetime": stamp.isoformat()}
    event, = rank_events([row], market, bars, NOW)
    reaction = event["observed_window"]
    index = 1 if seconds < 0 else 2
    assert reaction["first_session"] == sessions[index] and reaction["base_session"] == sessions[index - 1]
    assert reaction["third_session"] == sessions[index + 2]
    assert reaction["return_pct"] == (10 if seconds < 0 else -10)
    assert reaction["three_session_return_pct"] == (25 if seconds < 0 else 10)
    assert reaction["adjustment"] == "test" and "observed_window" not in row


def test_unfinished_or_undated_market_window_cannot_create_a_return():
    bars = [{"session": "2025-11-26", "close": 100}, {"session": "2025-11-28", "close": 103}]
    rows = [{"headline": f"Issuer {i}", "datetime": stamp}
            for i, stamp in enumerate(["2025-11-28T12:00:00Z", "2025-11-27T12:00:00", "bad", None])]
    before = datetime(2025, 11, 28, 17, 59, tzinfo=timezone.utc)
    assert all("observed_window" not in row for row in rank_events(rows, "USStock", bars, before))
    after = rank_events(rows, "USStock", bars, NOW)
    assert len(after) == 4 and sum("observed_window" in row for row in after) == 1
    result = next(row["observed_window"] for row in after if "observed_window" in row)
    assert result["return_pct"] == 3 and "three_session_return_pct" not in result
    assert _window(rows[0]["datetime"], [(NOW, bars[0])]) == {}


def test_volume_multiple_uses_twenty_preceding_sessions_only():
    closes = [(NOW - timedelta(days=20 - i), {"session": str(i), "close": 100, "volume": 10})
              for i in range(21)]
    closes[-1][1]["volume"] = 45
    stamp = (NOW - timedelta(hours=1)).isoformat()
    assert _window(stamp, closes)["volume_vs_prior_20x"] == 4.5
    assert "volume_vs_prior_20x" not in _window(stamp, closes[1:])
    closes[-2][1]["close"] = 0
    assert not _window(stamp, closes)
