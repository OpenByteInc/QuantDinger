"""Portfolio scope, review lifecycle and execution boundaries."""
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import ai_manager as pm
from app.services.ai_investment import FACTORS, source, validate
from app.services.ai_investment_runtime import InvestmentMailbox, orders
from app.services.strategy_v2.contract import compile_strategy_v2

A, B, C = "USStock:AAPL", "USStock:NVDA", "USStock:INTC"


def test_research_prices_are_compared_to_each_average_before_inference():
    levels = {"5": 1508, "10": 1465.68, "20": 1466.33, "30": None}
    comparisons = pm._price_comparisons(1466.33, {"daily_sma": levels})
    assert comparisons["SMA10"]["price_is"] == "above"
    assert comparisons["SMA10"]["gap_pct"] == 0.0443
    assert comparisons["SMA5"]["price_is"] == "below"
    assert comparisons["SMA20"]["price_is"] == "equal"
    assert "SMA30" not in comparisons
    assert pm._price_comparisons(7.61, {"daily_sma": {"20": 7.584}})["SMA20"]["price_is"] == "above"
    assert pm._price_comparisons(7.61, {}) == {}


def test_crypto_daily_timestamp_is_end_of_interval_and_short_histories_still_work():
    key = "Crypto:BTC/USDT@okx:spot"
    index = pd.date_range(end="2026-12-20 16:00:00", periods=21, freq="D")
    bars = pd.DataFrame({"close": range(100, 121)}, index=index)
    data = pm.history_features({key: bars, A: bars.iloc[-2:]})
    assert data[key]["date"] == "2026-12-21T16:00:00+00:00"
    assert data[key]["20"] == 20
    assert data[A]["date"] == "2026-12-20"
    assert "20" not in data[A]


def config(**changes):
    return validate(dict(dict(name="Manager", model="configured", mode="signal", capital=40000, frequency="adaptive",
                              market="USStock", symbols=["AAPL", "NVDA"], cap=30, drawdown=12, stop=5,
                              weights=dict.fromkeys(FACTORS, 10)), **changes))


@pytest.mark.parametrize("market,pool", [("USStock", "sp500"), ("HKStock", "hk_tech30"), ("CNStock", "csi300")])
def test_dynamic_market_and_no_implicit_orders(market, pool):
    cfg = dict(config(market=market, symbols=[], poolId=5), pool_code=pool)
    manifest = compile_strategy_v2(source(cfg)).manifest
    assert manifest.markets == (market,)
    assert manifest.universe.reference == "POOL:" + pool
    assert not manifest.universe.instruments


def test_custom_list_can_extend_beyond_ten():
    assert len(config(symbols=list("ABCDEFGHIJKLMNOPQ"))["instruments"]) == 17


@pytest.mark.parametrize("change", [{"symbols": []}, {"poolId": 3}, {"poolId": -1, "symbols": []},
                                    {"poolId": 4, "symbols": [], "market": "Crypto"}, {"mode": "live"}])
def test_invalid_scope_and_unconfirmed_live(change):
    with pytest.raises(ValueError):
        config(**change)


def observation():
    return dict(sizes={A: 1}, weights={A: 10}, entry={A: 100}, prices={A: 100, B: 50, C: 30}, equity=1000,
                eligible=[B, C], features={B: {"close": 50}}, close_only=[], trigger="initial", previous={})


def test_review_requires_a_trigger_and_respects_cooldown():
    old = observation()
    row = dict(observation=old, state="consumed", age=301, decision=dict(review_minutes=60, watch={B: 3}))
    assert pm.review_event(None, old) == "initial"
    assert pm.review_event(row, old) is None
    assert pm.review_event(dict(row, age=3600), old) == "manager_review"
    assert pm.review_event(row, dict(old, sizes={})) == "positions_changed"
    assert pm.review_event(row, dict(old, equity=975)) == "equity_move"
    assert pm.review_event(row, dict(old, eligible=[C])) == "universe_changed"
    moved = dict(old, prices={B: 55})
    assert pm.review_event(row, moved) == "price_move:" + B
    assert pm.review_event(row, dict(moved, close_only=[B])) is None
    for status in ("queued", "thinking", "failed", "discarded"):
        assert pm.review_event(dict(row, state=status), moved) is None
        assert pm.review_event(dict(row, state=status, age=1000), moved) == "retry"
    assert pm.review_event(dict(row, age=65), moved) is None


def test_fluctuating_history_coverage_is_not_a_paid_review_trigger():
    old = dict(observation(), pool_members=[B, C])
    row = dict(observation=old, state="consumed", age=301, decision=dict(review_minutes=60))
    partial = dict(old, eligible=[C])
    assert pm.review_event(row, partial) is None
    assert pm.review_event(dict(row, observation=partial), old) is None
    assert pm.review_event(row, dict(partial, pool_members=[C])) == "universe_changed"
    assert pm.review_event(row, dict(partial, pool_members=[A, B, C])) == "universe_changed"
    assert pm.review_event(dict(row, age=3600), partial) == "manager_review"
    legacy = dict(row, observation=dict(observation(), eligible=[B]))
    assert pm.review_event(legacy, partial) is None
    assert pm.review_event(legacy, dict(partial, pool_members=[C])) == "universe_changed"


def test_single_missing_quote_does_not_block_screening_but_cannot_execute(monkeypatch):
    box = InvestmentMailbox(1, 2, config())
    frames = {k: pd.DataFrame(dict(close=list(range(30, 51)), volume=[100] * 21)) for k in (A, B, C)}
    members = [dict(key=k, market="USStock") for k in frames]
    held = [dict(symbol=A, side="long", size=1, entry_price=99)]
    state = box._observe({A: 100}, held, 1000, frames, 1, members)
    assert state["eligible"] == [A, B] and state["close_only"] == [B]
    partial = box._observe({A: 100}, held, 1000, {A: frames[A]}, 1, members)
    assert partial["eligible"] == [A] and partial["pool_members"] == [A, B]
    assert state["features"][B]["20"] == 66.67
    assert not box._observe({B: 50}, held, 1000, frames, 1, members)
    row = dict(observation=state, decision=dict(targets=[dict(symbol=B, pct=10)]), cycle_id="abc")
    assert not orders(row, state, config())
    fresh = dict(state, close_only=[])
    assert not orders(row, fresh, config())
    row["observation"] = fresh
    assert len(orders(row, fresh, config())) == 1
    assert not orders(row, dict(fresh, eligible=[A]), config())
    assert not orders(row, dict(fresh, prices={A: 100, B: 55}), config())


def decision(rows):
    return dict(outlook="Cash is available.", targets=[dict(symbol=k, pct=v, reason="Risk") for k, v in rows],
                watch={B: 2}, review_minutes=120, factor="events")


def test_manager_chooses_what_to_research_and_must_revisit_holdings(monkeypatch):
    llm = Mock(side_effect=[dict(research=[B], thesis="Verify"), decision([(A, 0), (B, 15)])])
    monkeypatch.setattr(pm, "_ask", llm)
    research = Mock(return_value={A: {}, B: {}})
    monkeypatch.setattr(pm, "_research", research)
    result = pm.manage(4, config(), observation(), "cycle")
    research.assert_called_once_with([A, B], 4)
    assert [x.args[3] for x in llm.call_args_list] == ["screen", "allocate"]
    assert result["targets"] == [{"symbol": A, "pct": 0}, {"symbol": B, "pct": 15}]
    assert result["watch"] == {A: 2, B: 2} and result["review_minutes"] == 120


def test_reject_unauthorized_research_before_fetch(monkeypatch):
    monkeypatch.setattr(pm, "_ask", Mock(return_value=dict(research=["USStock:UNKNOWN"], thesis="test")))
    read = Mock()
    monkeypatch.setattr(pm, "_research", read)
    with pytest.raises(ValueError):
        pm.manage(1, config(), observation(), "cycle")
    read.assert_not_called()


def test_can_remain_in_cash_without_research(monkeypatch):
    llm = Mock(side_effect=[dict(research=[], thesis="Wait"), dict(decision([]), watch={})])
    monkeypatch.setattr(pm, "_ask", llm)
    state = dict(observation(), sizes={}, weights={}, entry={})
    assert pm.manage(1, config(), state, "cycle")["action"] == "hold"


def test_outside_pool_is_reduce_only_and_unverified_entries_blocked():
    facts = {A: dict(eligible=False), B: dict(eligible=True, history={}, research={})}
    assert not pm.portfolio_plan(config(), observation(), facts, decision([(A, 20), (B, 10)]), "a")["targets"]
    accepted = pm.portfolio_plan(config(), observation(), facts, decision([(A, 5), (B, "hold")]), "a")
    assert accepted["targets"] == [dict(symbol=A, pct=5)]


@pytest.mark.parametrize("changes", [dict(review_minutes=1), dict(watch={C: 5}), dict(watch={B: 0}),
                                     dict(review_minutes=float("inf")), dict(targets=[]),
                                     dict(targets=[dict(symbol=B, pct=31, reason="x")])])
def test_bad_plan_does_not_trade(changes):
    plan = dict(decision([(B, 15)]), **changes)
    with pytest.raises(ValueError):
        pm.portfolio_plan(config(), observation(), {B: dict(eligible=True, history=True)}, plan, "t")


def test_us_equity_ticker_aliases_are_checked_before_research_and_allocation(monkeypatch):
    plan = dict(decision([("AAPL", 0), ("NVDA", 15)]), watch={"NVDA": 2})
    research = Mock(return_value={A: {}, B: {}})
    monkeypatch.setattr(pm, "_research", research)
    monkeypatch.setattr(pm, "_ask", Mock(side_effect=[dict(research=["NVDA"], thesis="Check"), plan]))
    result = pm.manage(4, config(), observation(), "cycle")
    research.assert_called_once_with([A, B], 4)
    assert result["targets"] == [dict(symbol=A, pct=0), dict(symbol=B, pct=15)]
    assert result["watch"] == {A: 2, B: 2}


@pytest.mark.parametrize("keys", [["NVDA", B], ["UNKNOWN"], ["HKStock:NVDA"], ["NVD"], [None]])
def test_invalid_research_aliases_do_not_cross_markets_or_duplicate(monkeypatch, keys):
    read = Mock()
    monkeypatch.setattr(pm, "_research", read)
    monkeypatch.setattr(pm, "_ask", Mock(return_value=dict(research=keys, thesis="Check")))
    with pytest.raises(ValueError):
        pm.manage(4, config(), observation(), "cycle")
    read.assert_not_called()


def test_ambiguous_aliases_and_duplicate_weights_do_not_execute():
    with pytest.raises(ValueError):
        pm._instrument_key("NVDA", [B, "HKStock:NVDA"])
    for plan in (decision([(B, "hold"), ("NVDA", 0)]),
                 dict(decision([(A, "hold"), (B, "hold")]), watch={B: 3, "NVDA": 4})):
        with pytest.raises(ValueError):
            pm.portfolio_plan(config(), observation(), {A: {}, B: {}}, plan, "Check")


@pytest.mark.parametrize("stage", ["screen", "allocate", "allocate2"])
@pytest.mark.parametrize("priorities", [None, dict(technical=40, fundamental=25, events=20, macro=10, options=5)])
def test_ask_binds_decision_and_only_sends_explicit_research_priorities(monkeypatch, stage, priorities):
    import json
    from contextlib import nullcontext

    from app.services.llm import LLMService
    monkeypatch.setattr("app.services.ai_token_meter.billing_actor", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(pm, "_remaining_budget", lambda uid, key: 5)
    monkeypatch.setattr("app.services.copilot_agent.model_context.model_context", lambda *a: nullcontext())
    monkeypatch.setattr(LLMService, "__init__", lambda self, **kw: None)
    cycle_id = "ai-invest-1234567890ab"
    decision_id = "1234567890ab-" + stage
    cfg = validate(dict(name="Manager", model="test", mode="signal", capital=5000, frequency="adaptive",
                        market="USStock", symbols=["AAPL"], **({"weights": priorities} if priorities else {})))
    cfg["channel"] = 1

    def call(self, messages, **kw):
        data = json.loads(messages[1]["content"])
        assert data["decision_id"] == decision_id
        if priorities is None:
            assert "priorities" not in data
        else:
            assert data["priorities"] == priorities
        assert "preferences" not in data
        assert '{"decision_id":"' + decision_id + '",' in messages[0]["content"]
        return '{"targets":[]}'

    monkeypatch.setattr(LLMService, "call_llm_api", call)
    with pytest.raises(ValueError, match="unmatched_plan"):
        pm._ask(1, cfg, cycle_id, stage, "test", {})
