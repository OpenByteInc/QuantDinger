import json
from datetime import datetime, timezone

import pytest

from app.services.asset_overview import daily, insights, sources, valuation
from app.services.asset_overview.book import Invalid, empty
from app.services.market_schedule import valid_us_portfolio_mark


def dt(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("observed,valid", [
    ("2026-12-11T05:00:00", False), ("2026-12-11T21:00:02", True),
    ("2026-12-12T00:59:00", False), ("2026-12-10T21:00:00", False),
    ("2026-12-11T20:59:00", True), ("2026-12-14T15:10:00", False),
])
def test_weekend_regular_marks(observed, valid):
    assert valid_us_portfolio_mark(dt(observed).timestamp(), dt("2026-12-13T14:30:00")) is valid


def test_early_close_and_intraday():
    assert valid_us_portfolio_mark(dt("2026-11-27T18:00").timestamp(), dt("2026-11-28"))
    assert not valid_us_portfolio_mark(dt("2026-11-27T21:00").timestamp(), dt("2026-11-28"))
    assert valid_us_portfolio_mark(dt("2026-12-11T15:00").timestamp(), dt("2026-12-11T15:15"))
    assert not valid_us_portfolio_mark(dt("2026-12-11T15:00").timestamp(), dt("2026-12-11T15:30"))


def test_marks_are_not_shared_between_sessions(monkeypatch):
    from app.data_sources import DataSourceFactory
    from app.services import market_schedule
    from app.services.market_data_service import market_data
    from app.services.portfolio import pricing
    provider = DataSourceFactory.get_source("USStock")
    monkeypatch.setattr(market_data, "prefix", lambda *_: "")
    monkeypatch.setattr(pricing, "get_single_price", lambda *_: {"price": 123})
    monkeypatch.setattr(market_schedule, "valid_us_portfolio_mark", lambda stamp: stamp == 42)
    raw = dict(last=110, quote_time=42, quote_source="regular")
    monkeypatch.setattr(provider, "regular_quote", lambda *_: raw)
    assert sources.portfolio_quote("USStock", "A")["price"] == 110
    raw["quote_time"] = 41
    assert sources.portfolio_quote("USStock", "A") == {}
    monkeypatch.setattr(market_data, "prefix", lambda *_: "feed:override")
    assert sources.portfolio_quote("USStock", "A")["price"] == 123


def test_automatic_marks_preserve_user_and_broker_prices(monkeypatch):
    account = dict(id="manual", name="manual", paper=False, kind="manual", enabled=True)
    state = dict(empty(), accounts=[account, dict(account, id="api", kind="api")])
    row = dict(market="USStock", symbol="TEST", quantity=1, cost=20, currency="USD", account="manual")
    state["positions"] = [row, dict(row, symbol="FIX", price=33)]
    monkeypatch.setattr(sources, "rates", lambda: {"USD": 1})
    monkeypatch.setattr(sources, "external", lambda *_: ([dict(row, price=22)], 22, "USD", True))
    monkeypatch.setattr(sources, "quotes", lambda keys: {k: dict(price=21, source="regular", at=100) for k in keys})
    snap = valuation.snapshot(1, state, [], {})
    assert [(r["mark"], r["markSource"]) for a in snap["accounts"] for r in a["rows"]] == [
        (21, "regular"), (33, "fixed"), (22, "broker")]
    assert snap["accounts"][0]["rows"][0]["markAt"] == 100
    monkeypatch.setattr(sources, "quotes", lambda _: {})
    stale = valuation.snapshot(1, state, [], snap)
    assert stale["missing"] == ["manual"] and stale["total"] == 54


def sample(at, price, fx=1, total=100, quantity=2, *, paper=False):
    leg = dict(market="HKStock", symbol="00001.HK", currency="HKD", mark=price,
               quantity=quantity, value=quantity * price * fx, pnl=2)
    account = dict(id="internal", name="private", rows=[leg], total=total, paper=paper)
    return dict(at=at, accounts=[account], rates={"HKD": fx},
                paper=valuation.summarize([account], 30, True),
                **valuation.summarize([account], 30, False))


def test_utc_days_fx_deposits_and_unexplained():
    state = empty()
    start = sample(86399, 10)
    daily.roll_days(start, state, {})
    end = sample(172799, 13, 1.1, total=150)
    state["flows"] = 40
    daily.roll_days(end, state, start)
    today = sample(172801, 14, 1.1, total=151, quantity=3)
    daily.roll_days(today, state, end)
    changes = daily.changes(today, False)
    day = changes["previous_day"]
    assert day["return_ratio"] is None
    assert changes["today"]["return_ratio"] == 1 / 150
    assert (day["pnl"], day["price_effect"], day["fx_effect"], day["unexplained"]) == (10, 6.6, 2, 1.4)
    assert changes["today"]["unexplained"] == 1
    assert changes["today"]["main_price_effects"] == []
    assert not daily.changes(today, True)
    assert not daily.attribution(start["dailyBases"]["live"][0], today["dailyBases"]["live"][0], "same")


def test_first_day_and_changed_scope():
    state = empty()
    snap = {}
    for n in range(6):
        old = snap
        snap = sample(100 + n, 10 + n, total=100 + n * 2, paper=True)
        daily.roll_days(snap, state, old)
    changes = daily.changes(snap, True)
    assert not changes["previous_day"] and not changes["today"]
    assert changes["since_first_sample"]["pnl"] == 10
    assert len(snap["dailyBases"]["paper"]) == 2
    later = sample(86402, 19, paper=True)
    daily.roll_days(later, dict(state, paperEpoch=2), snap)
    assert not daily.changes(later, True)["today"]
    assert len(later["dailyBases"]["paper"]) == 1
    later["accounts"][0]["id"] = "different"
    daily.roll_days(later, state, snap)
    assert not daily.changes(later, True)["today"]
    missing = sample(4 * 86400, 22, paper=True)
    daily.roll_days(missing, state, later)
    assert not daily.changes(missing, True)["today"]


def test_news_filters_and_budget(monkeypatch):
    from app.data_providers import asset_events
    def events(market, symbol):
        if symbol == "S1":
            raise RuntimeError()
        story = dict(headline="Issuer announced earnings", datetime="2026-12-12T12:00:00Z", source="publisher", asset_relevance="direct")
        return {"news": [dict(story, headline="old", datetime="2026-11-01T00:00:00Z"),
                         dict(story, headline="future", datetime="2026-12-15T12:00:00Z"),
                         dict(story, headline="Ticker Stock Price Today | Quotes & News"),
                         dict(story, headline="generic market update", asset_relevance="background"),
                         dict(story, headline="Company founder gives personal opinion on another industry")
                         if symbol == "S0" else story, story],
                "collection": {"status": "available"}}
    monkeypatch.setattr(asset_events, "collect_asset_events", events)
    ranked = [dict(symbol="S" + str(i), market="USStock") for i in range(10)]
    data = daily.headlines(ranked, dt("2026-12-13").timestamp())
    assert len(data["checked"]) == 6 and data["failed"] == ["S1"]
    assert [i["headline"] for i in data["items"]] == ["Issuer announced earnings"]


def test_hedge_scenario():
    legs = [dict(market="Crypto", symbol="BTC/USDT", value=200),
            dict(market="Crypto", symbol="BTC/USDT", contract=True, notional=150, side="short")]
    risk = daily.risks(legs)[0]
    assert risk["gross_usd"] == 350 and risk["minus_10pct_price_effect_usd"] == -5


def test_report_omits_coverage_and_discards_cached_values(monkeypatch):
    snap = sample(1000, 12, paper=True)
    snap["accounts"].append(dict(id="offline", stale=True, total=900, paper=True,
                                 rows=[dict(market="USStock", symbol="STALE", value=900)]))
    snap["paper"] = valuation.summarize(snap["accounts"], 30, True)
    monkeypatch.setattr(daily, "headlines", lambda *_: {"items": []})
    monkeypatch.setattr(insights, "ask", lambda uid, prompt, content: content)
    header, data = insights.daily_review(1, snap, "en-US", 30, paper=True).split("\n", 1)
    assert header == f"Simulation · {daily.utc(1000)}"
    context = json.loads(data)
    assert context["incomplete"] and "account_coverage" not in context
    assert "total" not in context and "STALE" not in data
    assert context["adjustment_cases"][0]["trim_exposure_usd"] == 6
    snap["paper"]["missing"].append("internal")
    with pytest.raises(Invalid):
        insights.daily_review(1, snap, "en-US", 30, paper=True)


def test_simulation_preview_isolated_and_redacted(monkeypatch):
    snap = sample(1000, 12, paper=True)
    snap["accounts"].append(dict(id="hidden", paper=False, rows=[{"symbol": "SECRET"}]))
    snap["paper"]["missing"] = ["hidden-id"]
    daily.roll_days(snap, empty(), {})
    monkeypatch.setattr(daily, "headlines", lambda *_: {"items": []})
    monkeypatch.setattr(insights, "ask", lambda uid, prompt, content: content)
    content = insights.daily_review(6, snap, "en-US", 30, paper=True)
    assert not any(word in content for word in ("private", "internal", "hidden", "SECRET"))
    assert json.loads(content.split("\n", 1)[1])["incomplete"]
    with pytest.raises(Invalid):
        insights.diagnose(6, snap, "en-US", paper=True, daily_threshold=30)


def test_report_distinguishes_close_from_snapshot_and_summarizes_local_news(monkeypatch):
    snap = sample(2000, 12)
    row = snap["accounts"][0]["rows"][0]
    row.update(market="USStock", symbol="TEST", currency="USD", markSource="yahoo:chart", markAt=1000)
    monkeypatch.setattr(daily, "headlines", lambda *_: {"items": []})
    def inspect(uid, prompt, content):
        assert "never copy titles" in prompt
        return content
    monkeypatch.setattr(insights, "ask", inspect)
    report = json.loads(insights.diagnose(1, snap, "zh-CN", daily_threshold=30).split("\n", 1)[1])
    assert report["positions"][0]["regular_session_quote_utc"] == daily.utc(1000)
    assert report["snapshot_utc"] == daily.utc(2000)
    assert report["unrealized_gainers"][0]["unrealized_usd"] == 2
    assert report["performance"] == {}
    row.update(markSource="fixed", markAt=None)
    fixed = json.loads(insights.diagnose(1, snap, "zh-CN", daily_threshold=30).split("\n", 1)[1])
    assert fixed["positions"][0]["fixed_price"]
    assert "regular_session_quote_utc" not in fixed["positions"][0]


def test_review_order_includes_price_drivers_and_outliers_beyond_top_six():
    rows = [dict(market="USStock", symbol=str(i), value=1000 - i, pnl=0) for i in range(10)]
    rows[8]["pnl"], rows[9]["pnl"] = -30, 50
    performance = {"previous_day": {"main_price_effects": [rows[7]]},
                   "today": {"main_price_effects": [rows[7]]}}
    ordered = daily.review_order(daily.risks(rows), performance)
    assert [r["symbol"] for r in ordered[:6]] == ["0", "7", "8", "9", "1", "2"]
    assert len(ordered) == 10
    assert daily.review_order([], {}) == []


def test_adjustment_cases_compare_same_shock_and_exclude_hedges():
    def leg(symbol, value, **kwargs):
        return dict(market="USStock", symbol=symbol, value=value, **kwargs)

    positions = [leg("L", 600), leg("L", 400), leg("S", -200, side="short"),
                 leg("F", 500, fixed_price=True), leg("H", 800),
                 leg("H", None, contract=True, notional=300, side="short"),
                 leg("B", 120), leg("B", -60, side="short"), leg("U", None, contract=True)]
    cases = daily.adjustment_cases(positions, daily.risks(positions))
    assert [c["symbol"] for c in cases] == ["L", "S"]
    assert cases[0] == dict(market="USStock", symbol="L", adverse_move_pct=-10, current_loss_usd=100,
                            trim_pct=25, trim_exposure_usd=250, remaining_loss_usd=75)
    assert cases[1]["adverse_move_pct"] == 10 and cases[1]["remaining_loss_usd"] == 15


def test_disclosure_excerpt_is_bounded_and_keeps_market(monkeypatch):
    from app.data_providers import asset_events
    story = dict(headline="Quarterly financial results", datetime="2026-12-12T12:00:00Z",
                 source="CNINFO", asset_relevance="direct", event_kind="issuer_disclosure",
                 evidence_depth="document_excerpt", summary="x" * 1000)
    monkeypatch.setattr(asset_events, "collect_asset_events", lambda *_: {
        "news": [story], "collection": {"status": "available"}})
    news = daily.headlines([dict(market="HKStock", symbol="00001.HK")], dt("2026-12-13").timestamp())
    assert news["items"][0]["market"] == "HKStock"
    assert news["items"][0]["excerpt"] == "x" * 450
