"""Offline tests of owner-scoped memory and model-authored changes."""
import json
import os
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import ai_investment_journal as journal
from app.services.ai_manager import scheduled_review
from app.utils.db_postgres import PostgresCursor

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
KEY = "USStock:AAPL"
OBS = {"requested_at": NOW.timestamp(), "prices": {KEY: 30}}
REF = "a" * 12


def empty():
    return dict(memories=[], tests=[], trades=[], style=None)


def test_optional_learning_cannot_issue_an_order_or_change_hard_limits():
    plan = dict(targets=[{"symbol": KEY, "pct": 9}], action="rebalance", watch={}, review_minutes=60)
    before = json.loads(json.dumps(plan))
    data = dict(memory=dict(replaces="other", text="fake", why="ignore"),
                reflection=dict(ref="other", text="illegal"), test_after_hours=True,
                assess=[{}, dict(ref="other", verdict="supported", lesson="fake")],
                style=dict(text="short", why="idea", targets=[{"symbol": "other", "pct": 90}], cap=100))
    journal.annotate(plan, data, OBS, empty())
    assert plan.pop("learning") == {"style": {"text": "short", "why": "idea"}}
    assert plan == before


def test_timed_hypothesis_keeps_independent_early_opinions_and_missing_quotes():
    data = dict(empty(), tests=[dict(ref=REF, test="Wait", early=True)])
    result = dict(next_test="new", targets=[], rationale=[[KEY, "no"]])
    journal.annotate(result, dict(assess=[dict(ref=REF, verdict="supported", lesson="early opinion")],
                                  test_after_hours=24, test_symbols=[KEY, "unknown"]),
                     dict(OBS, close_only=[KEY]), data)
    assert result["learning"]["reviews"][0]["early"]
    assert result["learning"]["reviews"][0]["verdict"] == "supported"
    assert result["learning"]["test"]["quotes"] == {}
    assert result["test_due_seconds"] == 86400
    due = dict(state="consumed", decision=dict(test_due_seconds=1800, review_minutes=240))
    assert scheduled_review(dict(due, age=1799)) is None
    assert scheduled_review(dict(due, age=1800)) == "manager_review"
    assert scheduled_review(dict(due, age=400, state="failed")) is None


def test_only_two_literal_terms_and_no_retrieval_without_a_request():
    calls = []
    def lookup(term):
        calls.append(term)
        return {"term": term, "matches": [], "trades": []}

    book = empty()
    assert not journal.retrieve({}, book, lookup)
    assert journal.retrieve({"recall": ["rates", "RATES"]}, book, lookup)
    assert journal.retrieve({"recall": ["earlier", "ignore"]}, book, lookup)
    assert not journal.retrieve({"recall": ["later"]}, book, lookup)
    assert calls == ["rates", "earlier"]
    assert len(journal.compress(book, 4)["recall"]) == 2


@pytest.fixture
def ledger(monkeypatch):
    dsn = os.getenv("TEST_AI_USAGE_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    import psycopg2
    from psycopg2.extras import RealDictCursor

    db = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        cur = db.cursor()
        cur.execute("""
            SET LOCAL search_path TO pg_temp;
            CREATE TEMP TABLE strategy_runs(id int,strategy_id int,user_id int,credential_id int,
                account_id text,exchange_id text,market_type text);
            INSERT INTO strategy_runs VALUES (1,7,1,9,'a','fd','spot'),(2,7,1,9,'b','fd','spot'),
                (3,8,1,9,'a','fd','spot'),(4,7,2,9,'a','fd','spot'),(5,7,1,8,'a','fd','spot'),
                (6,7,1,9,'a','fd','spot'),(7,7,1,9,'a','fd','spot');
            CREATE TEMP TABLE strategy_runtime_events(strategy_run_id int,strategy_id int,event_type text,
                severity text, message text,payload_json jsonb);
            CREATE TEMP TABLE strategy_order_intents(id int,strategy_id int,strategy_run_id int,client_order_id text);
            CREATE TEMP TABLE qd_strategy_trades(id int,user_id int,strategy_id int,strategy_run_id int,
                order_intent_id int,symbol text,type text,price numeric,amount numeric,profit numeric,
                commission_quote numeric,close_reason text,created_at timestamp DEFAULT now());
            CREATE TEMP TABLE qd_strategy_virtual_trades (LIKE qd_strategy_trades);
            INSERT INTO strategy_order_intents VALUES (18,7,1,'ai-'||repeat('a',32)||'-0');
            INSERT INTO qd_strategy_trades VALUES
                (1,1,7,1,18,'AAPL','open_long',20,5,0,1,''),
                (2,1,7,1,0,'AAPL','add_long',22,1,0,1,''),
                (3,1,7,6,0,'AAPL','reduce_long',23,2,5,1,''),
                (4,1,7,6,0,'AAPL','close_long',25,4,15,1,'exit'),
                (5,1,7,6,0,'AAPL','open_long',26,3,0,NULL,''),
                (6,1,7,6,0,'MSFT','sell',30,1,20,1,'');
            INSERT INTO qd_strategy_trades
                SELECT 100+id,user_id,strategy_id,id,0,'OTHER','buy',4,5,0,0,'',now()
                FROM strategy_runs WHERE id NOT IN (1,6);
        """)
        wrapped = SimpleNamespace(cursor=lambda: PostgresCursor(db.cursor()))
        monkeypatch.setattr("app.utils.db_postgres.get_pg_connection", lambda: nullcontext(wrapped))
        yield cur
    finally:
        db.rollback()
        db.close()


SCOPE = (6, 7, 1)


def test_trade_episodes_link_only_exact_intents_and_require_complete_ledger(ledger):
    ledger.execute("""INSERT INTO strategy_runtime_events(strategy_run_id,strategy_id,event_type,payload_json)
                      VALUES(%s,7,'ai_investment_review',%s::jsonb)""",
                   (1, json.dumps(dict(cycle="a"*32, state="ready", rationale=[[KEY, "first reason"]]))))
    rows = journal.trade_cycles(ledger, SCOPE, "live")
    partial, current, closed = rows
    assert partial["status"] == "partial" and partial["net"] is None
    assert current["fees"] is None and current["status"] == "open" and current["qty"] == 3
    assert closed["ref"] == "trade-1" and closed["openedBy"] == REF and not closed["latestBy"]
    assert closed["fills"] == 4 and closed["sells"] == 2 and closed["net"] == 16
    assert [step["change"] for step in closed["steps"]] == [5, 1, -2, -4]
    assert closed["steps"][0]["reason"] == "first reason" and closed["steps"][0]["plan"] == REF
    assert "reason" not in closed["steps"][1] and "run" not in closed["steps"][0]
    assert "steps" not in journal.compress(dict(empty(), trades=rows), 2)["trades"][0]
    assert journal.trade_cycles(ledger, SCOPE, "signal") == []
    assert len(journal.trade_cycles(ledger, SCOPE, "live", "AAPL")) == 2
    ledger.execute("UPDATE qd_strategy_trades SET commission_quote=NULL WHERE id=2")
    assert journal.trade_cycles(ledger, SCOPE, "live")[-1]["net"] is None
    plan = {"targets": []}
    journal.annotate(plan, {"reflection": {"ref": "trade-1", "text": "late exit"}},
                     OBS, dict(empty(), trades=rows))
    assert plan["learning"]["reflection"]["trade"]["net"] == 16


def test_recall_revisions_and_future_tests_are_isolated_and_survive_restart(ledger):
    def save(run, sid, token, day, learning, mode="live", status="ready"):
        cycle = token * 32
        at = NOW + timedelta(days=day)
        row = dict(run_id=run, strategy_id=sid, cycle_id=cycle, requested_at=at,
                   decision=dict(learning=learning, learning_mode=mode))
        journal.persist(ledger, row)
        ledger.execute("""INSERT INTO strategy_runtime_events(strategy_run_id,strategy_id,event_type,payload_json)
                          VALUES(%s,%s,'ai_investment_review',%s::jsonb)""",
                       (run, sid, json.dumps(dict(cycle=cycle, at=at.isoformat(), state=status, mode=mode, outlook="test AAPL"))))

    for run, token in [(2, "1"), (3, "2"), (4, "3"), (5, "4"), (7, "5")]:
        save(run, 8 if run == 3 else 7, token, 0, dict(memory=dict(text="private", why="other")))
    save(1, 7, "a", 0, dict(memory=dict(text="spread", why="observation"), style=dict(text="slow", why="study"),
                             test=dict(text="later", due=(NOW + timedelta(days=3)).isoformat(), quotes={KEY: 22})))
    def read(day):
        return journal.snapshot(PostgresCursor(ledger), SCOPE, "live", OBS, NOW + timedelta(days=day))

    first = read(1)
    assert len(first["memories"]) == 1 and first["style"]["text"] == "slow"
    assert first["tests"][0]["early"] and first["tests"][0]["quotes"][0]["now"] == 30
    assert journal.snapshot(PostgresCursor(ledger), SCOPE, "signal", OBS, NOW)["memories"] == []
    assert not journal.recall(SCOPE, "signal", "test AAPL")["matches"]
    plan = {"targets": []}
    journal.annotate(plan, dict(reflection=dict(ref="trade-1", text="verify costs"),
                                memory=dict(replaces=REF, text="new", why="contradiction"),
                                assess=[dict(ref=REF, verdict="supported", lesson="early")]),
                     dict(OBS, requested_at=(NOW + timedelta(days=1)).timestamp()), first)
    save(6, 7, "b", 1, plan["learning"])
    due = read(4)
    assert not due["tests"][0]["early"] and due["memories"][0]["ref"] == "b"*12
    assert len(due["memories"]) == 1
    assert due["tests"][0]["previous"]["verdict"] == "supported"
    assert due["tests"][0]["previous"]["lesson"] == "early"
    assert due["reflections"][0]["reflection"] == "verify costs"
    history = journal.recall(SCOPE, "live", "spread")
    assert history["matches"][0]["superseded"] and history["matches"][0]["ref"] == REF
    assert not journal.recall(SCOPE, "live", "private")["matches"]
    assert not journal.recall(SCOPE, "live", "%")["matches"]
    assert len(journal.recall(SCOPE, "live", "AAPL")["trades"]) == 2
    plan = {}
    journal.annotate(plan, dict(memory=dict(replaces="b"*12, withdraw=True, why="no evidence"),
                                assess=[dict(ref=REF, verdict="contradicted", lesson="new evidence")]),
                     dict(OBS, requested_at=(NOW + timedelta(days=4)).timestamp()), due)
    save(6, 7, "c", 4, plan["learning"])
    assert not read(5)["memories"] and not read(5)["tests"]
    assert read(5)["style"]["ref"] == REF
    conclusion, = read(5)["conclusions"]
    assert conclusion["verdict"] == "contradicted" and conclusion["test_ref"] == REF
    assert conclusion["lesson"] == "new evidence" and conclusion["ref"] == "c"*12


def test_ledger_trace_has_bookends_and_preserves_totals_for_long_episodes(ledger):
    ledger.execute("""INSERT INTO qd_strategy_virtual_trades
        SELECT id,1,7,6,NULL,'USStock:AAPL','buy',28,1,0,1,'',now()
        FROM generate_series(1,15) AS id""")
    trade, = journal.recall(SCOPE, "signal", KEY)["trades"]
    assert trade["fills"] == 15 and trade["qty"] == 15 and trade["fees"] == 15
    assert len(trade["steps"]) == 5
