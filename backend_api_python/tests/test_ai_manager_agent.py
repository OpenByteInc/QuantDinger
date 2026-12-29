"""Offline tests of research, feedback and the independent risk loop."""
import json
import time
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from app.services import ai_investment_risk as risk
from app.services import ai_manager as pm
from app.services import ai_manager_research as desk
from app.services.ai_investment import validate
from app.services.ai_investment_memory import summarize
from app.services.llm import LLMAPIError
from app.services.ai_investment_runtime import InvestmentMailbox, orders
from app.services.strategy_runtime.signal_lane import DetachedRisk
from app.services.strategy_v2.runtime import LiveRiskSession

A, B = "USStock:AAPL", "USStock:NVDA"
NOW = datetime(2026, 12, 18, 17, tzinfo=timezone.utc)


def settings(**extra):
    data = dict(name="test", model="demo", mode="signal", market="USStock", symbols=["AAPL", "NVDA"],
                frequency="adaptive", initial=1000, capital=1000, cap=25, drawdown=10, stop=5, take=10)
    return validate({**data, **extra})


def state():
    return dict(equity=950, weights={}, entry={}, prices={A: 40, B: 50}, sizes={}, close_only=[],
                features={A: {"close": 40}, B: {"close": 50}}, eligible=[A, B], previous={},
                trigger="positions_changed", requested_at=time.time(),
                experience={"window": {"negative_exits": 1, "gross_realized": -50}})


def test_failed_research_is_not_retried_and_real_reason_survives(monkeypatch):
    from app.services.ai_investment_usage import review_payload

    reason = "Recent growth supports this thesis. " * 30 + "Reassess if the close breaks SMA20."
    screen = dict(research=[A], thesis="Check guidance", queries=[
        dict(symbol=A, topic="earnings"), dict(symbol=A, topic="financials")])
    plan = dict(targets=[dict(symbol="AAPL", pct="hold", reason=reason)], outlook="Wait", review_minutes=1440)
    asks = Mock(side_effect=[screen, plan, screen, plan])
    fetch = Mock(return_value={"status": "unavailable"})
    monkeypatch.setattr(pm, "_ask", asks)
    monkeypatch.setattr(pm, "overview", lambda *_: {})
    monkeypatch.setattr(desk, "_read", fetch)
    monkeypatch.setattr(pm, "_research", lambda *_: {A: {"status": "pending"}})
    first = pm.manage(8, settings(), state(), "first")
    fetch.assert_called_once_with(A, "earnings_call")
    assert [A, "financials", "pending"] in first["queries"]
    assert [A, "earnings_call", "unavailable"] in first["queries"]
    receipt = review_payload("review", dict(observation=state(), requested_at=NOW), first, "ready")
    assert receipt["rationale"] == [[A, reason]]
    next_state = dict(state(), research_limits=first["research_limits"])
    second = pm.manage(8, settings(), next_state, "second")
    assert fetch.call_count == 1
    assert second["research_limits"] == first["research_limits"]
    assert all(status == "cooldown" for _, _, status in second["queries"])
    assert asks.call_args_list[2].args[-1]["portfolio"]["paused_research"]
    assert second["action"] == "hold" and not second["targets"]


def test_research_cooldown_scope_expiry_and_aliases(monkeypatch):
    fetch = Mock(return_value={"status": "unverified_search"})
    monkeypatch.setattr(desk, "_read", fetch)
    batch = [dict(symbol="AAPL", topic="earnings"), dict(symbol=B, topic="earnings_call")]
    for duration, expected in ((300, 1), (-1, 2)):
        fetch.reset_mock()
        work = desk.ResearchDesk("USStock", time.time())
        work.resume({"research_limits": [[A, "earnings_call", "empty", time.time() + duration]]}, {A, B})
        assert work.query(batch, {A, B}, optional=True)
        assert fetch.call_count == expected
        assert not work.query(batch, {A, B}, optional=True)
        assert fetch.call_count == expected


def test_only_new_requested_evidence_wakes_its_cycle(monkeypatch):
    from app.services import ai_allocation

    read = Mock(return_value=({"status": "ready", "events": ["event"]}, []))
    monkeypatch.setattr(ai_allocation, "snapshot", read)
    topics = [[A, "financials"], [A, "filings"]]
    assert desk.completed_topics(topics) == [[A, "filings"]]
    read.assert_called_once_with(A, cached_only=True)
    box = InvestmentMailbox(1, 2, settings())
    box.watch = {A}
    obs = state()
    plan = dict(review_minutes=1440, research_limits=[
        [A, "financials", "unavailable", time.time() + 60], [A, "filings", "pending", time.time() + 60]])
    row = dict(cycle_id="review", state="consumed", observation=state(), decision=plan, age=400)
    box.completed_research = {"cycle": "other", "topics": topics}
    box._research_updates(row, obs)
    assert not pm.review_event(row, obs)
    box.completed_research["cycle"] = "review"
    box._research_updates(row, obs)
    assert obs["research_ready"] == [[A, "filings"]]
    assert pm.review_event(row, obs) == "research_ready"


def test_late_maintenance_result_cannot_wake_another_review(monkeypatch):
    from app.tasks.ai_investment import refresh_headlines
    from app.utils.cache import CacheManager

    cache = {}
    monkeypatch.setattr(CacheManager, "get", lambda self, key: cache.get(key))
    monkeypatch.setattr(CacheManager, "set", lambda self, key, value, ttl: cache.update({key: value}))
    queue = Mock()
    monkeypatch.setattr(refresh_headlines, "apply_async", queue)
    monkeypatch.setattr(desk, "monitored_headlines", lambda *_: None)
    probe = Mock(return_value=[[A, "filings"]])
    monkeypatch.setattr(desk, "completed_topics", probe)
    box = InvestmentMailbox(12, 7, settings())
    box.watch = {A}
    until = time.time() + 1800
    plan = dict(review_minutes=1440, research_limits=[
        [A, "filings", "pending", until], [A, "financials", "unavailable", until],
        [B, "filings", "pending", until]])
    row = dict(cycle_id="first", state="consumed", observation=state(), decision=plan, age=400)
    obs = state()
    box._research_updates(row, obs)
    box._check_headlines(1, obs)
    row["cycle_id"] = "second"
    box._research_updates(row, obs)
    refresh_headlines.run(*queue.call_args.kwargs["args"])
    probe.assert_called_once_with([[A, "filings"]])
    box._check_headlines(31, obs)
    box._research_updates(row, obs)
    assert not pm.review_event(row, obs)
    box._check_headlines(302, obs)
    assert queue.call_count == 2
    refresh_headlines.run(*queue.call_args.kwargs["args"])
    box._check_headlines(332, obs)
    box._research_updates(row, obs)
    assert pm.review_event(row, obs) == "research_ready"
    assert obs["research_ready"] == [[A, "filings"]]


@pytest.mark.parametrize("pct,accepted", [(11, True), ("11%", False)])
def test_same_model_self_correction_preserves_both_proposals(monkeypatch, pct, accepted):
    from app.services.ai_investment_audit import evaluate
    from app.services.ai_investment_usage import review_payload

    first = dict(outlook="first", review_minutes=30, targets=[dict(symbol=A, pct="18%", reason="initial")])
    revised = dict(outlook="second", review_minutes=45, targets=[dict(symbol=A, pct=pct, reason="revised")])
    ask = Mock(side_effect=[dict(research=[A], thesis="test"), first, revised])
    monkeypatch.setattr(pm, "_ask", ask)
    monkeypatch.setattr(pm, "_research", lambda keys, uid: {k: {} for k in keys})
    monkeypatch.setattr(pm, "overview", lambda *_: {})
    obs, cfg = dict(state(), audit_capture={}), settings()
    if accepted:
        result = pm.manage(2, cfg, obs, "cycle")
        assert result["targets"] == [dict(symbol=A, pct=11)]
        assert result["rationale"] == [[A, "revised"]]
    else:
        with pytest.raises(ValueError, match="invalid_target_pct"):
            pm.manage(2, cfg, obs, "cycle")
        result = {"failure": "invalid_target_pct"}
    assert [call.args[3] for call in ask.call_args_list] == ["screen", "allocate", "allocate2"]
    assert all(call.args[:3] == (2, cfg, "cycle") for call in ask.call_args_list)
    assert ask.call_args.args[-1]["repair"] == dict(reason="invalid_target_pct", missing_symbols=[], invalid_pct_for=[A])
    result["audit"] = evaluate(obs, cfg, result, {}, NOW)
    payload = review_payload("cycle", dict(requested_at=NOW, observation=obs), result, "ready" if accepted else "failed")
    audit = payload["audit"]
    assert audit["proposal"]["targets"] == [[A, "18%", "initial"]]
    assert audit["stage"] == "allocate" and audit["revision"]["stage"] == "allocate2"
    assert audit["revision"]["proposal"]["targets"] == [[A, pct, "revised"]]
    assert audit["revision"]["accepted"] is accepted
    assert payload["targets"] == ([[A, 11]] if accepted else [])


def test_recovery_is_bounded_and_never_converts_a_bad_order(monkeypatch):
    bad = dict(outlook="test", review_minutes=30, targets=[dict(symbol=A, pct="10%", reason="bad")])
    asks = Mock(side_effect=[dict(research=[A], thesis="test"), bad])
    monkeypatch.setattr(pm, "_ask", asks)
    monkeypatch.setattr(pm, "_research", lambda keys, uid: {k: {} for k in keys})
    monkeypatch.setattr(pm, "overview", lambda *_: {})
    with pytest.raises(ValueError, match="invalid_target_pct"):
        pm.manage(2, settings(), dict(state(), invalid_streak=2), "bounded")
    assert asks.call_count == 2 and "final_reply_only" in asks.call_args.args[-1]


def test_on_missing_evidence_use_only_scoped_topics_and_survive_provider_outage(monkeypatch):
    read = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(desk, "_read", read)
    work = desk.ResearchDesk("USStock", time.time())
    data = {A: {"daily_close_volume": [[1, 2, 3]]}, B: {"events": "covered"}, "outside": {"status": "stale"}}
    work.supplement(data, {A, B})
    work.supplement(data, {A, B})
    read.assert_called_once_with(A, "breaking_news")
    assert work.results == {(A, "breaking_news"): {"status": "unavailable"}}


def test_review_carries_unanswered_test_and_binds_assessment_to_its_fills(monkeypatch):
    old = dict(at="first", next_test="Margins improve", plan_number=1, reference_prices={A: 50})
    history = dict(accepted_plans_not_fills=[old], latest_fills=[
        dict(plan_number=1, gross=None), dict(plan_number=2, gross=33), dict(plan_number=None, gross=15)])
    obs = dict(state(), experience=history)
    hold = dict(outlook="wait", targets=[], review_minutes=45, next_test="New hypothesis")
    screen = dict(research=[], thesis="Review")
    asks = Mock(side_effect=[screen, hold, screen, dict(hold, verdict="unresolved", lesson="Await report")])
    monkeypatch.setattr(pm, "_ask", asks)
    monkeypatch.setattr(pm, "overview", lambda *_: {})
    first = pm.manage(2, settings(), obs, "missed")
    assert "review_of_previous" not in first
    due = asks.call_args.args[-1]["portfolio"]["experience"]["review_due"]
    assert due["matching_recent_fills"] == [dict(plan_number=1, gross=None)]
    assert due["quote_change_pct_not_pnl"][A] == -20
    history["accepted_plans_not_fills"].insert(0, dict(first, at="second"))
    next_plan = pm.manage(2, settings(), obs, "answered")
    assert next_plan["review_of_previous"] == dict(test=old["next_test"], at="first",
                                                   verdict="unresolved", lesson="Await report")
    assert "review_due" not in next_plan


def test_manager_can_investigate_change_its_mind_and_rebalance(monkeypatch):
    asks = Mock(side_effect=[
        dict(research=[A], thesis="Compare margins", queries=[dict(symbol=A, topic="financials")]),
        dict(research=[B], thesis="Investigate rival", queries=[dict(symbol=B, topic="competition")]),
        dict(targets=[dict(symbol=B, pct=20, reason="Margin resilience"),
                      dict(symbol=A, pct="hold", reason="Risk")], outlook="Preserve cash",
             review_focus="timing", adjustment="change stop to 8%", factor="fundamental", review_minutes=45, watch={B: 3})
    ])
    monkeypatch.setattr(pm, "_ask", asks)
    monkeypatch.setattr(pm, "_research", lambda keys, uid: {k: {} for k in keys})
    monkeypatch.setattr(pm, "overview", lambda *a: {"recent_sample": [[B, "filing"]]})
    monkeypatch.setattr(desk, "_read", lambda symbol, topic: {"status": "ready", "topic": topic})
    obs = state()
    result = pm.manage(8, settings(), obs, "review")
    assert asks.call_args_list[0].args[-1]["cached_events"]["recent_sample"] == [[B, "filing"]]
    assert [call.args[3] for call in asks.call_args_list] == ["screen", "allocate", "allocate2"]
    assert asks.call_args_list[1].args[-1]["required_symbols"] == [A]
    assert asks.call_args_list[2].args[-1]["required_symbols"] == [A, B]
    assert all(call.args[-1]["portfolio"]["experience"]["window"]["gross_realized"] == -50
               for call in asks.call_args_list)
    assert result["queries"] == [[A, "financials", "ready"], [B, "competition", "ready"]]
    assert result["review_focus"] == "timing" and "change stop" not in json.dumps(result)
    row = dict(cycle_id="review", decision=result, observation=obs)
    assert orders(row, obs, settings()) == [dict(symbol=B, pct=20, ref="ai-review-0")]
    for changes in ({"eligible": [A]}, {"close_only": [B]}, {"sizes": {B: 3}}, {"prices": {A: 40, B: 60}}):
        assert not orders(row, dict(obs, **changes), settings())


@pytest.mark.parametrize("bad", [dict(symbol="USStock:TSLA", topic="news"),
                                 dict(symbol=A, topic="place_order"), dict(symbol=A, topic="news", url="private")])
def test_batch_is_authorized_before_any_network_call(monkeypatch, bad):
    fetch = Mock()
    monkeypatch.setattr(desk, "_read", fetch)
    with pytest.raises(ValueError):
        desk.ResearchDesk("USStock", time.time()).query([dict(symbol=A, topic="news"), bad], {A})
    fetch.assert_not_called()


def test_optional_unsupported_topic_does_not_cancel_other_research(monkeypatch):
    fetch = Mock(return_value={"status": "ready"})
    monkeypatch.setattr(desk, "_read", fetch)
    work = desk.ResearchDesk("USStock", time.time())
    assert work.query([dict(symbol=A, topic="earnings"), dict(symbol=B, topic="unlisted")],
                      {A, B}, optional=True)
    fetch.assert_called_once_with(A, "earnings_call")
    assert work.skipped == 1
    assert not work.query([dict(symbol="USStock:XYZ", topic="news")], {A, B}, optional=True)
    assert work.skipped == 2
    assert fetch.call_count == 1


def test_partial_research_discards_outsiders_but_trade_scope_is_strict(monkeypatch):
    outsider = "USStock:TSLA"
    screen = dict(research=[outsider, A, B], thesis="Compare",
                  queries=[dict(symbol=outsider, topic="financials"), dict(symbol=B, topic="financials")])
    plan = dict(targets=[dict(symbol=A, pct=10, reason="Margins"), dict(symbol=B, pct="hold", reason="Wait")],
                outlook="Keep liquidity", factor="fundamental", review_minutes=45)
    ask = Mock(side_effect=[screen, plan])
    read = Mock(return_value={"status": "ready"})
    research = Mock(return_value={A: {}, B: {}})
    monkeypatch.setattr(pm, "_ask", ask)
    monkeypatch.setattr(pm, "_research", research)
    monkeypatch.setattr(pm, "overview", lambda *a: {})
    monkeypatch.setattr(desk, "_read", read)
    result = pm.manage(8, settings(), state(), "review")
    assert result["targets"] == [dict(symbol=A, pct=10)]
    read.assert_called_once_with(B, "financials")
    research.assert_called_once_with([A, B], 8)
    assert ask.call_args.args[-1]["skipped_research_requests"] == 2
    plan["targets"][0]["symbol"] = outsider
    ask.side_effect = [screen, plan, plan]
    with pytest.raises(ValueError, match="outside_universe"):
        pm.manage(8, settings(), state(), "review2")
    assert ask.call_args.args[3] == "allocate2"


def test_malformed_optional_research_cannot_cancel_review_or_send_free_text(monkeypatch):
    fetch = Mock(return_value={"status": "empty"})
    monkeypatch.setattr(desk, "_read", fetch)
    work = desk.ResearchDesk("USStock", time.time())
    assert work.query([dict(symbol=A, topic="financials", reason="untrusted"),
                       dict(symbol=A, topic=["news"]), "orders", dict(symbol=B, topic="news", url="private")],
                      {A, B}, optional=True)
    fetch.assert_called_once_with(A, "financials")
    assert work.skipped == 3


def test_review_compacts_optional_text_preserves_limits_and_quotes():
    from app.services.ai_token_pricing import MeteringError

    text = "한글" * 22000
    bar = ["2026-12-21", 40, 1000]
    facts = dict(price=48, history={"close": 40}, close_only=False,
                 research={"news": text, "daily_close_volume": [bar] * 30, "daily_sma": {"20": 45}})
    data = dict(instruments={A: facts}, portfolio={"limits_pct": {"drawdown": 10}, "weights": {B: 30}},
                findings=[dict(symbol=A, topic="news", result={"status": "stale", "items": [text]})])
    messages = pm._review_messages("test", data, 5500)
    assert len(json.dumps(messages, ensure_ascii=False).encode()) + 576 <= 5500
    payload = json.loads(messages[1]["content"])
    assert payload["portfolio"] == data["portfolio"] and payload["optional_evidence_truncated"]
    assert payload["instruments"][A]["price"] == 48
    assert payload["instruments"][A]["research"]["daily_sma"]["20"] == 45
    assert payload["findings"][0]["result"]["status"] == "stale"
    assert len(facts["research"]["daily_close_volume"]) == 30
    with pytest.raises(MeteringError, match="meter_input_limit"):
        pm._review_messages("test", data, 580)


def test_bounded_research_deduplicates_and_contains_failures(monkeypatch):
    fetch = Mock(side_effect=TimeoutError("untrusted detail"))
    monkeypatch.setattr(desk, "_read", fetch)
    work = desk.ResearchDesk("USStock", time.time())
    batch = [dict(symbol=k, topic=t) for k in (A, B) for t in (*desk.SEARCH, *desk.DOMAINS)]
    assert work.query(batch, {A, B})
    assert not work.query(batch, {A, B})
    assert fetch.call_count == 12 and work.skipped
    assert sum(t in desk.SEARCH for _, t in work.results) == 4
    assert all(x["result"] == {"status": "unavailable"} for x in work.findings())


def test_external_topic_only_sends_ticker_and_server_terms(monkeypatch):
    monkeypatch.setattr(desk.equity_client, "enabled", lambda *a: True)
    search = Mock()
    search.search_free_first.return_value.results = []
    monkeypatch.setattr("app.services.search.get_search_service", lambda: search)
    desk._read(A, "valuation")
    assert search.search_free_first.call_args.args == ("AAPL " + desk.SEARCH["valuation"],)


def test_recent_search_available_even_when_research_store_disabled(monkeypatch):
    monkeypatch.setattr(desk.equity_client, "enabled", lambda *a: False)
    search = Mock()
    search.search_free_first.return_value.results = []
    monkeypatch.setattr("app.services.search.get_search_service", lambda: search)
    assert desk._read(A, "gap") == {"status": "empty", "items": []}
    search.search_free_first.assert_called_once_with("AAPL " + desk.SEARCH["gap"], max_results=4, days=3)
    assert desk._read(A, "financials") == {"status": "unavailable"}


def test_expiry_and_invalid_reply_do_not_trigger_orders(monkeypatch):
    monkeypatch.setattr(pm, "overview", lambda *a: {})
    ask = Mock(side_effect=[dict(thesis="test", research=[]), dict(targets=[], queries=[{}]), dict(targets=[], queries=[{}])])
    monkeypatch.setattr(pm, "_ask", ask)
    with pytest.raises(TimeoutError):
        pm.manage(8, settings(), dict(state(), requested_at=time.time() - 300), "expired")
    ask.assert_not_called()
    with pytest.raises(ValueError, match="ambiguous_action"):
        pm.manage(8, settings(), state(), "invalid")
    assert ask.call_count == 3


def test_hk_lot_rejection_requires_fresh_decision(monkeypatch):
    symbol = "HKStock:00941.HK"
    obs = dict(state(), eligible=[symbol], prices={symbol: 79}, equity=50000, features={symbol: {"close": 78}})
    cfg = settings(market="HKStock", symbols=["00941.HK"], cap=100)
    plan = dict(targets=[dict(symbol=symbol, pct=10, reason="value")], outlook="test", review_minutes=60)
    ask = Mock(side_effect=[plan,
                            dict(plan, targets=[dict(symbol=symbol, pct="hold", reason="one lot too large")])])
    monkeypatch.setattr(pm, "_ask", ask)
    monkeypatch.setattr(pm, "overview", lambda *_: {})
    monkeypatch.setattr(pm, "_research", lambda *_: {symbol: {}})
    monkeypatch.setattr("app.services.market.hk_board_lots.research_lots", lambda _: {symbol: 500})
    result = pm.manage(8, cfg, obs, "lots")
    first = ask.call_args_list[0].args
    assert first[3] == "allocate"
    assert first[-1]["instruments"][symbol]["board_lot"] == dict(shares=500, cost_hkd=39500, min_change_pct=79)
    assert "below_board_lot" in ask.call_args.args[4]
    assert result["targets"] == [] and result["action"] == "hold"


def test_truncated_screen_uses_one_new_compact_request(monkeypatch):
    ask = Mock(side_effect=[LLMAPIError("hidden", error_type="max_tokens_exceeded"),
                            dict(research=[], thesis="No candidates"),
                            dict(targets=[], outlook="wait", review_minutes=30)])
    monkeypatch.setattr(pm, "_ask", ask)
    monkeypatch.setattr(pm, "overview", lambda *_: {"events": [1]})
    capture = {}
    result = pm.manage(8, settings(), dict(state(), audit_capture=capture), "retry")
    assert capture["screenRetry"] == "output_limit" and "revision" not in capture
    assert result["action"] == "hold"
    assert [call.args[3] for call in ask.call_args_list] == ["screen", "screen2", "allocate"]
    assert ask.call_args_list[1].args[-1]["cached_events"] == {}
    ask.reset_mock()
    ask.side_effect = LLMAPIError("hidden", status_code=429)
    with pytest.raises(LLMAPIError):
        pm.manage(8, settings(), state(), "busy")
    assert ask.call_count == 1


def test_empty_hk_selection_keeps_verified_lots_without_adding_targets(monkeypatch):
    a, b = "HKStock:00700.HK", "HKStock:00941.HK"
    monkeypatch.setattr("app.services.market.hk_board_lots.research_lots", lambda _: {a: 100, b: 500})
    monkeypatch.setattr(pm, "overview", lambda *_: {})
    ask = Mock(side_effect=[dict(research=[], thesis="No affordable lots"),
                            dict(targets=[], outlook="Wait", review_minutes=60)])
    monkeypatch.setattr(pm, "_ask", ask)
    obs = dict(state(), prices={a: 359, b: 79.2}, features={a: {}, b: {}}, eligible=[a, b], equity=100000)
    cfg = settings(market="HKStock", symbols=["00700.HK", "00941.HK"])
    assert pm.manage(8, cfg, obs, "lots")["action"] == "hold"
    final = ask.call_args.args[-1]
    assert final["instruments"] == {}
    assert final["screen_lot_coverage"] == {"eligible": 2, "priced": 2}
    assert final["screen_board_lots_hkd"][b]["cost_hkd"] == 39600


def test_compact_retry_keeps_prior_observation_separate_from_model_claims(monkeypatch):
    ask = Mock(side_effect=[LLMAPIError("limit", error_type="max_tokens_exceeded"),
                            dict(targets=[dict(symbol=A, pct="hold", reason="watch")], outlook="Wait",
                                 previous_observation={"pnl": 100}, review_minutes=30)])
    monkeypatch.setattr(pm, "_ask", ask)
    monkeypatch.setattr(pm, "_research", lambda *_: {A: {}})
    monkeypatch.setattr(desk.ResearchDesk, "supplement", lambda *_: None)
    previous = dict(at="2026-12-01", action="hold", reference_prices={A: 50, B: 40})
    obs = dict(state(), eligible=[A], close_only=[B], experience={"accepted_plans_not_fills": [previous]})
    plan = pm.manage(8, settings(symbols=["AAPL"]), obs, "retry")
    assert "under 80 characters" in ask.call_args.args[-2]
    assert ask.call_args.args[-1]["repair"]["reason"] == "output_limit"
    assert plan["previous_observation"] == dict(at="2026-12-01", action="hold",
                                               quoteChangePctNotPnl={A: -20.0}, levelsMetNow=[])


def test_hk_exact_lot_threshold_does_not_round_up(monkeypatch):
    key = "HKStock:00175.HK"
    monkeypatch.setattr("app.services.market.hk_board_lots.research_lots", lambda _: {key: 100})
    obs = dict(close_only=[], prices={key: 10.05}, equity=50000)
    assert pm._lot_context("HKStock", obs, {key})[key]["min_change_pct"] == 2.01


def test_hk_board_lot_keeps_planned_shares_across_small_quote_changes():
    a, b = "HKStock:00175.HK", "HKStock:01044.HK"
    cfg = settings(market="HKStock", symbols=["00175.HK", "01044.HK"], cap=100)
    obs = dict(state(), eligible=[a, b], prices={a: 14.66, b: 22.30}, equity=50000)
    facts = {k: dict(history={"close": 15}, eligible=True, board_lot=dict(shares=n, min_change_pct=p))
             for k, n, p in [(a, 1000, 29.32), (b, 500, 22.3)]}
    raw = dict(targets=[dict(symbol=a, pct=29.32, reason="A"), dict(symbol=b, pct=25, reason="B")],
               outlook="test", review_minutes=60)
    plan = pm.portfolio_plan(cfg, obs, facts, raw, "test")
    row = dict(cycle_id="lots", decision=plan, observation=obs)
    assert len(orders(row, obs, cfg)) == 2
    skipped = []
    results = orders(row, dict(obs, prices={a: 14.70, b: 22.4}), cfg, skipped)
    assert [(t["symbol"], t["target_shares"]) for t in results] == [(b, 500), (a, 1000)]
    assert [t["pct"] for t in results] == pytest.approx([22.4, 29.4])
    assert skipped == []
    assert row["decision"]["targets"][1]["pct"] == 29.32
    results = orders(row, dict(obs, prices={a: 14.70, b: 22.4}), dict(cfg, cap=29.32), skipped)
    assert [t["symbol"] for t in results] == [b]
    assert skipped == [(a, "position_cap")]
    skipped = []
    row["decision"]["targets"][1]["lot_shares"] = None
    assert [t["symbol"] for t in orders(row, obs, cfg, skipped)] == [b]
    assert skipped == [(a, "lotUnavailable")]
    raw["targets"][0]["pct"] = 29
    plan = pm.portfolio_plan(cfg, obs, facts, raw, "test", defer_small=True)
    assert [t["symbol"] for t in plan["targets"]] == [b]
    assert plan["deferred"] == [(a, "below_board_lot")]
    held = dict(obs, weights={a: 29.32}, sizes={a: 1000})
    raw["targets"][0]["pct"] = 0
    plan = pm.portfolio_plan(cfg, held, facts, raw, "test")
    sell, buy = orders(dict(row, observation=held, decision=plan), held, cfg)
    assert sell["symbol"] == a and sell["pct"] == 0 and buy["symbol"] == b


@pytest.mark.parametrize("price,expected", [(14.69, 1000), (14.70, 1000), (14.63, 1000), (15.30, 0)])
def test_hk_reprice_without_extra_lots_or_stale_orders(price, expected):
    k = "HKStock:00175.HK"
    obs = dict(state(), eligible=[k], prices={k: 14.69}, equity=50000)
    cfg = settings(market="HKStock", symbols=["00175.HK"], cap=100)
    item = dict(symbol=k, pct=29.38, lot_shares=1000)
    row = dict(cycle_id="lots", decision=dict(targets=[item]), observation=obs)
    skipped = []
    result = orders(row, dict(obs, prices={k: price}), cfg, skipped)
    if expected:
        assert result[0]["target_shares"] == expected
        assert not skipped
    else:
        assert not result and skipped == [(k, "review_price_changed")]


def test_hk_lots_preserve_ownership_and_cannot_spend_unsettled_sales():
    a, b = "HKStock:00175.HK", "HKStock:01044.HK"
    cfg = settings(market="HKStock", symbols=["00175.HK", "01044.HK"], cap=100)
    obs = dict(state(), eligible=[a, b], prices={a: 14.66, b: 22.30}, equity=50000,
               sizes={a: 3000}, weights={a: 87.96})
    plan = [dict(symbol=a, pct=58.64, lot_shares=1000), dict(symbol=b, pct=22.3, lot_shares=500)]
    row = dict(cycle_id="lots", decision=dict(targets=plan), observation=obs)
    skipped = []
    result = orders(row, dict(obs, prices={a: 14.62, b: 22.3}, weights={a: 87.72}), cfg, skipped)
    assert len(result) == 1 and result[0]["target_shares"] == 2000
    assert skipped == [(b, "insufficient_cash")]
    skipped = []
    assert orders(row, dict(obs, sizes={a: 2000}), cfg, skipped) == []
    assert skipped == [(a, "direction_changed"), (b, "direction_changed")]


def test_price_level_wakes_on_fresh_touch_only():
    obs = state()
    raw = dict(targets=[dict(symbol=A, pct="hold", reason="wait")], outlook="wait", review_minutes=90,
               price_levels={A: dict(above=43, below=37)})
    plan = pm.portfolio_plan(settings(), obs, {A: {}}, raw, "test")
    row = dict(observation=obs, decision=plan, age=301, state="consumed")
    for quote in (43, 37, 45):
        live = dict(obs, prices={A: quote})
        assert pm.review_event(row, live) == "price_move:" + A
        assert pm.review_event(row, dict(live, close_only=[A])) is None
        assert pm.review_event(dict(row, age=299), live) is None
    assert pm.review_event(row, obs) is None
    for bad in ({A: {"below": 40}}, {B: {"above": 54}}, {A: {"above": float("nan")}}, {A: {"over": 41}}):
        with pytest.raises(ValueError):
            pm.portfolio_plan(settings(), obs, {A: {}}, dict(raw, price_levels=bad), "test")


def test_feedback_uses_actual_exits_and_never_invents_zero_fee():
    fill = dict(symbol="AAPL", price=40, amount=2, type="close_long", created_at=NOW, profit=-5,
                commission_quote=.1, close_reason="stop_loss")
    rows = [fill, dict(fill, type="open_long", profit=0)]
    summary = summarize(rows)
    assert summary["window"]["negative_exits"] == 1
    assert summary["window"]["realized_less_window_fees"] == -5.2
    assert summary["latest_fills"][1]["gross"] is None
    assert summarize([dict(fill, commission_quote=None)])["window"]["realized_less_window_fees"] is None
    assert json.loads(json.dumps(summary))["window"]["realized_exits"] == 1


@pytest.mark.parametrize("mark,expected", [(94, "stop_loss"), (112, "take_profit")])
@pytest.mark.parametrize("failure", [TimeoutError("network"), RuntimeError("insufficient_credits")])
def test_offline_manager_still_exits_once_and_recovers(monkeypatch, mark, expected, failure):
    cfg = settings()
    session = LiveRiskSession(initial_capital=1000)
    rule = risk.ManagedRisk(1, cfg, 1000, {})
    positions = {A: dict(amount=1, avg_cost=100, side="long", last_price=mark)}
    assert not rule.recover(session, positions, [A])
    session.synchronize_positions(positions, observed_at=NOW)
    mailbox = InvestmentMailbox(1, 10, cfg)
    monkeypatch.setattr(mailbox, "_observe", Mock(return_value=state()))
    monkeypatch.setattr(mailbox, "_exchange", Mock(side_effect=failure))
    monkeypatch.setattr("app.services.ai_investment_runtime.append_strategy_log", Mock())
    assert not mailbox.poll(100, {}, [], 1000)
    mailbox._exchange.assert_called_once()
    assert not session.evaluate_protections({}, timestamp=NOW)
    intents = session.evaluate_protections({A: mark}, timestamp=NOW)
    assert len(intents) == 1 and expected in intents[0].reason and intents[0].value == 0
    restarted = DetachedRisk(session.session_snapshot(), {}, initial_capital=1000)
    restarted.synchronize_positions(positions, observed_at=NOW)
    assert not restarted.evaluate_protections({A: mark}, timestamp=NOW)
    restarted.release_protection_exit(A)
    assert len(restarted.evaluate_protections({A: mark}, timestamp=NOW)) == 1


@pytest.mark.parametrize("profit,peak,equity", [(0, 1200, 1080), (10, 1000, 1100)])
def test_portfolio_exit_survives_restart_outage_and_partial_fill(monkeypatch, profit, peak, equity):
    cfg = settings(profit=profit)
    pending = Mock(return_value={"AAPL"})
    monkeypatch.setattr(risk, "pending_symbols", pending)
    guard = risk.ManagedRisk(1, cfg, 1000, {"strategyState": {"peak": peak}})
    session = DetachedRisk({}, {}, initial_capital=1000)
    held = [dict(symbol=A, size=2, side="long", current_price=100)]
    batch, _, reason = guard.evaluate(session, NOW, equity, held)
    assert reason and not batch
    snapshot = {}
    guard.checkpoint(snapshot, Mock(), Mock(), 30)
    guard = risk.ManagedRisk(1, cfg, 1000, snapshot)
    assert not guard.complete([])
    pending.return_value = set()
    batch, _, reason2 = guard.evaluate(session, NOW, 1070, held)
    assert reason2 == reason and len(batch) == 1 and batch[0].value == 0
    assert not guard.complete(held)
    assert not guard.evaluate(session, NOW, 1070, held)[0]
    guard.retry_at = 0
    assert len(guard.evaluate(session, NOW, 1070, [dict(held[0], size=1)])[0]) == 1
    assert guard.complete([])


def test_no_silent_clipping_of_protection():
    with pytest.raises(ValueError):
        settings(take=501)


def test_portfolio_exit_skips_only_unpriced_and_pending_symbols(monkeypatch):
    guard = risk.ManagedRisk(1, settings(), 1000, {"managerRisk": {"exit": "ai_max_drawdown"}})
    session = DetachedRisk({}, {}, initial_capital=1000)
    held = [dict(symbol=A, size=2, side="long", current_price=100),
            dict(symbol=B, size=1, side="long", current_price=90)]
    monkeypatch.setattr(risk, "pending_symbols", lambda sid, market: {"AAPL"})
    orders, _, reason = guard.evaluate(session, NOW, 1200, held)
    assert reason == "ai_max_drawdown" and [o.symbol for o in orders] == [B]
    guard.retry_at = 0
    held[1]["current_price"] = 0
    assert not guard.evaluate(session, NOW, 1300, held)[0]
    assert not guard.complete(held)
    held[1]["current_price"] = 92
    assert guard.evaluate(session, NOW, 1300, held)[0][0].symbol == B


@pytest.mark.parametrize("error,cause", [(TimeoutError("sensitive"), "TimeoutError"),
                                         (LLMAPIError("sensitive", error_type="max_tokens_exceeded"), "output_limit"),
                                         (LLMAPIError("sensitive", status_code=429), "LLMAPIError_429"),
                                         (ValueError("outside_universe"), "outside_universe"),
                                         (ValueError("outside_universe sensitive"), "ValueError"),
                                         (ValueError("unknown_topic"), "unknown_topic"),
                                         (RuntimeError("insufficient_credits sensitive"), "insufficient_credits")])
def test_failed_review_has_no_targets_and_does_not_log_secrets(monkeypatch, error, cause):
    from contextlib import nullcontext
    from app.tasks import ai_investment as jobs

    db, logs, decide = Mock(), Mock(), Mock(side_effect=error)
    cur = db.cursor.return_value
    cur.fetchall.return_value = []
    cur.fetchone.side_effect = [dict(user_id=8, run_id=5, execution_mode="signal", requested_at=NOW,
                                     observation=state(), cfg=settings()), {"state": "failed"}]
    monkeypatch.setattr(jobs, "get_pg_transaction", lambda: nullcontext(db))
    monkeypatch.setattr(jobs, "get_pg_connection", lambda: nullcontext(db))
    monkeypatch.setattr(jobs, "append_strategy_log", logs)
    archive = Mock()
    monkeypatch.setattr("app.services.ai_investment_usage.record_review", archive)
    monkeypatch.setattr("app.services.ai_allocation.decide", decide)
    monkeypatch.setattr("app.services.ai_investment_journal.snapshot", lambda *_: {})
    history = Mock(return_value={"window": {"negative_exits": 2}})
    monkeypatch.setattr("app.services.ai_investment_memory.experience", history)
    jobs.allocate.run(7, "current")
    assert decide.call_args.args[3] == "ai-invest-7-current"
    assert archive.call_args.args[-1] == "failed"
    history.assert_called_once_with(cur, 7, 8, 5, "signal")
    assert decide.call_args.args[2]["experience"]["window"]["negative_exits"] == 2
    status, payload, sid, cycle = cur.execute.call_args.args[1]
    assert (sid, cycle, status, json.loads(payload)["failure"]) == (7, "current", "failed", cause)
    assert "targets" not in json.loads(payload) and "sensitive" not in payload
    assert logs.call_args.args[1] == "warning" and "sensitive" not in str(logs.call_args)


def test_reviews_join_only_matching_orders_and_hide_identifiers():
    from app.services.ai_investment_memory import experience

    cur = Mock()
    fill = dict(symbol="AAPL", price=100., amount=2, type="open_long", created_at=NOW, profit=None,
                commission_quote=0, close_reason="")
    cur.fetchall.side_effect = [[{"plans": [{"cycle": "private", "action": "rebalance"}]}],
                               [{"period": None, "fills": 2}],
                               [dict(fill, origin="private"), dict(fill, origin=None)]]
    review = experience(cur, 31, 4, 17, "signal")
    assert [f["plan_number"] for f in review["latest_fills"]] == [1, None]
    assert "private" not in json.dumps(review)
    assert review["accepted_plans_not_fills"] == [{"plan_number": 1, "action": "rebalance"}]
    assert "qd_strategy_virtual_trades" in cur.execute.call_args.args[0]


def test_hold_records_fresh_reference_quotes_without_creating_a_target():
    from app.services.ai_investment_memory import remember

    cur = Mock()
    observation = dict(prices={A: 40, B: 35}, close_only=[B], equity=1000)
    decision = dict(action="hold", outlook="Watch", targets=[], rationale=[[A, "Wait"], [B, "Delayed"]])
    remember(cur, dict(strategy_id=1, run_id=2, cycle_id="hold", requested_at=NOW,
                       observation=observation, decision=decision))
    saved = json.loads(cur.execute.call_args.args[1][2])["plans"][0]
    assert saved["reference_prices"] == {A: 40}
    assert not saved["targets"] and not saved["holdings_pct"]


def test_follow_up_compares_observed_prices_without_making_up_fills():
    from app.services.ai_investment_memory import with_outcomes

    obs = dict(state(), close_only=[B])
    history = {"accepted_plans_not_fills": [
        {"review_focus": "sizing", "reference_prices": {A: 32, B: 40, "USStock:AMD": 100}}
    ], "latest_fills": []}
    result = with_outcomes(history, obs)
    assert result["accepted_plans_not_fills"] == [
        {"review_focus": "sizing", "quote_change_pct_not_pnl": {A: 25.0}}]
    assert not result["latest_fills"] and "reference_prices" in history["accepted_plans_not_fills"][0]


@pytest.mark.parametrize("thesis", [None, {A: "margins"}, ["competition"], "outlook"])
def test_watch_correction_requires_new_valid_plan(monkeypatch, thesis):
    wrong = dict(targets=[dict(symbol=A, pct=10, reason="first")], outlook="Buy", review_minutes=30,
                 watch={A: "bad"})
    good = dict(wrong, watch={}, targets=[dict(symbol=A, pct="hold", reason="wait")], outlook="Wait")
    asks = Mock(side_effect=[dict(research=[A], thesis=thesis), wrong, good])
    monkeypatch.setattr(pm, "_ask", asks)
    monkeypatch.setattr(pm, "_research", lambda keys, uid: {k: {} for k in keys})
    monkeypatch.setattr(pm, "overview", lambda *args: {})
    capture = {}
    result = pm.manage(2, settings(), dict(state(), audit_capture=capture), "test")
    assert capture["proposal"]["parameters"]["watch." + A] == "bad"
    assert "watch." + A not in capture["revision"]["proposal"]["parameters"]
    assert result["action"] == "hold" and result["targets"] == []
    assert asks.call_count == 3 and "watch={}" in asks.call_args.args[4]
    asks.side_effect = [dict(research=[A], thesis=thesis), wrong, wrong]
    with pytest.raises(ValueError, match="invalid_watch_value"):
        pm.manage(2, settings(), state(), "again")
    assert asks.call_count == 6


@pytest.mark.parametrize("partial", [
    {"outlook": "No decision supplied"},
    {"targets": [dict(symbol=B, pct=20, reason="omitted holding")]},
    {"targets": [dict(symbol=A, pct=0, reason="omitted candidate")]},
])
def test_correction_requires_all_holdings_and_candidates_without_inferred_orders(monkeypatch, partial):
    screen = dict(research=[B], thesis="Compare")
    held = dict(state(), weights={A: 10}, sizes={A: 2}, entry={A: 40})
    valid = dict(targets=[dict(symbol=k, pct="hold", reason="wait") for k in (A, B)],
                 outlook="Hold", review_minutes=60)
    asks = Mock(side_effect=[screen, partial, valid])
    monkeypatch.setattr(pm, "_ask", asks)
    monkeypatch.setattr(pm, "_research", lambda keys, uid: {k: {} for k in keys})
    monkeypatch.setattr(pm, "overview", lambda *args: {})
    result = pm.manage(2, settings(), held, "test")
    assert result["action"] == "hold" and not result["targets"]
    assert asks.call_count == 3 and "incomplete_plan" in asks.call_args.args[4]
    assert "exactly 2 objects" in asks.call_args.args[4]
    assert asks.call_args.args[-1]["required_symbols"] == [A, B]
    asks.side_effect = [screen, partial, partial]
    with pytest.raises(ValueError, match="^incomplete_plan$"):
        pm.manage(2, settings(), held, "again")
    assert asks.call_count == 6


@pytest.mark.parametrize("field,value,issue", [
    ("pct", "10%", "invalid_target_pct"),
    ("pct", 101, "invalid_target_pct"),
    ("pct", True, "invalid_target_pct"),
    ("review_minutes", "60", "invalid_review_minutes"),
    ("review_minutes", 1441, "invalid_review_minutes"),
    ("drawdown_pct", None, "invalid_drawdown_pct"),
    ("price_levels", {A: {"above": "secret-value"}}, "invalid_level"),
])
def test_number_correction_identifies_field_without_reusing_failed_plan(monkeypatch, field, value, issue):
    from app.tasks.ai_investment import _SAFE_FAILURES
    from app.services.ai_investment_usage import _issue

    wrong = dict(targets=[dict(symbol=A, pct=10, reason="first")], outlook="Plan", review_minutes=60,
                 drawdown_pct=10)
    if field == "pct":
        wrong["targets"][0][field] = value
    else:
        wrong[field] = value
    screen = dict(research=[A], thesis="Review")
    good = dict(targets=[dict(symbol=A, pct="hold", reason="wait")], outlook="Wait", review_minutes=90)
    asks = Mock(side_effect=[screen, wrong, good])
    monkeypatch.setattr(pm, "_ask", asks)
    monkeypatch.setattr(pm, "_research", lambda keys, uid: {k: {} for k in keys})
    monkeypatch.setattr(pm, "overview", lambda *args: {})
    result = pm.manage(2, automatic(), state(), "test")
    assert result["action"] == "hold" and result["targets"] == [] and result["review_minutes"] == 90
    assert issue in _SAFE_FAILURES and _issue(issue) == "invalidPlan"
    assert issue in asks.call_args.args[4] and field in asks.call_args.args[4].split("prior reply")[-1]
    assert "secret-value" not in asks.call_args.args[4] and asks.call_count == 3
    asks.side_effect = [screen, wrong, wrong]
    with pytest.raises(ValueError, match=f"^{issue}$"):
        pm.manage(2, automatic(), state(), "again")
    assert asks.call_count == 6


def automatic(**extra):
    return validate(dict(dict(name="Autonomous", model="test", frequency="adaptive", mode="signal",
                              market="USStock", symbols=["AAPL", "NVDA"], capital=1000), **extra))


@pytest.mark.parametrize("bad", [True, "5", 0, -1, 0.09, 100, float("inf"), float("nan")])
def test_explicit_invalid_limits_are_never_downgraded_to_automatic(bad):
    with pytest.raises(ValueError):
        automatic(drawdown=bad)


@pytest.mark.parametrize("value", [None, 0, True, "10", 100, float("nan")])
def test_no_increase_without_a_valid_manager_limit(value):
    facts = {A: {"eligible": True, "history": {"close": 40}}}
    decision = dict(targets=[dict(symbol=A, pct=100, reason="Position")], outlook="Plan", review_minutes=60,
                    drawdown_pct=value)
    with pytest.raises(ValueError):
        pm.portfolio_plan(automatic(), state(), facts, decision, "Review")
    decision["targets"][0]["pct"] = "hold"
    assert pm.portfolio_plan(automatic(), state(), facts, decision, "Review")["action"] == "hold"


def test_autonomous_plan_arms_before_trading_then_protects_without_model(monkeypatch):
    from contextlib import contextmanager
    from app.services import ai_investment_runtime as runtime
    from app.services.ai_investment import source

    cfg = automatic(drawdown=None)
    assert (cfg["cap"], cfg["drawdown"], cfg["stop"], cfg["take"]) == (100, 0, 0, 0)
    code = source(cfg)
    obs = dict(state(), peak_equity=1000)
    llm = Mock(side_effect=[
        dict(research=[A], thesis="Review"),
        dict(targets=[dict(symbol=A, pct=82, reason="Allocate")], review_minutes=30,
             outlook="Manage downside", drawdown_pct=8.5)])
    monkeypatch.setattr(pm, "_ask", llm)
    monkeypatch.setattr(pm, "_research", lambda keys, uid: {A: {}})
    monkeypatch.setattr(pm, "overview", lambda *args: {})
    plan = pm.manage(1, cfg, obs, "cycle")
    assert plan["drawdown_pct"] == 8.5
    prompt = llm.call_args.args
    assert "drawdown_pct" in prompt[-2]
    assert prompt[-1]["portfolio"]["current_drawdown_pct"] == 5
    assert prompt[-1]["portfolio"]["limits_pct"] == {"cap": 100}
    row = dict(decision=plan, observation=obs, state="ready", age=20, strategy_id=1,
               run_id=10, cycle_id="first", requested_at=NOW)
    db = Mock()
    cur = db.cursor.return_value
    commit = Mock()

    @contextmanager
    def transaction():
        yield db
        commit()

    monkeypatch.setattr(runtime, "get_pg_transaction", transaction)
    monkeypatch.setattr(runtime, "append_strategy_log", Mock())
    box = InvestmentMailbox.bind(1, 10, cfg, code)
    guard = risk.ManagedRisk(1, box.cfg, 1000, {})
    monkeypatch.setattr(box, "_observe", lambda *args: dict(obs))
    session = DetachedRisk({}, {}, initial_capital=1000)
    assert not guard.evaluate(session, NOW, 1000, [])[2]
    for at, locked, failure in [(100, None, None), (200, {"id": 1}, IOError())]:
        cur.fetchone.side_effect = [None, row, row, locked]
        commit.side_effect = failure
        assert not box.poll(at, {}, [], 950)
        assert "manager_drawdown" not in cfg
    cur.fetchone.side_effect = [None, row, row, {"id": 1}]
    commit.side_effect = None
    assert box.poll(300, {}, [], 950) == [dict(symbol=A, pct=82, ref="ai-first-0")]
    assert cfg["manager_drawdown"] == 8.5
    assert source(cfg) == code
    assert not guard.recover(session, {}, [A])
    monkeypatch.setattr(risk, "pending_symbols", lambda *args: set())
    held = [dict(symbol=A, size=1, side="long", current_price=40)]
    assert not guard.evaluate(session, NOW, 916, held)[2]
    restarted = risk.ManagedRisk(1, dict(cfg), 1000, {})
    exits, _, reason = restarted.evaluate(session, NOW, 915, held)
    assert reason == "ai_max_drawdown" and len(exits) == 1 and exits[0].value == 0
    assert llm.call_count == 2


def test_owner_and_locked_limits_cannot_be_replaced_by_a_later_plan():
    facts = {A: {"eligible": True, "history": {"close": 40}}}
    decision = dict(targets=[dict(symbol=A, pct=20, reason="Entry")], outlook="Plan", review_minutes=60,
                    drawdown_pct=98)
    for cfg in [settings(), dict(automatic(), manager_drawdown=7)]:
        assert "drawdown_pct" not in pm.portfolio_plan(cfg, state(), facts, decision, "Review")
    cfg = dict(settings(), manager_drawdown=50)
    guard = risk.ManagedRisk(1, cfg, 1000, {})
    session = DetachedRisk({}, {}, initial_capital=1000)
    assert guard.evaluate(session, NOW, 900, [])[2] == "ai_max_drawdown"
