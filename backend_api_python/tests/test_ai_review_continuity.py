import json
import os
from contextlib import closing, nullcontext
from unittest.mock import Mock

import pandas as pd
import pytest

from app.services import ai_investment_risk as risk, ai_investment_runtime as runtime, ai_manager as pm

A, B = "USStock:AAPL", "USStock:MSFT"
NOW = pd.Timestamp("2026-11-25T15:00:00Z")


def failed(cause="invalid_plan", age=600):
    state = dict(prices={A: 100, B: 100}, weights={A: 10}, sizes={A: 1}, equity=1000,
                 eligible=[A, B], close_only=[], previous={"watch": {B: 5}, "price_levels": {A: {"below": 95}}})
    return dict(state="failed", observation=state, age=age, decision=dict(failure=cause, failure_streak=5))


def test_failed_review_wakes_only_on_new_event(monkeypatch):
    row = failed()
    state = row["observation"]
    moved = dict(state, prices={A: 94, B: 100})
    assert pm.review_event(row, moved) == "price_move:" + A
    assert pm.review_event(dict(row, age=299), moved) is None
    assert pm.review_event(dict(row, observation=moved), moved) is None
    assert pm.review_event(row, dict(moved, close_only=[A])) is None
    assert pm.review_event(row, dict(state, news_event=[[B]])) == "market_event"
    assert pm.review_event(row, dict(state, sizes={})) == "positions_changed"
    assert pm.review_event(dict(row, age=14400), state) == "retry"
    for status in ("queued", "thinking", "ready", "discarded"):
        assert pm.review_event(dict(row, state=status), moved) is None
    db = Mock()
    db.cursor().fetchone.return_value = dict(state="failed", age=500, watch=None,
                                             prior=state["previous"], **row["decision"])
    monkeypatch.setattr(runtime, "get_pg_transaction", lambda: nullcontext(db))
    box = runtime.InvestmentMailbox(1, 11, dict(frequency="adaptive", market="USStock"))
    assert box._quote_keys() == {A, B}
    db.cursor().fetchone.return_value["failure"] = "insufficient_credits"
    assert not box._quote_keys()


def test_repeated_invalid_plans_and_throttling_cannot_bypass_cooldown():
    row = failed()
    row["decision"].update(failure_streak=2, invalid_streak=2)
    event = dict(row["observation"], prices={A: 91, B: 104}, news_event=[B])
    assert not pm.review_event(row, event)
    assert pm.review_event(dict(row, age=1800), event) == "retry"
    assert not pm.review_event(failed("LLMAPIError_429"), event)


def test_percent_alarm_survives_cumulative_move_without_repeating():
    row = failed()
    state = row["observation"]
    state.update(alert_prices={B: 100}, prices={A: 100, B: 103})
    moved = dict(state, prices={A: 100, B: 106})
    assert pm.review_event(row, moved) == "price_move:" + B
    assert pm.review_event(dict(row, observation=moved), moved) is None


@pytest.mark.parametrize("cause", ["insufficient_credits", "meter_budget_exceeded", "meter_input_limit",
                                   "authorization_required", "LLMAPIError_401", "LLMAPIError_403"])
def test_price_cannot_override_billing_or_permission(cause):
    row = failed(cause)
    assert not pm.review_event(row, dict(row["observation"], prices={A: 90}, news_event=[B]))


def held(a=100, b=100):
    return [dict(symbol=s, size=5, current_price=p, entry_price=100, side="long")
            for s, p in [(A, a), (B, b)]]


def guard():
    return risk.ManagedRisk(1, dict(drawdown=10, market="USStock", profit=10), 1000, {})


def prime(rule, age=0):
    session = Mock()
    session.evaluate_equity_risk.return_value = ([], [], "")
    quotes = {s: {"quote_time": NOW.timestamp() - age, "last": p} for s, p in [(A, 100), (B, 90)]}
    rule.evaluate(session, NOW, 950, held(b=90), quotes=quotes)
    return session


def test_partial_mark_triggers_drawdown_and_exits_only_current_legs(monkeypatch):
    monkeypatch.setattr(risk, "pending_symbols", lambda *_: set())
    rule = guard()
    session = prime(rule)
    stamp = NOW + pd.Timedelta(seconds=30)
    intents, _, reason = rule.evaluate(session, stamp, 950, held(90, 0), quotes={})
    assert reason == "ai_max_drawdown" and [o.symbol for o in intents] == [A]
    assert rule.peak == 1000 and session.evaluate_equity_risk.call_count == 1
    assert not rule.evaluate(session, stamp, 950, held(90, 0), quotes={})[0]
    rule.retry_at = 0
    assert [o.symbol for o in rule.evaluate(session, stamp, 950, held(0, 90), quotes={})[0]] == [B]


@pytest.mark.parametrize("problem", ["cold", "age", "size", "cost", "wrong_price", "future", "profit", "pending"])
def test_partial_valuation_is_never_used_as_an_order_price(monkeypatch, problem):
    rule = guard()
    session = prime(rule, {"age": 31, "future": -50}.get(problem, 0))
    legs = held(80, 0)
    if problem == "cold":
        rule = guard()
    elif problem == "size":
        legs[1]["size"] += 1
    elif problem == "cost":
        legs[1]["entry_price"] += 1
    elif problem == "wrong_price":
        rule.marks[B][2]["last"] = 20
    monkeypatch.setattr(risk, "pending_symbols", lambda *_: {"AAPL"})
    equity = 1200 if problem == "profit" else 900
    intents, _, reason = rule.evaluate(session, NOW + pd.Timedelta(seconds=30), equity, legs, quotes={})
    assert not intents and rule.peak == 1000
    assert bool(reason) == (problem == "pending")
    assert session.evaluate_equity_risk.call_count == 1


@pytest.fixture
def mailbox_db(monkeypatch):
    if not os.getenv("TEST_AI_USAGE_DSN"):
        pytest.skip("Requires isolated PostgreSQL")
    import psycopg2
    from psycopg2.extras import RealDictCursor

    with closing(psycopg2.connect(os.environ["TEST_AI_USAGE_DSN"], cursor_factory=RealDictCursor)) as db:
        cur = db.cursor()
        cur.execute("""
            SET search_path TO pg_temp;
            CREATE TEMP TABLE qd_strategies_trading(id int, user_id int, trading_config jsonb, status text,
                desired_runtime_epoch int);
            CREATE TEMP TABLE strategy_runs(id int, strategy_id int, user_id int, runtime_epoch int, runtime_status text);
            CREATE TEMP TABLE qd_ai_investment_cycles(strategy_id int primary key, run_id int, cycle_id text,
                requested_at timestamptz default now(), state text, observation jsonb, decision jsonb);
            CREATE TEMP TABLE qd_strategy_logs(strategy_id int, timestamp timestamp, message text);
            CREATE TEMP TABLE strategy_runtime_events(strategy_run_id int, strategy_id int, event_type text,
                payload_json jsonb, severity text, message text, created_at timestamp);
            CREATE TEMP TABLE strategy_runtime_state(strategy_run_id int, strategy_id int, state_key text,
                state_json jsonb, version int default 0, updated_at timestamp,
                unique(strategy_run_id, strategy_id, state_key));
            CREATE TEMP TABLE strategy_order_intents(id int, strategy_run_id int, strategy_id int,
                client_order_id text, symbol text, status text);
            CREATE TEMP TABLE pending_orders(id serial primary key, strategy_run_id int, strategy_id int, user_id int,
                order_intent_id int, status text, last_error text, filled numeric, avg_price numeric,
                created_at timestamp, updated_at timestamp, executed_at timestamp);
            INSERT INTO qd_strategies_trading VALUES (1,3,'{"ai_investment":{}}','running',4);
            INSERT INTO strategy_runs VALUES (9,1,3,4,'running');
        """)
        monkeypatch.setattr(runtime, "get_pg_transaction", lambda: nullcontext(db))
        monkeypatch.setattr(runtime, "append_strategy_log", Mock())
        yield cur


def test_pg_rotation_waits_for_settlement_and_rechecks_authorization(mailbox_db):
    cur = mailbox_db
    box = runtime.InvestmentMailbox(1, 9, dict(frequency="adaptive", market="USStock", drawdown=10, cap=100))
    box.scanned = True
    obs = dict(failed()["observation"], sizes={A: 8}, weights={A: 80}, trigger="initial")
    plan = dict(targets=[dict(symbol=A, pct=0), dict(symbol=B, pct=80)], action="rebalance",
                outlook="rotate", review_minutes=60)
    cur.execute("""INSERT INTO qd_ai_investment_cycles VALUES
                (1,9,repeat('b',32),now()-interval '10 seconds','ready',%s,%s)""",
                (json.dumps(obs), json.dumps(plan)))
    assert box._exchange(obs) == [dict(symbol=A, pct=0, ref="ai-" + "b"*32 + "-0")]
    cur.execute("SELECT payload_json FROM strategy_runtime_events WHERE event_type='ai_order_deferred'")
    deferred = cur.fetchone()["payload_json"]
    assert (deferred["symbol"], deferred["reason"]) == (B, "insufficient_cash")
    assert not box._exchange(obs)
    flat = dict(obs, sizes={}, weights={})
    cur.execute("""INSERT INTO pending_orders(strategy_run_id, strategy_id, user_id, order_intent_id, status)
                   VALUES (9,1,3,1,'partial')""")
    assert not box._exchange(flat)
    cur.execute("SELECT state FROM qd_ai_investment_cycles")
    assert cur.fetchone()["state"] == "consumed"
    cur.execute("UPDATE pending_orders SET status='filled'")
    assert not box._exchange(flat)
    cur.execute("SELECT * FROM qd_ai_investment_cycles")
    fresh = cur.fetchone()
    assert fresh["state"] == "queued" and fresh["observation"]["trigger"] == "positions_changed"
    plan["targets"] = plan["targets"][1:]
    cur.execute("UPDATE qd_ai_investment_cycles SET state='ready',decision=%s", (json.dumps(plan),))
    box.verified_at = fresh["requested_at"] + pd.Timedelta(seconds=1)
    assert box._quote_keys() is None and not box._exchange(flat)
    cur.execute("SELECT * FROM qd_ai_investment_cycles")
    restored = cur.fetchone()
    assert restored["cycle_id"] != fresh["cycle_id"] and restored["state"] == "queued"
    box.verified_at = restored["requested_at"] - pd.Timedelta(seconds=1)
    cur.execute("UPDATE qd_ai_investment_cycles SET state='ready',decision=%s", (json.dumps(plan),))
    assert box._exchange(flat) == [dict(symbol=B, pct=80, ref="ai-" + restored["cycle_id"] + "-0")]
    assert not box._exchange(flat)


def test_pg_orders_settle_then_single_position_review_and_no_duplicate(mailbox_db, monkeypatch):
    cur = mailbox_db
    box = runtime.InvestmentMailbox(1, 9, dict(frequency="adaptive", market="USStock", drawdown=12, cap=100))
    box.scanned = True
    monkeypatch.setattr(runtime, "run_after_commit", Mock())
    obs = dict(prices={A: 100}, weights={}, sizes={}, equity=10000, eligible=[A], close_only=[])
    plan = dict(review_minutes=1440, targets=[dict(symbol=A, pct=9)], watch={A: 2},
                research_limits=[[A, "guidance", "unavailable", 1900000000]])
    cur.execute("""INSERT INTO qd_ai_investment_cycles
        VALUES (1,9,repeat('a',32),now()-interval '5 minutes','consumed',%s,%s)""",
                (json.dumps(obs), json.dumps(plan)))
    cur.execute("INSERT INTO pending_orders(strategy_id, status) VALUES (1, 'submitted')")
    now = dict(obs, sizes={A: 9}, weights={A: 9})
    assert not box._exchange(dict(now))
    runtime.run_after_commit.assert_not_called()
    cur.execute("UPDATE pending_orders SET status='filled'")
    assert not box._exchange(dict(now))
    assert not box._exchange(dict(now))
    runtime.run_after_commit.assert_called_once()
    cur.execute("SELECT * FROM qd_ai_investment_cycles")
    row = cur.fetchone()
    assert row["state"] == "queued"
    assert row["observation"]["trigger"] == "positions_changed"
    assert row["observation"]["research_limits"] == plan["research_limits"]
    assert row["observation"]["sizes"] == {A: 9}


def test_pg_timed_test_refreshes_quotes_before_normal_review(mailbox_db):
    plan = dict(review_minutes=480, test_due_seconds=3600, targets=[], watch={}, price_levels={})
    mailbox_db.execute("""INSERT INTO qd_ai_investment_cycles
        VALUES (1,9,repeat('a',32),now()-interval '65 minutes','consumed','{}',%s)""", (json.dumps(plan),))
    box = runtime.InvestmentMailbox(1, 9, dict(frequency="adaptive", market="USStock", drawdown=10, cap=100))
    assert box._quote_keys() is None
    mailbox_db.execute("UPDATE qd_ai_investment_cycles SET requested_at=now()-interval '55 minutes'")
    assert box._quote_keys() == set()


@pytest.mark.parametrize("missing", [A, B])
def test_pg_failed_wake_then_partial_plan_is_consumed_once(mailbox_db, missing):
    from app.services.ai_investment_usage import _decisions, review_payload

    with nullcontext(mailbox_db) as cur:
        row = failed()
        cur.execute("""INSERT INTO qd_ai_investment_cycles
                    VALUES (1,9,repeat('a',32),now()-interval '10 minutes','failed',%s,%s)""",
                    (json.dumps(row["observation"]), json.dumps(row["decision"])))
        box = runtime.InvestmentMailbox(1, 9, dict(frequency="adaptive", market="USStock", drawdown=10, cap=100))
        assert box._quote_keys() == {A, B}
        changed = dict(row["observation"], prices={A: 94, B: 100})
        assert box._exchange(changed) == [] and box.refresh_universe
        assert box._quote_keys() is None
        box.scanned = True
        assert box._exchange(changed) == []
        cur.execute("SELECT * FROM qd_ai_investment_cycles")
        queued = cur.fetchone()
        assert queued["state"] == "queued" and queued["observation"]["trigger"] == "price_move:" + A
        plan = dict(targets=[dict(symbol=A, pct=20), dict(symbol=B, pct=25)], action="rebalance",
                    outlook="sample", review_minutes=60, watch={}, price_levels={})
        receipt = review_payload(queued["cycle_id"], queued, plan, "ready")
        cur.execute("UPDATE qd_ai_investment_cycles SET decision=%s, state='ready'", (json.dumps(plan),))
        cur.execute("INSERT INTO strategy_runtime_events VALUES (9,1,'ai_investment_review',%s)",
                    (json.dumps(receipt),))
        snapshot = dict(changed, close_only=[missing])
        result = box._exchange(snapshot)
        assert [t["symbol"] for t in result] == [s for s in (A, B) if s != missing]
        assert result[0]["ref"].endswith("-1" if missing == A else "-0")
        assert not box._exchange(snapshot)
        assert _decisions(cur, 4, 1, 1) is None
        history = _decisions(cur, 3, 1, 1)["items"]
        assert len(history) == 1 and len(history[0]["targets"]) == 2
        assert history[0]["execution"] == [dict(symbol=missing, status="deferred", reason="no_live_quote",
                                                filled=0., price=0.)]
        cur.execute("SELECT state_json->'plans' AS plans FROM strategy_runtime_state")
        assert cur.fetchone()["plans"][0]["deferred"] == [[missing, "no_live_quote"]]
