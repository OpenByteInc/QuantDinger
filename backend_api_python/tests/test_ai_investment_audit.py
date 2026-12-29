from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import pytest

from app.services.ai_investment import validate
from app.services.ai_investment_audit import account_kind, cohort, evaluate, hypothesis, proposal
from app.services.ai_investment_health import summary
from app.services.ai_investment_runtime import orders
from app.services.ai_manager import scheduled_review
from app.services.openapi_brokers.forthright import _retry_seconds


NOW = datetime(2026, 12, 28, 8, tzinfo=timezone.utc)
KEY = "HKStock:02618.HK"
OTHER = "HKStock:02318.HK"
NAMES = {KEY: ["京东物流"], OTHER: ["中国平安"]}
CFG = dict(frequency="adaptive", cap=100, market="HKStock", instruments=[KEY, OTHER])


def basket(pct, kind="broker", old=0, outlook="中国平安（02618.HK）"):
    state = dict(prices={KEY: 10}, eligible=[KEY], sizes={}, weights={KEY: old}, equity=10000,
                 account_kind=kind)
    decision = dict(targets=[dict(symbol=KEY, pct=pct)], outlook=outlook)
    decision["audit"] = evaluate(state, CFG, decision, NAMES, NOW)
    return dict(cycle_id="abcd", decision=decision, observation=state), state


@pytest.mark.parametrize("kind", ["paper", "signal", "broker"])
def test_mismatch_never_substitutes_or_rewrites_model_answer(kind):
    row, state = basket(25, kind)
    assert row["decision"]["audit"]["conflicts"][0]["namedSymbol"] == OTHER
    skipped = []
    result = orders(row, state, CFG, skipped)
    assert row["decision"]["targets"] == [dict(symbol=KEY, pct=25)]
    if kind == "broker":
        assert result == [] and skipped == [(KEY, "identityConflict")]
    else:
        assert result == [dict(symbol=KEY, pct=25, ref="ai-abcd-0")] and not skipped


def test_comparison_is_not_conflict_or_override():
    row, state = basket(25, outlook="比较中国平安与京东物流（02618.HK）")
    assert not row["decision"]["audit"]["conflicts"]
    assert orders(row, state, CFG)[0]["symbol"] == KEY


def test_risk_rules_defer_only_and_do_not_block_exit():
    for target, reason in [(1, "tradeFloor"), (100, "feeReserve"), (20, None)]:
        row, state = basket(target, "paper")
        skipped = []
        result = orders(row, state, dict(CFG, min_trade=101, fee_buffer=5), skipped)
        assert skipped == ([(KEY, reason)] if reason else [])
        assert bool(result) == (reason is None)
    row, state = basket(0, old=15)
    assert orders(row, state, dict(CFG, min_trade=8000, fee_buffer=99))[0]["pct"] == 0


def test_failed_plan_preserves_public_fields_only():
    raw = dict(targets=[dict(symbol=KEY, pct=120, reason="bad", hidden="secret")], raw="secret")
    saved = proposal(raw)
    assert saved["targets"] == [[KEY, 120, "bad"]]
    assert "secret" not in str(saved)
    assert proposal({"research": []}) is None


@pytest.mark.parametrize("conflict", [True, False])
def test_only_final_model_rationale_affects_the_order_guard(conflict):
    ok, mismatch = "京东物流: review", "中国平安: review"
    def answer(reason):
        return proposal(dict(targets=[dict(symbol=KEY, pct=15, reason=reason)]))

    capture = dict(proposal=answer(ok if conflict else mismatch),
                   revision=dict(accepted=True, proposal=answer(mismatch if conflict else ok)))
    result = dict(targets=[dict(symbol=KEY, pct=15)])
    audit = evaluate({"audit_capture": capture}, CFG, result, NAMES, NOW)
    assert bool(audit["conflicts"]) is conflict
    assert audit["proposal"] != audit["revision"]["proposal"]


def test_paper_requires_verified_gateway():
    row = dict(venue="forthright", user_id=3, credential=4, execution_mode="live")
    with patch("app.services.exchange_execution.resolve_exchange_config") as resolve:
        for gateway, expected in [("live", "broker"), ("sandbox", "paper")]:
            resolve.return_value = dict(exchange_id="forthright", gateway_environment=gateway)
            assert account_kind(row) == expected
            resolve.assert_called_with({"exchange_id": "forthright", "credential_id": 4}, user_id=3)
        assert account_kind(dict(row, credential=None)) == "broker"


def test_experiment_fingerprint_ignores_model_but_not_pool_or_capital():
    key = cohort(CFG, {}, "paper", "50000")
    assert key == cohort(dict(CFG, model="other"), {"pool_members": [OTHER, KEY]}, "paper", 50000)
    assert key != cohort(CFG, {}, "paper", 5000)
    assert key != cohort(CFG, {"pool_members": [OTHER]}, "paper", 50000)
    assert key != cohort(dict(CFG, cap=20), {}, "paper", 50000)


def test_early_supported_is_only_an_annotation():
    a = dict(test="未来三周", at=(NOW - timedelta(days=2)).isoformat(), verdict="supported")
    assert hypothesis(a, NOW)["early"]
    assert a["verdict"] == "supported"
    assert not hypothesis(a, NOW + timedelta(days=20))["early"]
    assert not hypothesis(dict(a, verdict="unresolved"), NOW)["early"]


def test_recovery_clears_current_warning_but_not_gap():
    row = defaultdict(lambda: None, gap_minutes=659, quote_warning=NOW, failures=4, issue="modelRateLimit")
    assert summary(row)["quoteWarning"]
    row.update(recovery=NOW + timedelta(minutes=1), failures=0)
    health = summary(row)
    assert not health["quoteWarning"] and health["gapMinutes"] == 659 and health["issue"] is None


def test_limits_optional_and_validated():
    body = dict(name="a", mode="signal", frequency="adaptive", market="USStock",
                symbols=["AAPL"], capital=1000, model="sample")
    cfg = validate(body)
    assert cfg["stop"] == cfg["take"] == cfg["min_trade"] == cfg["fee_buffer"] == 0
    assert validate(dict(body, minTrade=55, feeBuffer=3))["min_trade"] == 55
    for override in [dict(stop=0), dict(take=501), dict(cap=101), dict(feeBuffer=-1), dict(minTrade=True)]:
        with pytest.raises(ValueError):
            validate(dict(body, **override))


def test_rate_limits_are_not_instant_retries():
    row = dict(age=900, state="failed", decision=dict(failure="LLMAPIError_429"))
    assert scheduled_review(row) is None
    assert scheduled_review(dict(row, age=1800)) == "retry"
    assert _retry_seconds("garbage") is None
    assert _retry_seconds("12") == 12
    until = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert 290 <= _retry_seconds(format_datetime(until)) <= 301


@pytest.mark.parametrize(("kind", "price"), [("market", 0), ("limit", 94)])
def test_intent_reference_price_is_not_an_order_limit(kind, price):
    from app.services.strategy_v2 import live_execution as live

    request = live.LiveOrderRequest(strategy_id=1, strategy_run_id=2, user_id=3,
                                    symbol="AAPL", action="open_long", quantity=5,
                                    signal_timestamp=123, reference_price=100, market_type="spot",
                                    execution_mode="signal", order_type=kind, execution_algo=kind, limit_price=price)
    gateway = live.StrategyV2OrderGateway()
    with (patch.object(live, "OrderIntentService") as service,
          patch.object(gateway, "_assert_runtime_fence"),
          patch.object(gateway, "_failure_circuit_open", return_value=False),
          patch.object(gateway, "_exit_size_retry_deferred", return_value=False)):
        create = service.return_value.create_intent
        create.return_value.existing = True
        create.return_value.status = "ai_rejected"
        gateway.submit(request)
        assert create.call_args.kwargs["order_type"] == kind
        assert create.call_args.kwargs["execution_algo"] == kind
        assert create.call_args.kwargs["limit_price"] == price


def test_malformed_response_has_digest_without_body():
    from app.services.ai_manager_evidence import record_reply, receipts

    ledger = [{"stage": "allocate"}]
    token = receipts.set(ledger)
    try:
        record_reply("allocate", "{secret")
        assert len(ledger[0]["reply_sha256"]) == 64
        assert "secret" not in str(ledger)
    finally:
        receipts.reset(token)


def test_equity_history_uses_local_session_and_in_place_close_updates():
    import pandas as pd
    from app.services.ai_investment_audit import observation_dates
    from app.services.ai_investment_runtime import InvestmentMailbox

    bars = pd.DataFrame({"close": [10., 11.]}, index=pd.date_range("2026-12-22 16:00", periods=2))
    frame = {KEY: bars}
    box = InvestmentMailbox(1, 1, CFG)
    members = [dict(market="HKStock", key=KEY)]
    first = box._observe({KEY: 12}, [], 10000, frame, 1, members)
    assert first["features"][KEY]["date"] == "2026-12-24"
    with patch("app.services.market_schedule.latest_completed_session", return_value=NOW - timedelta(days=4)):
        assert observation_dates("HKStock", first["features"], NOW)["lagging"] == 0
    bars.iat[-1, 0] = 13
    second = box._observe({KEY: 12}, [], 10000, frame, 1, members)
    assert first["features"][KEY]["close"] == 11
    assert second["features"][KEY]["close"] == 13


def test_screen_with_targets_cannot_be_answered_again():
    from app.services import ai_manager

    with patch.object(ai_manager, "_ask", return_value=dict(research=[KEY], targets=[])) as ask:
        with pytest.raises(ValueError, match="ambiguous_action"):
            ai_manager._screen(1, CFG, "cycle", "screen", {}, None)
        ask.assert_called_once()



def test_blocked_target_has_a_reason_without_fabricating_an_order():
    from app.services.ai_investment_usage import review_payload
    from app.services.ai_manager import portfolio_plan

    resp = dict(targets=[dict(symbol=KEY, pct=5, reason="consider")], review_minutes=30, outlook="assess")
    facts = {KEY: dict(eligible=True, history={}, research={})}
    state = dict(weights={}, trigger="initial")
    plan = portfolio_plan(CFG, state, facts, resp, "consider")
    payload = review_payload("cycle", dict(requested_at=NOW, observation=state), plan, "ready")
    assert payload["targets"] == []
    assert payload["blocked"] == [[KEY, "insufficient_history"]]
    assert resp["targets"][0]["pct"] == 5
