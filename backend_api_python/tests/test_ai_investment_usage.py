"""Private investment metering, including retries and historical attribution."""
import os
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from app.services import ai_investment_usage as usage
from app.services.strategy_share import preferences
from app.utils.db_postgres import PostgresCursor


def test_only_the_owner_can_read_call_receipts(client, monkeypatch):
    path = "/api/strategies/17/ai-usage"
    assert client.get(path).status_code == 401
    monkeypatch.setattr(usage, "read_usage", lambda uid, sid, page, view, **filters:
                        {"page": page, **filters} if (uid, sid) == (3, 17) else None)
    monkeypatch.setattr("app.utils.auth.verify_token", lambda token:
                        {"user_id": int(token), "_verified_user_role": "user"})
    headers = {"Authorization": "Bearer 3"}
    assert client.get(path, headers={"Authorization": "Bearer 4"}).status_code == 404
    response = client.get(path + "?page=2", headers=headers)
    assert response.status_code == 200 and response.get_json()["data"]["page"] == 2
    response = client.get(path + "?view=decisions&q=%23abc&action=hold", headers=headers)
    assert response.get_json()["data"] == dict(page=1, query="#abc", action="hold")
    assert client.get(path + "?view=decisions&action=learning", headers=headers).get_json()["data"]["action"] == "learning"
    for args in ("q=abc", "view=decisions&action=invalid", "view=decisions&q=%00", "view=decisions&q=" + "x"*101):
        assert client.get(path + "?" + args, headers=headers).status_code == 400
    assert response.cache_control.no_store and response.cache_control.private
    for invalid in ("0", "-2", "2.1", "foo", "10000000"):
        assert client.get(path + "?page=" + invalid, headers=headers).status_code == 400
    assert client.get(path + "?view=all", headers=headers).status_code == 400
    with pytest.raises(ValueError):
        preferences({"fields": ["credits"]})


def test_save_rate_limit_is_not_a_validation_error(client, monkeypatch):
    from app.services.openapi_brokers.forthright import _ReadRateLimited

    def fail(uid, body):
        if body.get("throttled"):
            raise ValueError("brokerAccounts.snapshotConnectionFailed") from _ReadRateLimited(None)
        raise ValueError("invalid")

    monkeypatch.setattr("app.utils.auth.verify_token", lambda token: {"user_id": 3, "_verified_user_role": "user"})
    monkeypatch.setattr("app.services.ai_investment.save", fail)
    for limited, status, message in [(True, 429, "brokerBusy"), (False, 400, "invalid")]:
        result = client.post("/api/strategies/ai-investment", json={"throttled": limited},
                             headers={"Authorization": "Bearer 3"})
        assert result.status_code == status and result.get_json()["msg"] == "runTools." + message


def test_review_archives_only_owner_facing_fields(monkeypatch):
    from datetime import datetime, timezone
    events = []
    monkeypatch.setattr(usage, "append_runtime_event", lambda **kw: events.append(kw))
    row = dict(run_id=8, requested_at=datetime.now(timezone.utc),
               observation=dict(trigger="price_move:AAPL", account="hidden"))
    usage.record_review(7, "first", row, {
        "action": "hold", "outlook": "Wait", "notes": ["hidden"], "prompt": "hidden"
    }, "ready")
    usage.record_review(7, "second", row, {"failure": "insufficient_credits"}, "failed")
    assert "hidden" not in str(events)
    assert events[0]["payload"]["trigger"] == "price_move"
    assert events[1]["payload"]["insufficient"] is True
    for fail, expected in (("output_limit", "outputLimit"), ("MeteringError", "meter"),
                           ("LLMAPIError_429", "modelRateLimit"), ("meter_input_limit", "inputLimit"),
                           ("outside_universe", "scope"), ("ambiguous_action", "invalidPlan"),
                           ("below_board_lot", "lotSize"), ("sensitive response", None)):
        receipt = usage.review_payload("c", row, {"failure": fail}, "failed")
        assert receipt["issue"] == expected and "sensitive" not in str(receipt)
    receipt = usage.review_payload("c", row, {"watch": {"a": 1}, "price_levels": {"b": {"above": 12.5}},
                                              "deferred": [("c", "below_board_lot")]}, "ready")
    assert receipt["watch"] == {"a": 1} and receipt["levels"] == {"b": {"above": 12.5}}
    assert receipt["lotSkipped"] == ["c"]


def test_private_long_term_memory_postgres():
    from datetime import datetime, timezone

    from app.services.ai_investment_memory import experience, remember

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
            CREATE TEMP TABLE strategy_runs(id int, strategy_id int, user_id int, credential_id int,
                 account_id text, exchange_id text, market_type text);
            CREATE TEMP TABLE strategy_runtime_state(strategy_run_id int, strategy_id int, state_key text,
                 state_json jsonb, version int DEFAULT 1, updated_at timestamp, UNIQUE(strategy_run_id,strategy_id,state_key));
            CREATE TEMP TABLE strategy_order_intents(id int, strategy_id int, strategy_run_id int,client_order_id text);
            CREATE TEMP TABLE qd_strategy_trades(id int,user_id int,strategy_id int,strategy_run_id int,order_intent_id int,
                symbol text,type text,price numeric,amount numeric,profit numeric,commission_quote numeric,
                close_reason text,created_at timestamp);
            INSERT INTO strategy_runs VALUES
              (1,7,1,9,'a','fd','spot'),(2,7,1,9,'b','fd','spot'),(3,8,1,9,'a','fd','spot'),
              (4,7,2,9,'a','fd','spot'),(5,7,1,8,'a','fd','spot'),(6,7,1,9,'a','fd','spot');
            INSERT INTO qd_strategy_trades
              SELECT n,1,7,1,0,'AAPL','close_long',42,1,2,0.1,'','2024-01-01'::date+n
              FROM generate_series(1,150) n;
            INSERT INTO qd_strategy_trades
              SELECT 200+id,user_id,strategy_id,id,0,'OTHER','close_long',42,1,5000,NULL,'',now()
              FROM strategy_runs WHERE id BETWEEN 2 AND 5;
        """)
        for run, sid in [(1, 7), (2, 7), (3, 8), (4, 7), (5, 7), (6, 7)]:
            for n in range(20):
                remember(cur, dict(strategy_id=sid, run_id=run, cycle_id=f"private-{run}-{n}",
                    observation=dict(equity=5000), requested_at=datetime(2020 + run, 1 + n // 2, 1 + n % 2, tzinfo=timezone.utc),
                    decision=dict(action="hold", outlook="first" if run == 1 else "recent" if run == 6 else "OTHER",
                                  next_test="check volume", targets=[])))
        data = experience(cur, 7, 1, 6, "live")
        assert data["lifetime"]["fills"] == 150 and data["window"]["fills"] == 100
        assert data["lifetime"]["gross_realized"] == 300 and data["lifetime"]["known_fees"] == 15
        assert sum(m["fills"] for m in data["months"]) == 150
        assert data["milestones"][0]["thesis"] == "first" and len(data["accepted_plans_not_fills"]) == 8
        assert data["milestones"][0]["next_test"] == "check volume"
        assert "OTHER" not in str(data) and "private-" not in str(data)
        assert experience(cur, 7, 2, 6, "live")["lifetime"]["fills"] == 0
        cur.execute("""
            CREATE TEMP TABLE strategy_runtime_events(strategy_run_id int, strategy_id int, event_type text,
                payload_json jsonb);
            INSERT INTO strategy_order_intents VALUES
              (8,7,1,'ai-'||repeat('a',32)||'-0'),(9,7,1,'ai-'||repeat('b',32)||'-0');
            UPDATE qd_strategy_trades SET order_intent_id=8 WHERE id IN (149,150);
            UPDATE qd_strategy_trades SET order_intent_id=9 WHERE id=148;
            INSERT INTO strategy_runtime_events
              SELECT r,7,'ai_investment_review',jsonb_build_object(
                'cycle',repeat(k,32),'state',st,'at','2024-01-01','outlook',msg,'action','rebalance')
              FROM (VALUES (1,'a','ready','original'),(2,'a','ready','OTHER'),
                           (2,'b','ready','OTHER'),(1,'b','discarded','OTHER')) x(r,k,st,msg);
        """)
        linked = experience(cur, 7, 1, 6, "live")
        assert [f["plan_number"] for f in linked["latest_fills"][:3]] == [9, 9, None]
        assert linked["accepted_plans_not_fills"][-1]["thesis"] == "original"
        assert "OTHER" not in str(linked) and "a"*32 not in str(linked)
    finally:
        db.rollback()
        db.close()


def test_meter_receipts_postgres(monkeypatch, client):
    dsn = os.getenv("TEST_AI_USAGE_DSN")
    if not dsn:
        pytest.skip("Set TEST_AI_USAGE_DSN for the isolated PostgreSQL receipt test")
    import psycopg2
    from psycopg2.extras import RealDictCursor

    db = psycopg2.connect(dsn, cursor_factory=RealDictCursor)
    try:
        wrapped = SimpleNamespace(cursor=lambda: PostgresCursor(db.cursor()))
        monkeypatch.setattr(usage, "get_pg_connection", lambda: nullcontext(wrapped))
        verify_receipts(db, usage.read_usage)
        db.cursor().execute("""
            INSERT INTO strategy_runtime_events VALUES (23,7,'ai_investment_review',
                '{"cycle":"cccccccccccccccccccccccccccccccc","at":"2026-12-29T04:08:57Z","state":"ready",
                  "action":"hold","audit":{},"rationale":[["Crypto:BTC/USDT@binance:spot","wait"]]}')
        """)
        monkeypatch.setattr("app.utils.auth.verify_token", lambda token:
                            {"user_id": int(token), "_verified_user_role": "user"})
        path = "/api/strategies/7/ai-usage?view=decisions&page=1"
        headers = {"Authorization": "Bearer 1"}
        response = client.get(path, headers=headers)
        assert response.status_code == 200
        items = response.get_json()["data"]["items"]
        assert len(items) == 10 and items[0]["ref"] == "cccccccc"
        filtered = client.get(path + "&q=BTC%2FUSDT&action=hold", headers=headers).get_json()["data"]
        assert filtered["count"] == 1 and filtered["items"] == items[:1]
        assert client.get(path, headers={"Authorization": "Bearer 2"}).status_code == 404
    finally:
        db.rollback()
        db.close()


def verify_receipts(db, read_usage):
    cur = db.cursor()
    cur.execute("""
        SET LOCAL search_path TO pg_temp;
        CREATE TEMP TABLE qd_strategies_trading(id int, user_id int, trading_config jsonb);
        CREATE TEMP TABLE qd_ai_meter_runs(id int, user_id int, feature text, mode text, request_key text);
        CREATE TEMP TABLE qd_ai_meter_attempts(id int, run_id int, created_at timestamptz, model text,
                                               state text, charged numeric(24,6), usage jsonb);
        CREATE TEMP TABLE qd_ai_investment_cycles(strategy_id int, cycle_id text, run_id int, decision jsonb);
        CREATE TEMP TABLE strategy_runtime_state(strategy_run_id int, strategy_id int, state_key text, state_json jsonb);
        CREATE TEMP TABLE strategy_runs(id int, strategy_id int, user_id int);
        CREATE TEMP TABLE qd_strategy_logs(strategy_id int, timestamp timestamp, message text);
        CREATE TEMP TABLE strategy_runtime_events(strategy_run_id int, strategy_id int, event_type text, payload_json jsonb,
                                                  created_at timestamp DEFAULT now());
        INSERT INTO qd_strategy_logs VALUES (7,now(),'[AI · sample] corrected=invalid_number');
        INSERT INTO qd_strategies_trading VALUES (7,1,'{"ai_investment":{}}'),(70,1,'{"ai_investment":{}}'),(9,1,'{}');
        INSERT INTO qd_ai_investment_cycles VALUES (7,repeat('a',32),23,
            '{"watch":{"HKStock:01044.HK":2},"price_levels":{"HKStock:01044.HK":{"below":21}},"notes":"private"}');
        INSERT INTO strategy_runs VALUES (23,7,1);
        INSERT INTO strategy_runtime_state VALUES (23,7,'ai_manager_reviews',
            '{"plans":[{"cycle":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","at":"2026-01-02T00:00:00Z"},
             {"cycle":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","at":"2026-01-01T00:00:00Z","thesis":"Old plan"}]}');
        INSERT INTO strategy_runtime_events VALUES (23,7,'ai_investment_review',
            '{"cycle":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","at":"2026-01-02T00:00:00Z","action":"hold","notes":"private"}');
        INSERT INTO qd_ai_meter_runs VALUES
            (1,1,'ai_investment','enforced','ai-invest-7-'||repeat('c',32)||'-screen'),
            (2,1,'ai_investment','enforced','ai-invest-7-'||repeat('c',32)||'-allocate2'),
            (3,1,'ai_investment','enforced','ai-invest-'||repeat('a',32)||'-allocate'),
            (4,1,'ai_investment','enforced','ai-invest-'||repeat('b',32)),
            (5,2,'ai_investment','enforced','ai-invest-7-'||repeat('c',32)||'-screen'),
            (6,1,'ai_investment','shadow','ai-invest-7-ignored'),
            (7,1,'unrelated','enforced','ai-invest-7-other'),
            (8,1,'ai_investment','enforced','ai-invest-'||repeat('d',32)),
            (9,1,'ai_investment','enforced','ai-invest-70-test');
        INSERT INTO qd_ai_meter_attempts
            SELECT n,1,now(),'model','settled',0.000001,'{"total":23}' FROM generate_series(1,10) n;
        INSERT INTO qd_ai_meter_attempts
            SELECT 10+n,n,now(),'model','settled',n,NULL FROM generate_series(2,9) n;
        INSERT INTO qd_ai_meter_attempts VALUES
            (20,2,now(),'model','failed',0,NULL),(21,2,now(),'model','unknown',0,NULL),
            (22,2,now(),'model','released',0,NULL),(23,2,now(),'model','running',0,NULL);
    """)
    assert read_usage(2, 7, 1) is None and read_usage(1, 9, 1) is None
    first, second = read_usage(1, 7, 1), read_usage(1, 7, 2)
    assert first["credits"] == second["credits"] == "9.000010"
    assert first["calls"] == 17 and first["pending"] == 2
    rows = first["items"] + second["items"]
    assert [r["seq"] for r in rows] == list(range(17, 0, -1))
    assert rows[0]["stage"] == "allocate2" and rows[-1]["tokens"] == "23"
    assert set(rows[0]) == {"seq", "at", "model", "stage", "state", "credits", "tokens", "ref"}
    assert read_usage(2, 7, 1, "decisions") is None
    plans = read_usage(1, 7, 1, "decisions")
    assert plans["count"] == 2 and "private" not in str(plans)
    assert plans["items"][0]["audit"]["nearCorrection"]
    assert not plans["items"][1]["audit"]["nearCorrection"]
    assert plans["items"][0]["action"] == "hold" and plans["items"][1]["outlook"] == "Old plan"
    old_call = next(row for row in rows if row["stage"] == "allocate")
    assert plans["items"][0]["ref"] == old_call["ref"] == "aaaaaaaa"
    assert plans["items"][0]["watch"] == {"HKStock:01044.HK": 2}
    assert plans["items"][0]["levels"] == {"HKStock:01044.HK": {"below": 21}}
    assert plans["items"][1]["watch"] == {} and plans["items"][1]["levels"] == {}
    cur.execute("""INSERT INTO strategy_runtime_events VALUES
        (23,7,'ai_investment_review',
        '{"cycle":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","at":"2026-01-01T00:00:00Z","state":"discarded"}'),
        (23,7,'ai_investment_review',
        '{"cycle":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","at":"2026-01-01T00:00:00Z","state":"ready"}')""")
    plans = read_usage(1, 7, 1, "decisions")
    assert plans["count"] == 2 and plans["items"][1]["state"] == "discarded"
    assert read_usage(1, 7, 1, "decisions", action="discarded")["count"] == 1
    assert read_usage(1, 7, 1, "decisions", query="private")["count"] == 0
    cur.execute("""INSERT INTO strategy_runtime_events
        SELECT 23,7,'ai_investment_review',jsonb_build_object('cycle',lpad(i::text,32,'0'),
               'at',timestamp '2026-01-03' + i * interval '1 minute',
               'state',CASE WHEN i=12 THEN 'failed' ELSE 'ready' END, 'action','rebalance',
               'rationale',jsonb_build_array(jsonb_build_array('USStock:AAPL','test_100%')),
               'assessment',jsonb_build_object('lesson','entries'))
          FROM generate_series(1,12) i""")
    assert read_usage(2, 7, 1, "decisions", query="AAPL") is None
    results = [read_usage(1, 7, p, "decisions", query="aapl", action="rebalance") for p in (1, 2)]
    assert [p["count"] for p in results] == [11, 11]
    assert [len(p["items"]) for p in results] == [10, 1]
    assert [int(r["ref"]) for page in results for r in page["items"]] == list(range(11, 0, -1))
    assert read_usage(1, 7, 1, "decisions", action="failed", query="#00000012")["count"] == 1
    assert read_usage(1, 7, 1, "decisions", query="ENTRIES")["count"] == 12
    assert read_usage(1, 7, 1, "decisions", query="test_100%")["count"] == 12
    assert read_usage(1, 7, 1, "decisions", query="test%")["count"] == 0
    assert read_usage(1, 7, 3)["items"] == []
    cur.execute("""UPDATE strategy_runtime_events SET payload_json=payload_json ||
                     '{"learning":{"style":{"text":"steady","why":"fees"}}}'::jsonb
                   WHERE payload_json->>'cycle'=repeat('a',32);
                   INSERT INTO strategy_runtime_events VALUES (23,7,'ai_investment_learning',
                     jsonb_build_object('cycle',repeat('a',32)))""")
    hits = read_usage(1, 7, 1, "decisions", query="steady", action="learning")
    assert hits["count"] == 1 and hits["items"][0]["learning"]["recorded"]
    assert read_usage(2, 7, 1, "decisions", action="learning") is None
    from app.services.run_share_details import public_reviews

    public = public_reviews(PostgresCursor(cur), 7, 1, [])
    assert public and "steady" not in str(public)
    assert all(not ({"audit", "learning", "inputReceipts"} & item.keys()) for item in public)
    cur.execute("DELETE FROM pg_temp.qd_ai_meter_attempts")
    empty = read_usage(1, 7, 1)
    assert not empty["items"] and empty["calls"] == 0 and empty["credits"] == "0"
