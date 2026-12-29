"""Regression cases from shared paper accounts. All broker calls here are fake."""
import os
from contextlib import nullcontext
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import ai_manager as pm, ai_manager_research as research
from app.services.ai_investment_feedback import failure_category, needs_reassessment, outcomes, record_deferred
from app.services.ai_investment_memory import with_outcomes
from app.services.ai_investment_runtime import InvestmentMailbox
from app.services.openapi_brokers import forthright_authorization as auth
from app.services.strategy_runtime.health import _load_trade_gates
from app.services.strategy_runtime.price_freshness import align_position_quotes

A = "USStock:AAPL"
B = "USStock:MSFT"


def test_five_managers_share_daily_read_capacity_without_blocking_other_lanes():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    from app.services.ai_investment_runtime import manager_frame

    saturated, release, guard = Event(), Event(), Lock()
    active = peak = 0

    def load(market, symbol, timeframe):
        nonlocal active, peak
        if market == "HKStock" and timeframe == "1d":
            with guard:
                active += 1
                peak = max(peak, active)
                if active == 6:
                    saturated.set()
            try:
                assert release.wait(8)
            finally:
                with guard:
                    active -= 1
        return symbol

    with ThreadPoolExecutor(max_workers=40) as pool:
        tasks = [pool.submit(manager_frame, load, "HKStock", str(i), "1d") for i in range(40)]
        try:
            assert saturated.wait(4)
            assert manager_frame(load, "USStock", "AAPL", "1d") == "AAPL"
            assert manager_frame(load, "HKStock", "00700.HK", "1m") == "00700.HK"
        finally:
            release.set()
        assert [task.result() for task in tasks] == list(map(str, range(40)))
    assert peak == 6


def test_deferred_reconciliation_releases_claim_and_keeps_other_errors_visible(monkeypatch):
    import threading
    from app.services import pending_order_worker as orders
    from app.services.alpaca_trading.prepared import ReconciliationDeferred

    worker = object.__new__(orders.PendingOrderWorker)
    worker._stop_event = threading.Event()
    worker.lease_guard = None
    worker._fetch_alpaca_sent_orders = Mock(return_value=[dict(id=1), dict(id=2), dict(id=3)])
    worker._claim_alpaca_sent_order = lambda i: dict(id=i)
    worker._release_broker_read = Mock()
    worker._reconcile_broker_claim = Mock(side_effect=[ReconciliationDeferred(), ValueError(), None])
    log = Mock()
    monkeypatch.setattr(orders, "logger", log)
    worker._sync_alpaca_sent_orders()
    assert [call.args[0]["id"] for call in worker._release_broker_read.call_args_list] == [1, 2]
    assert worker._reconcile_broker_claim.call_count == 3
    assert log.warning.call_count == 1 and log.warning.call_args.args[-1] == "ValueError"


@pytest.mark.parametrize("n,seconds", [(1, 900), (2, 1800), (3, 3600), (4, 7200), (5, 14400), (8, 14400)])
def test_failed_review_cadence(n, seconds):
    row = dict(state="failed", decision={"failure_streak": n})
    assert pm.scheduled_review(dict(row, age=seconds-1)) is None
    assert pm.scheduled_review(dict(row, age=seconds)) == "retry"
    assert pm.scheduled_review(dict(row, state="consumed", age=900, review_minutes=15)) == "manager_review"


def test_portfolio_alarms_cover_unwatched_holdings_and_preserve_manager_levels():
    state = dict(prices={A: 100, B: 50}, weights={A: 51, B: 20}, sizes={A: 2, B: 1},
                 equity=1000, eligible=[A, B], features={A: {"vol": 1.8}}, close_only=[])
    plan = dict(review_minutes=1440, watch={B: 4})
    row = dict(observation=state, age=310, state="consumed", decision=plan)
    assert pm.holding_watch(plan, state) == {A: 1.8, B: 4}
    assert pm.holding_watch(dict(plan, price_levels={A: {"below": 95}}), state) == {B: 4}
    assert pm.review_event(row, dict(state, prices={A: 98})) == "price_move:" + A
    assert pm.review_event(row, dict(state, prices={A: 98}, close_only=[A])) is None
    assert pm.review_event(row, dict(state, news_event=[[A]])) == "market_event"
    assert pm.review_event(row, dict(state, execution_event=True)) == "order_update"
    assert pm.review_event(dict(row, age=80), dict(state, execution_event=True)) is None


def test_watch_only_new_material_headlines(monkeypatch):
    from app.tasks.ai_investment import refresh_headlines
    from app.utils.cache import CacheManager

    cache = {}
    monkeypatch.setattr(CacheManager, "get", lambda self, key: cache.get(key))
    monkeypatch.setattr(CacheManager, "set", lambda self, key, items, ttl: cache.update({key: items}))
    queue = Mock(side_effect=lambda args, **kw: refresh_headlines.run(*args))
    monkeypatch.setattr(refresh_headlines, "apply_async", queue)
    today = datetime.now(timezone.utc).date().isoformat()
    sample = [[A, today, "news", "Earnings guidance revised"], [A, today, "filing", "Report"],
              [A, today, "news", "Routine trading"], [B, today, "filing", "Unrelated issuer"],
              [A, "2020-01-01", "filing", "Old news"]]
    monkeypatch.setattr(research, "overview", lambda *_: dict(recent_sample=sample))
    assert research.monitored_headlines("USStock", {A}) == sample[:2]
    box = InvestmentMailbox(12, 7, dict(market="USStock", frequency="adaptive"))
    box.watch = {A}
    box._check_headlines(1, {"weights": {}})
    assert box.headlines is None and queue.call_args.kwargs["queue"] == "maintenance"
    assert all(k.startswith("investment:headlines:12:7:") for k in cache)
    sample[0] = [A, today, "news", "Merger announced"]
    box._check_headlines(40, {"weights": {}})
    assert box.headlines and box.headlines == box.headline_baseline and queue.call_count == 1
    box._check_headlines(302, {"weights": {}})
    state = {"weights": {}}
    box._check_headlines(333, state)
    assert state["headlines"][0][-1] == "Merger announced" and queue.call_count == 2
    assert box.headlines != box.headline_baseline
    monkeypatch.setattr(refresh_headlines, "apply_async", Mock(side_effect=ConnectionError))
    box._check_headlines(605, {"weights": {}})
    assert box.headline_request is None


def test_only_owned_broker_runs_show_auth_block_and_read_once(monkeypatch):
    check = Mock(return_value="brokerAccounts.forthright.secondAuthRequired")
    monkeypatch.setattr(auth, "authorization_block_reason", check)
    ctx = dict(user_id=12, credential_id=4, exchange_id="forthright")
    snapshots = {i: dict(_execution_mode=mode, _ownership_context=ctx) for i, mode in enumerate(
        ["live", "live", "signal"])}
    _load_trade_gates(snapshots)
    assert snapshots[0]["trade_block"] == snapshots[1]["trade_block"] == check.return_value
    assert "trade_block" not in snapshots[2]
    check.assert_called_once_with(user_id=12, credential_id=4)


def test_unverified_account_stops_billable_poll_not_risk(monkeypatch):
    from app.services import market_schedule
    from app.services import ai_investment_runtime as runtime

    monkeypatch.setattr(market_schedule, "equity_order_session_error", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "append_strategy_log", Mock())
    monkeypatch.setattr(auth, "authorization_block_reason", lambda **kw: "needs_sms")
    box = InvestmentMailbox(12, 7, dict(market="HKStock", frequency="adaptive"))
    box.trade_account = 1, 3
    tick = SimpleNamespace(active_prices={A: 10}, price_clock=1., execution_session_open=True,
                           equity_stop_reason="", protected=False, pending_count=0,
                           positions_prices_fresh=True, risk_timestamp=None)

    def run(fn, *args):
        yield from ()
        return fn(*args)

    lane = SimpleNamespace(run=run, invalidated=False)
    box.poll = Mock()
    for clock in (1, 31, 62):
        tick.price_clock = clock
        list(box.poll_tick(tick, lane, [], Mock(), {}, "live"))
    box.poll.assert_not_called()
    runtime.append_strategy_log.assert_called_once()


def test_feedback_separates_levels_and_marks_from_realized_fills():
    plan = dict(holdings_pct={A: 12}, reference_prices={A: 10, B: 20},
                levels={A: {"above": 11}, B: {"below": 19}})
    state = dict(close_only=[B], prices={A: 11.5, B: 18}, weights={})
    checked = with_outcomes({"accepted_plans_not_fills": [plan]}, state)["accepted_plans_not_fills"][0]
    assert checked["levels_met_now"] == [[A, "above"]]
    assert checked["held_pct_now"] == {A: 0}
    assert checked["quote_change_pct_not_pnl"] == {A: 15}
    assert "realized" not in checked


def test_no_invalid_percent_reuse_and_no_leak_of_model_text():
    from app.services.ai_investment_audit import proposal
    invalid = {"targets": [dict(symbol=A, pct="18%", internal="private output")]}
    result = pm.repair_hint("invalid_target_pct", {"targets": [
        dict(symbol=A, pct="18%", reason="private output"), dict(symbol="ZZ", pct=10)]}, {A: {}, B: {}})
    assert result == dict(reason="invalid_target_pct", invalid_pct_for=[A], missing_symbols=[B])
    receipt = proposal(invalid)
    assert receipt["targets"][0][1] == "18%" and "private output" not in str(receipt)
    assert failure_category("brokerAccounts.forthright.secondAuthRequired") == "authorization"


def test_repeated_early_ticks_keep_mature_price_only():
    old = {}
    for i, delta in enumerate([-1, .8, .9, 1.0]):
        prices = {A: 10 + i}
        quotes = {A: dict(last=10+i, source="forthright", quote_time=1700000000 + delta)}
        align_position_quotes(prices, quotes, old, 1700000000.0, max_age=10)
        assert prices[A] == 10 and quotes[A]["quote_time"] == 1699999999
    assert len(old[A]) <= 4


def test_budget_counts_all_stages_for_same_owner(monkeypatch):
    from app.services.ai_token_pricing import MeteringError

    conn = Mock()
    cursor = conn.cursor.return_value
    cursor.fetchone.side_effect = [dict(used=21), dict(used=100)]
    monkeypatch.setattr("app.services.ai_token_catalog.runtime_catalog", lambda: {"run_budget": 100})
    monkeypatch.setattr("app.utils.db_postgres.get_pg_connection", lambda: nullcontext(conn))
    assert pm._remaining_budget(8, "ai-invest-123-cycle") == 79
    assert cursor.execute.call_args.args[1] == (8, "ai-invest-123-cycle-")
    with pytest.raises(MeteringError):
        pm._remaining_budget(8, "ai-invest-123-cycle")


def test_hk_rejection_links_exact_order_and_filters_private_errors(monkeypatch):
    from app.services import ai_investment_feedback as feedback
    events, logs = [], []
    monkeypatch.setattr(feedback, "append_runtime_event", lambda **kw: events.append(kw))
    monkeypatch.setattr(feedback, "append_strategy_log", lambda *args: logs.append(args))
    ref = "ai-" + "e" * 32 + "-0"
    feedback.rejection(1, 11, ref, "HKStock:00175.HK", "lotChanged")
    feedback.rejection(1, 11, ref, "HKStock:00175.HK", "private description")
    feedback.rejection(1, 11, "not-ai", "HKStock:00175.HK", "budget")
    assert [x["payload"]["reason"] for x in events] == ["lotChanged", "localCheck"]
    assert events[0]["payload"]["ref"] == ref and "#eeeeeeee" in logs[0][2]
    assert "private" not in str((events, logs))


def test_pg_feedback_scope_and_429_deferral(monkeypatch):
    if not os.getenv("TEST_AI_USAGE_DSN"):
        pytest.skip("Requires isolated PostgreSQL")
    import psycopg2
    from psycopg2.extras import RealDictCursor
    from app.services import pending_order_worker as worker

    db = psycopg2.connect(os.environ["TEST_AI_USAGE_DSN"], cursor_factory=RealDictCursor)
    monkeypatch.setattr(worker, "get_db_connection", lambda: nullcontext(db))
    try:
        cur = db.cursor()
        cur.execute("""
            SET search_path TO pg_temp;
            CREATE TEMP TABLE strategy_runs(id int,strategy_id int,user_id int);
            CREATE TEMP TABLE strategy_order_intents(id int,strategy_run_id int,strategy_id int,
                client_order_id text,symbol text,status text);
            CREATE TEMP TABLE pending_orders(id int,strategy_run_id int,strategy_id int,user_id int,
                order_intent_id int,status text,last_error text,filled numeric,avg_price numeric,
                created_at timestamp,updated_at timestamp,executed_at timestamp,attempts int DEFAULT 1,
                max_attempts int DEFAULT 3,exchange_id text DEFAULT 'forthright',execution_mode text DEFAULT 'live',
                sent_at timestamp,exchange_order_id text,dispatch_note text);
            CREATE TEMP TABLE qd_strategy_logs(id serial, strategy_id int, message text, timestamp timestamp);
            CREATE TEMP TABLE strategy_runtime_events(strategy_run_id int,strategy_id int,event_type text,
                payload_json jsonb,severity text,message text,created_at timestamp);
            CREATE TEMP TABLE strategy_runtime_state(strategy_run_id int,strategy_id int,state_key text,
                state_json jsonb);
            INSERT INTO strategy_runtime_state VALUES(11,1,'strategy_v2_session',
                jsonb_build_object('orderStatuses',jsonb_build_object('ai-'||repeat('b',32)||'-0',
                jsonb_build_object('status','rejected'))));
            INSERT INTO strategy_runtime_events VALUES(11,1,'ai_investment_review',
                jsonb_build_object('state','ready','cycle',repeat('b',32),'targets',NULL));
            INSERT INTO strategy_runtime_events VALUES(11,1,'ai_investment_review',
                jsonb_build_object('state','ready','cycle',repeat('b',32),
                    'targets',jsonb_build_array(jsonb_build_array('USStock:ABC',25))));
            INSERT INTO strategy_runs VALUES(11,1,5),(22,2,5),(33,3,6);
            INSERT INTO strategy_order_intents SELECT id,id,strategy_id,'ai-'||repeat('a',32)||'-0',
                CASE WHEN id=11 THEN 'AAPL' ELSE 'OTHER' END,'rejected' FROM strategy_runs;
            INSERT INTO pending_orders(id,strategy_run_id,strategy_id,user_id,order_intent_id,status,
                last_error,created_at) VALUES(1,11,1,5,11,'failed','429 hidden',now()),
                (2,11,1,5,NULL,'processing','',now()),(3,11,1,5,NULL,'processing','',now());
            UPDATE pending_orders SET dispatch_note='submission_prepared' WHERE id=3;
            INSERT INTO strategy_runtime_events VALUES(11,1,'ai_order_rejected',
                jsonb_build_object('cycle',repeat('a',32),'symbol','MSFT','reason','authorization'));
        """)
        cycle = 'a' * 32
        feedback = outcomes(cur, 5, 1, [cycle])[cycle]
        assert {r["reason"] for r in feedback} == {"rateLimit", "authorization"}
        assert "OTHER" not in str(feedback) and "hidden" not in str(feedback)
        assert not outcomes(cur, 6, 1, [cycle])
        assert outcomes(cur, 5, 1, ['b'*32])['b'*32][0]["reason"] == "localCheck"
        assert needs_reassessment(cur, 1, 11, cycle)
        assert not needs_reassessment(cur, 1, 11, 'b' * 32)
        with db.cursor() as tx:
            tx.execute("SAVEPOINT review")
            record_deferred(tx, 1, 11, cycle, [(A, "no_live_quote"), (B, "below_board_lot"),
                                                ("USStock:IBM", "insufficient_cash"), ("BAD", "private")])
            receipt = outcomes(tx, 5, 1, [cycle])[cycle]
            assert len(receipt) == 3
            assert receipt[-1] == dict(symbol="USStock:IBM", status="deferred", reason="insufficient_cash",
                                       price=0., filled=0.)
            assert not outcomes(tx, 6, 1, [cycle])
            tx.execute("ROLLBACK TO SAVEPOINT review")
            assert len(outcomes(tx, 5, 1, [cycle])[cycle]) == 2
        cur.execute("""
            INSERT INTO strategy_runtime_events VALUES (11,1,'ai_investment_review',
                jsonb_build_object('state','ready','cycle',repeat('c',32),'at','2026-01-01T08:00:00+08:00',
                  'targets','[["USStock:IBM",25],["USStock:ABC",10],["USStock:X",20]]'::jsonb));
            INSERT INTO qd_strategy_logs(strategy_id,message,timestamp) VALUES
              (1,'AI targets deferred: USStock:IBM=no_live_quote, USStock:ABC=below_board_lot, USStock:X=private',
               '2026-01-01 00:00:20'),
              (2,'AI targets deferred: USStock:IBM=insufficient_cash','2026-01-01 00:00:20'),
              (1,'AI targets deferred: USStock:X=direction_changed','2026-01-01 00:05:00');
        """)
        assert not outcomes(cur, 5, 1, ['c' * 32])
        history = outcomes(cur, 5, 1, ['c' * 32], legacy_cycles=['c' * 32])['c' * 32]
        assert {r["reason"] for r in history} == {"no_live_quote", "below_board_lot"}
        assert all(r["status"] == "deferred" and not r["filled"] for r in history)
        cur.execute("""INSERT INTO strategy_runtime_events SELECT 11,1,'ai_investment_review',
                    payload_json || jsonb_build_object('cycle',repeat('d',32))
                    FROM strategy_runtime_events WHERE payload_json->>'cycle'=repeat('c',32)""")
        assert not outcomes(cur, 5, 1, ['c' * 32], legacy_cycles=['c' * 32])
        cur.execute("""
            INSERT INTO strategy_runtime_events
              SELECT 11,1,'ai_investment_review',jsonb_build_object('state','ready','cycle',repeat(c,32),
                'at',t,'targets','[["HKStock:00175.HK",29.32]]'::jsonb)
              FROM (VALUES ('e','2026-12-23T11:46:57+08:00'), ('f','2026-12-24T11:47:21+08:00')) AS v(c,t);
            UPDATE strategy_runtime_state SET state_json=jsonb_build_object('orderStatuses',
               jsonb_build_object('ai-'||repeat('e',32)||'-0',jsonb_build_object('status','rejected'),
                                  'ai-'||repeat('f',32)||'-0',jsonb_build_object('status','rejected')));
            INSERT INTO qd_strategy_logs(strategy_id,message,timestamp) VALUES
              (1,'brokerAccounts.forthright.belowBoardLot:symbol=00175.HK, quantity=997.28','2026-12-23 03:50:26'),
              (2,'brokerAccounts.forthright.belowBoardLot:symbol=00175.HK, quantity=997.28','2026-12-24 03:49:25');
        """)
        legacy = ['e' * 32, 'f' * 32]
        results = outcomes(cur, 5, 1, legacy, legacy_cycles=legacy)
        assert [results[k][0]["reason"] for k in legacy] == ["lotSize", "localCheck"]
        assert all(len(results[k]) == 1 and results[k][0]["status"] == "notSubmitted" for k in legacy)
        assert not outcomes(cur, 6, 1, legacy, legacy_cycles=legacy)
        cur.execute("""
            UPDATE strategy_runtime_state SET state_json=jsonb_set(state_json,
               ARRAY['orderStatuses','ai-'||repeat('f',32)||'-0','rejection_reason'],'"inflight"');
            INSERT INTO strategy_order_intents VALUES(44,11,1,'ai-'||repeat('e',32)||'-0','00175.HK','created');
            INSERT INTO strategy_runtime_events VALUES(11,1,'ai_order_rejected',
                jsonb_build_object('cycle',repeat('e',32),'symbol','HKStock:00175.HK',
                                   'ref','ai-'||repeat('e',32)||'-0','reason','queueUnavailable'));
        """)
        evidence = outcomes(cur, 5, 1, legacy)
        assert [evidence[k][0]["reason"] for k in legacy] == ["queueUnavailable", "inflight"]
        assert all(len(evidence[k]) == 1 for k in legacy)
        cur.execute("""INSERT INTO pending_orders(id,strategy_run_id,strategy_id,user_id,order_intent_id,
                    status,filled,avg_price) VALUES(44,11,1,5,44,'filled',1000,14.70)""")
        assert outcomes(cur, 5, 1, legacy)[legacy[0]] == [
            dict(symbol="00175.HK", status="filled", reason=None, filled=1000., price=14.70)]
        defer = worker.PendingOrderWorker._defer_throttled_connection
        assert defer(None, 2, 1)
        assert not defer(None, 2, 1) and not defer(None, 3, 1)
    finally:
        db.close()
