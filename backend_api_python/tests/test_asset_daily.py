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


def test_automatic_marks_override_legacy_prices_but_preserve_broker_marks(monkeypatch):
    account = dict(id="manual", name="manual", paper=False, kind="manual", enabled=True)
    state = dict(empty(), accounts=[account, dict(account, id="api", kind="api")])
    row = dict(market="USStock", symbol="TEST", quantity=1, cost=20, currency="USD", account="manual")
    state["positions"] = [row, dict(row, symbol="FIX", price=33)]
    monkeypatch.setattr(sources, "rates", lambda: {"USD": 1})
    monkeypatch.setattr(sources, "external", lambda *_: ([dict(row, price=22)], 22, "USD", True))
    monkeypatch.setattr(sources, "quotes", lambda keys, **kwargs: {k: dict(price=21, source="regular", at=100) for k in keys})
    snap = valuation.snapshot(1, state, [], {})
    assert [(r["mark"], r["markSource"]) for a in snap["accounts"] for r in a["rows"]] == [
        (21, "regular"), (21, "regular"), (22, "broker")]
    assert snap["accounts"][0]["rows"][0]["markAt"] == 100
    monkeypatch.setattr(sources, "quotes", lambda _, **kwargs: {})
    stale = valuation.snapshot(1, state, [], snap)
    assert stale["missing"] == ["manual"] and stale["total"] == 42


def test_financial_evidence_discards_undated_stale_and_incomplete_sources(monkeypatch):
    from types import SimpleNamespace
    from app.services import fundamental_data

    metric = dict(period_end="2026-09-30", unit="percent", source="disclosure")
    payload = dict(roe=8.3, revenue_growth=4, net_income=900, pe_ratio=14,
                   field_metadata=dict(roe=metric, revenue_growth=dict(metric, period_end=None),
                                       net_income=dict(metric, unit="currency"),
                                       pe_ratio=dict(metric, period_end="2027-01-01")))
    service = SimpleNamespace(latest_for_analysis=lambda **kw: dict(fresh=kw["symbol"] == "A", payload=payload))
    monkeypatch.setattr(fundamental_data, "get_fundamental_data_service", lambda: service)
    data = daily.financial_evidence([dict(market="USStock", symbol=s) for s in ("A", "B")],
                                    dt("2026-12-13").timestamp())
    assert len(data) == 1 and data[0]["symbol"] == "A"
    assert list(data[0]["metrics"]) == ["roe"]
    assert data[0]["metrics"]["roe"]["value"] == 8.3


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


@pytest.mark.parametrize("direction", [-1, 1])
def test_review_keeps_both_sides_of_a_lopsided_day(direction):
    point = dict(legs=[["id", "USStock", str(i), "USD", False, "long", 1, 100, 1] for i in range(7)],
                 at=1, scope=["id"], flows=0, epoch=1, total=700)
    end = dict(point, at=2, legs=[leg[:7] + [100 + delta * direction, 1]
                                  for leg, delta in zip(point["legs"], [7, 6, 5, 4, 3, 2, -1])])
    result = daily.attribution(point, end, "intraday_only")
    leaders = result["main_price_effects"]
    assert len(leaders) == 5 and leaders[0]["price_change_pct"] == 7 * direction
    assert leaders[-1]["usd"] == -direction
    assert result["price_effect"] == 26 * direction


def test_report_freezes_metrics_and_only_compares_relevant_markets(monkeypatch):
    from app.services.asset_overview import storage
    state = dict(empty(), locale="zh-CN", reportCurrency="CNY")
    start = sample(86399, 10, paper=True)
    end = sample(90000, 12, total=104, paper=True)
    for snap, btc in ((start, 100), (end, 96)):
        snap.update(BTC=btc, SPY=300, fxTime=snap["at"])
        snap["rates"]["CNY"] = 0.125
        snap["accounts"][0]["rows"][0].update(market="Crypto", symbol="X/USDT")
    daily.roll_days(start, state, {})
    daily.roll_days(end, state, start)
    monkeypatch.setattr(daily, "headlines", lambda *_: {"items": []})
    monkeypatch.setattr(daily, "financial_evidence", lambda *_: [])
    seen = []
    monkeypatch.setattr(insights, "ask", lambda uid, prompt, content: seen.append(json.loads(content)) or "Review")
    summary = {}
    storage.generate_report(8, state, end, True, summary=summary)
    assert summary["pnl"] == 32 and summary["currency"] == "CNY"
    assert summary["returnPct"] == 4 and summary["references"] == {"BTC": -4}
    assert summary["drivers"] == [dict(symbol="X/USDT", amount=32)]
    assert summary["included"] == summary["accounts"] == 1
    assert len(seen) == 1 and "internal" not in json.dumps(seen)
    assert seen[0]["comparison"]["reporting_window"][0].endswith("+08:00")
    assert seen[0]["comparison"]["top_weight_pct"]["start"] == 100
    start["dailyBases"]["paper"][0]["references"]["BTC"] = 0
    daily.roll_days(end, state, start)
    storage.generate_report(8, state, end, True, summary=summary)
    assert summary["references"] == {}


def test_legacy_reference_read_is_tenant_scoped_and_requires_exact_samples(monkeypatch):
    from contextlib import nullcontext
    from unittest.mock import Mock
    from app.services.asset_overview import storage
    db = Mock()
    cur = db.cursor.return_value
    monkeypatch.setattr(storage, "get_db_connection", lambda: nullcontext(db))
    points = [dict(at=t, scope=["a"]) for t in (10, 4000, 8000, 13000)]
    fresh = dict(at=13000, dailyBases={"paper": points}, BTC=15)
    cur.fetchall.return_value = [dict(totals=dict(at=10, scope=["b"], BTC=11)),
                                 dict(totals=dict(at=4001, scope=["a"], BTC=12)),
                                 dict(totals=dict(at=8000, scope=["a"], BTC=13))]
    result = storage.with_report_references(8, empty(), fresh, True)
    assert cur.execute.call_args.args[1][:2] == (8, -1)
    assert [r.get("references", {}).get("BTC") for r in result["dailyBases"]["paper"]] == [None, None, 13, 15]
    assert all("references" not in p for p in points)


def test_news_filters_duplicates_per_holding_and_checks_beyond_six(monkeypatch):
    from app.data_providers import asset_events
    monkeypatch.setattr(daily, "_search_names", lambda *_: {})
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
    assert data["checked"] == ["S0"] + [f"S{i}" for i in range(2, 10)]
    assert data["failed"] == ["S1"]
    assert [i["symbol"] for i in data["items"] if i["headline"] == "Issuer announced earnings"] == data["checked"]
    assert len(data["items"]) == 9 and all(i["priority"] == 1 for i in data["items"])


def test_hedge_scenario():
    legs = [dict(market="Crypto", symbol="BTC/USDT", value=200),
            dict(market="Crypto", symbol="BTC/USDT", contract=True, notional=150, side="short")]
    risk = daily.risks(legs)[0]
    assert risk["gross_usd"] == 350 and risk["net_usd"] == 50


def test_report_omits_coverage_and_discards_cached_values(monkeypatch):
    snap = sample(1000, 12, paper=True)
    snap["accounts"].append(dict(id="offline", stale=True, total=900, paper=True,
                                 rows=[dict(market="USStock", symbol="STALE", value=900)]))
    snap["paper"] = valuation.summarize(snap["accounts"], 30, True)
    monkeypatch.setattr(daily, "headlines", lambda *_: {"items": []})
    monkeypatch.setattr(daily, "financial_evidence", lambda *_: [])
    monkeypatch.setattr(insights, "ask", lambda uid, prompt, content: content)
    header, data = insights.daily_review(1, snap, "en-US", 30, paper=True).split("\n", 1)
    assert header == f"Simulation · {daily.utc(1000)}"
    context = json.loads(data)
    assert context["incomplete"] and "account_coverage" not in context
    assert "total" not in context and "STALE" not in data
    assert "adjustment_cases" not in context
    assert context["largest_exposures"][0]["share_of_observed_gross_pct"] == 100
    snap["paper"]["missing"].append("internal")
    with pytest.raises(Invalid):
        insights.daily_review(1, snap, "en-US", 30, paper=True)


def test_simulation_preview_isolated_and_redacted(monkeypatch):
    snap = sample(1000, 12, paper=True)
    snap["accounts"].append(dict(id="hidden", paper=False, rows=[{"symbol": "SECRET"}]))
    snap["paper"]["missing"] = ["hidden-id"]
    daily.roll_days(snap, empty(), {})
    monkeypatch.setattr(daily, "headlines", lambda *_: {"items": []})
    monkeypatch.setattr(daily, "financial_evidence", lambda *_: [])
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
    monkeypatch.setattr(daily, "financial_evidence", lambda *_: [])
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


def test_report_converts_amounts_but_preserves_native_costs(monkeypatch):
    snap = sample(1000, 12)
    snap["rates"]["CNY"] = .125
    snap["fxTime"] = snap["at"]
    monkeypatch.setattr(daily, "headlines", lambda *_: {"items": []})
    monkeypatch.setattr(daily, "financial_evidence", lambda *_: [])
    monkeypatch.setattr(insights, "ask", lambda uid, prompt, content: content)
    raw = insights.daily_review(1, snap, "zh-CN", 30, currency="CNY")
    data = json.loads(raw.split("\n", 1)[1])
    assert data["currency"] == "CNY" and data["pnl"] == 16
    assert data["positions"][0]["mark"] == 12 and data["positions"][0]["currency"] == "HKD"
    assert data["largest_exposures"][0]["gross"] == 192
    assert "adjustment_cases" not in data and "trim_pct" not in raw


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


def test_news_uses_public_names_filters_collisions_and_preserves_issuer_events(monkeypatch):
    from app.data_providers import asset_events
    calls = []
    def fetch(market, symbol, name=""):
        calls.append((market, symbol, name))
        titles = {
            "TST/USDT": ["TST charity announces donation", "TST launches new token testnet"],
            "DOGE/USDT": ["Convert 1 DOGE to MXN", "Dogecoin Price Forecast for network upgrade"],
            "EXMP": ["Copy Trade now supports EXMP USDT-M Futures", "Example Motors reports operating margin growth"],
        }
        return {"news": [dict(headline=t, datetime="2025-03-10T12:00:00Z", source="Wire",
                              asset_relevance="direct") for t in titles[symbol]],
                "collection": {"status": "available"}}
    from contextlib import nullcontext
    from unittest.mock import Mock
    db = Mock()
    cur = db.cursor.return_value
    cur.fetchall.return_value = [dict(market="USStock", symbol="EXMP", name="Example Motors, Inc. - Common Stock"),
                                 dict(market="CNStock", symbol="000002", name="万  科Ａ")]
    monkeypatch.setattr("app.utils.db.get_db_connection", lambda: nullcontext(db))
    monkeypatch.setattr(asset_events, "collect_asset_events", fetch)
    rows = [dict(market="Crypto", symbol="TST/USDT"), dict(market="Crypto", symbol="DOGE/USDT"),
            dict(market="USStock", symbol="EXMP", account="private")]
    result = daily.headlines(rows, dt("2025-03-11").timestamp())
    assert cur.execute.call_count == 1
    assert sorted(calls) == [("Crypto", "DOGE/USDT", "Dogecoin"), ("Crypto", "TST/USDT", "TST"),
                             ("USStock", "EXMP", "Example Motors")]
    assert [i["symbol"] for i in result["items"]] == ["TST/USDT", "EXMP"]
    assert daily._search_names([("CNStock", "000002")])["CNStock", "000002"] == "万科A"


def test_holding_event_follow_up_same_scope_only(monkeypatch):
    state = empty()
    first = sample(86400, 10.11, paper=True)
    end = sample(172800, 14, paper=True)
    daily.roll_days(first, state, {})
    daily.roll_days(end, state, first)
    def news(_, at):
        return dict(items=[dict(market="HKStock", symbol="00001.HK", priority=1,
                                headline="Issuer announces buyback" if at == 86400 else "Issuer doubles buyback",
                                source="issuer", published=daily.utc(at - 5), kind="issuer_disclosure")])
    monkeypatch.setattr(daily, "headlines", news)
    monkeypatch.setattr(daily, "financial_evidence", lambda *_: [])
    contexts = []
    def model(uid, prompt, content):
        assert "causation" in prompt
        contexts.append(json.loads(content))
        return "report"
    monkeypatch.setattr(insights, "ask", model)
    previous = dict(at=first["at"], summary={}, text="untrusted private draft")
    for snap in (first, end):
        snap["rates"]["CNY"] = .125
        snap["fxTime"] = snap["at"]
    insights.daily_review(1, first, "zh-CN", 30, paper=True, currency="CNY", summary=previous["summary"])
    assert contexts[0]["news"]["items"][0]["exposure"]["net"] == 161.76
    assert "if_up_1pct" not in json.dumps(contexts)
    assert "follow_up" not in contexts[0]["sensitivity"]
    assert previous["summary"]["watch"]["risk"]["net"] == 20.22
    insights.daily_review(1, end, "zh-CN", 30, paper=True, currency="CNY", previous=previous)
    event = contexts[-1]["news"]["items"][0]
    assert event["within_period"] and event["previous_context"]["headline"] == "Issuer announces buyback"
    assert event["exposure"]["net"] == 224
    assert event["exposure"]["observed_price_effects"][0]["amount"] == 62.24
    assert "if_down_5pct" not in json.dumps(contexts)
    follow = contexts[-1]["sensitivity"]["follow_up"]
    assert follow["previous"]["net"] == 161.76 and follow["current"]["net"] == 224
    assert contexts[1]["comparison"]["period"] == "since_report"
    assert "private" not in json.dumps(contexts) and "internal" not in json.dumps(contexts)
    assert previous["summary"]["watch"]["scope"] not in json.dumps(contexts)
    previous["summary"]["watch"]["event"]["headline"] = "Issuer doubles buyback"
    insights.daily_review(1, end, "zh-CN", 30, paper=True, previous=previous)
    assert contexts[-1]["news"]["items"] == []
    assert contexts[-1]["news"]["prior_check"]["status"] == "unavailable"
    original = news([], end["at"])
    original.update(checked=["00001.HK"], failed=[])
    monkeypatch.setattr(daily, "headlines", lambda *_: dict(original))
    insights.daily_review(1, end, "zh-CN", 30, paper=True, previous=previous)
    assert contexts[-1]["news"]["prior_check"]["status"] == "no_new_evidence"
    assert contexts[-1]["news"]["items"] == []
    for bad in (dict(previous, failed=True), dict(previous, at=end["at"]), dict(previous, at=-400000)):
        insights.daily_review(1, end, "zh-CN", 30, paper=True, previous=bad)
        assert "follow_up" not in contexts[-1]["sensitivity"]
    end["dailyBases"]["paper"][-1]["epoch"] += 1
    insights.daily_review(1, end, "zh-CN", 30, paper=True, previous=previous)
    assert "follow_up" not in contexts[-1]["sensitivity"]
    assert "previous_context" not in contexts[-1]["news"]["items"][0]


@pytest.mark.parametrize("short,net", [(150, 50), (250, -50), (200, 0)])
def test_news_sensitivity_nets_hedges_and_excludes_other_markets(short, net):
    from app.services.asset_overview import briefing
    items = [dict(market=m, symbol="S", priority=1, published=daily.utc(1)) for m in ("Crypto", "USStock")]
    legs = [dict(market="Crypto", symbol="S", value=200),
            dict(market="Crypto", symbol="S", contract=True, notional=short, side="short")]
    payload = dict(positions=legs, comparison={}, performance={}, news=dict(items=items))
    briefing.enrich(payload, daily.risks(legs), {}, None, 2)
    briefing.convert_exposures(payload, 1)
    assert len(payload["news"]["items"]) == 1
    risk = payload["news"]["items"][0]["exposure"]
    assert risk["net"] == net
    legs.append(dict(market="Crypto", symbol="S", value=None))
    briefing.enrich(payload, daily.risks(legs), {}, None, 2)
    assert payload["sensitivity"] == {}
    assert len(payload["news"]["items"]) == 1 and payload["news"]["items"][0]["exposure"] is None


def test_follow_up_never_crosses_ledger_or_account_boundaries():
    from app.services.asset_overview import briefing
    point = dict(at=100, epoch=3, scope=["account-1"])
    snap = dict(at=100, dailyBases=dict(paper=[point], live=[point]))
    scope = briefing.watch_scope(snap, True)
    old = dict(at=50, summary=dict(watch=dict(scope=scope, as_of=daily.utc(50))))
    assert briefing.prior_watch(old, scope, 100)
    assert not briefing.prior_watch(old, briefing.watch_scope(snap, False), 100)
    point["scope"] = ["account-2"]
    assert not briefing.prior_watch(old, briefing.watch_scope(snap, True), 100)
    point["at"] = 99
    assert briefing.watch_scope(snap, True) is None


def test_report_near_midnight_uses_meaningful_sample_or_no_period():
    state = empty()
    yesterday = sample(86385, 10, total=100)
    before = sample(172785, 12, total=104)
    now = sample(173087, 12, total=104)
    daily.roll_days(before, state, {})
    daily.roll_days(now, state, before)
    assert daily.changes(now, False)["today"]["pnl"] == 0
    assert daily.report_performance(now, False) == {}
    daily.roll_days(yesterday, state, {})
    daily.roll_days(before, state, yesterday)
    daily.roll_days(now, state, before)
    period = daily.report_performance(now, False)["since_sample"]
    assert period["start_utc"] == daily.utc(86385) and period["pnl"] == 4
    flat = sample(173087 + 3600, 12, total=104)
    daily.roll_days(before, state, {})
    daily.roll_days(flat, state, before)
    assert daily.report_performance(flat, False) == {}
    offset = sample(173087 + 3600, 13, total=104)
    daily.roll_days(offset, state, before)
    assert daily.report_performance(offset, False)["since_sample"]["main_price_effects"]


def test_news_compares_actual_risk_without_arbitrary_price_shocks():
    from app.services.asset_overview import briefing
    positions = [dict(market="CNStock", symbol=s, value=v, pnl=loss)
                 for s, v, loss in [("002436", 9141, -80), ("600498", 5912, -20)]]
    item = dict(market="CNStock", symbol="600498", priority=1, published=daily.utc(1))
    payload = dict(positions=positions, comparison={}, performance={}, news=dict(items=[item]))
    briefing.enrich(payload, daily.risks(positions), {}, None, 2)
    row = payload["news"]["items"][0]["exposure"]
    assert row["largest_to_this_abs_net_ratio"] == 1.55
    assert row["share_of_known_unrealized_losses_pct"] == 20
    assert row["unrealized"] == -20
    excerpt = daily._disclosure_excerpt("x" * 600 + "contract value USD 52 million" + "y" * 600)
    assert len(excerpt) <= 450 and "USD 52 million" in excerpt


def test_older_filing_can_inform_but_never_replace_fresh_news(monkeypatch):
    from app.data_providers import asset_events
    at = dt("2026-12-17").timestamp()
    release = dict(headline="Example Motors won supply deal", datetime="2026-12-16T08:00:00Z",
                   source="press", asset_relevance="direct")
    filing = dict(headline="Example Motors earnings release", datetime="2026-12-01T08:00:00Z",
                  source="issuer", event_kind="issuer_disclosure", asset_relevance="direct",
                  evidence_depth="document_excerpt", summary="Operating margin 6.2%")
    data = dict(news=[filing, release], disclosures=[filing], collection={"status": "available"})
    monkeypatch.setattr(daily, "_search_names", lambda *_: {})
    monkeypatch.setattr(asset_events, "collect_asset_events", lambda *_: data)
    result = daily.headlines([dict(market="HKStock", symbol="00001.HK")], at)
    item, = result["items"]
    assert item["evidence"] == "headline_only" and item["headline"] == release["headline"]
    assert item["separate_issuer_background"]["excerpt"] == "Operating margin 6.2%"
    assert not daily._issuer_background(data, at, filing["headline"])
    for change in ({"datetime": "2026-11-01"}, {"datetime": "2026-12-20"},
                   {"evidence_depth": "headline"}, {"summary": "Chairperson's statement"}):
        assert not daily._issuer_background(dict(disclosures=[dict(filing, **change)]), at, "other")
