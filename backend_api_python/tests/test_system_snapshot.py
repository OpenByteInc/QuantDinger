"""Cross-surface evidence tests. No exchange requests, external models or persisted orders."""
import copy
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from app.services import system_snapshot as ss
from app.services.copilot_agent.conversation_tools import ConversationTools, normalize
from app.services.copilot_agent.conversation_graph import ConversationGraph, parse_decision


@pytest.fixture
def db(monkeypatch):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE qd_asset_books(user_id,version,snapshot,config);
        CREATE TABLE qd_exchange_credentials(user_id,id,exchange_id);
        CREATE TABLE qd_strategies_trading(user_id,id,strategy_name,execution_mode,status,
          market_category,symbol,timeframe,market_type,desired_runtime_epoch,runtime_requested_at);
        CREATE TABLE qd_strategy_positions(user_id,position_state,size,strategy_id,credential_id,symbol,side,market_type);
        CREATE TABLE qd_strategy_virtual_positions(user_id,size,strategy_id,symbol,side,market_type);
        CREATE TABLE pending_orders(user_id,id,strategy_id,symbol,order_type,created_at,execution_mode,
          market_type,signal_type,amount,price,updated_at,filled,avg_price,status);
        CREATE TABLE qd_strategy_virtual_orders(user_id,id,strategy_id,pending_order_id,status,fill_qty,fill_price);
        CREATE TABLE qd_quick_trades(user_id,id,symbol,order_type,created_at,market_type,side,amount,price,
          filled_amount,avg_fill_price,status);
        CREATE TABLE qd_agent_paper_orders(user_id,id,symbol,order_type,created_at,market,side,qty,
          limit_price,fill_price,fill_value,status);
        INSERT INTO qd_exchange_credentials VALUES(7,2,'okx'),(8,8,'other');
        INSERT INTO qd_strategies_trading(user_id,id,strategy_name,status,execution_mode)
          VALUES(7,1,'Test','running','live'),(8,3,'OTHER','running','signal');
        INSERT INTO qd_strategy_positions VALUES(7,'open',-1,1,2,'ABC','short','swap'),
          (7,'open',0,1,2,'ZERO','long','spot'),(7,'exit_residual',1,1,2,'DUST','long','spot'),
          (8,'open',2,1,2,'OTHER','long','spot');
        INSERT INTO qd_strategy_virtual_positions VALUES(7,1,1,'XYZ','long','spot'),
          (7,0,1,'ZERO','long','spot'),(8,1,1,'OTHER','long','spot');
        INSERT INTO pending_orders(user_id,id,strategy_id,symbol,execution_mode,status)
          VALUES(7,1,1,'A','live','sent'),(7,2,1,'B','signal','sent'),(7,3,1,'C','live','reconciling'),
          (7,4,1,'D','live','filled'),(8,5,3,'OTHER','live','processing'),(7,6,1,'E','signal','sent'),
          (7,7,1,'F','signal','sent');
        INSERT INTO qd_strategy_virtual_orders VALUES(7,1,1,6,'open',0,0),(7,2,1,7,'filled',5,1),(8,3,1,2,'open',0,0);
        INSERT INTO qd_quick_trades(user_id,id,symbol,status)
          VALUES(7,1,'A','accepted'),(7,2,'B','cancelled'),(8,3,'OTHER','submitted');
        INSERT INTO qd_agent_paper_orders(user_id,id,symbol,status)
          VALUES(7,1,'C','filled'),(8,2,'OTHER','open');
    """)
    manual = dict(id="m", kind="manual", name="PRIVATE", paper=False, total=11,
                  rows=[dict(symbol="XYZ", market="USStock", value=11, note="PRIVATE")])
    demo = dict(id="a", kind="api", paper=True, total=44, stale=True, reason="regionBlocked",
                rows=[dict(market="Crypto", symbol=str(i), value=i, note="PRIVATE") for i in range(22)])
    snapshot = dict(version=4, accounts=[manual, demo], at=100, total=11, paper=dict(total=44, missing=["a"]))
    cfg = {"accounts": [{"id": "a", "credential": 2, "address": "PRIVATE"}]}
    conn.execute("INSERT INTO qd_asset_books VALUES(7,4,?,?)", (json.dumps(snapshot), json.dumps(cfg)))

    class Cursor:
        def execute(self, sql, params):
            assert sql.lstrip().upper().startswith("SELECT")
            self.result = conn.execute(sql.replace("%s", "?"), params)

        def fetchone(self):
            row = self.result.fetchone()
            return dict(row) if row is not None else None

        def fetchall(self):
            return self.result.fetchall()

    @contextmanager
    def connection():
        yield Mock(cursor=Cursor)

    monkeypatch.setattr(ss, "get_db_connection", connection)
    yield conn
    conn.close()


def test_owner_valuation_and_known_unknowns(db):
    result = ss.read_snapshot(7, {"view": "system"})
    assert "PRIVATE" not in json.dumps(result) and "OTHER" not in json.dumps(result)
    assets = result["assets"]
    assert assets["live"]["total"] == 11 and assets["paper"]["total"] == 44
    assert assets["stale"] and assets["paper"]["incomplete"]
    assert assets["issues"][0]["provider"] == "okx" and assets["issues"][0]["reason"] == "regionBlocked"
    assert result["runtime"]["open_strategy_legs"] == result["runtime"]["virtual_strategy_legs"] == 1
    assert result["orders"]["strategy"] == {"total": 6, "active": 3, "unverified_signals": 1}
    assert result["orders"]["quick"]["active"] == 1
    assert result["orders"]["agent_paper"]["active"] == 0
    assert ss.read_snapshot(8, {"view": "assets"})["assets"]["status"] == "not_initialized"
    db.execute("UPDATE qd_asset_books SET version=5")
    assert ss.read_snapshot(7, {"view": "assets"})["assets"] == {"status": "pending"}


def test_consistent_snapshot_across_chat_overview_and_diagnosis(db, monkeypatch):
    from app.services.asset_overview import insights, storage
    monkeypatch.setattr(storage, "get_db_connection", ss.get_db_connection)
    snap = json.loads(db.execute("SELECT snapshot FROM qd_asset_books WHERE user_id=7").fetchone()[0])
    snap.update(unknown=1, pnl=0, at=int(time.time()) + 600, missing=["m"])
    snap["accounts"][0]["rows"][0].update(contract=True, value=None, notional=87, pnl=None)
    db.execute("UPDATE qd_asset_books SET snapshot=? WHERE user_id=7", (json.dumps(snap),))
    ask = Mock(return_value="ok")
    monkeypatch.setattr(insights, "ask", ask)
    insights.diagnose(7, snap, "en-US")
    diagnosis = json.loads(ask.call_args.args[2])
    overview = storage.load(7, agent=True)
    assets = ss.read_snapshot(7, dict(view="assets", scope="live"))["assets"]
    for data in (diagnosis, overview):
        assert data["positions"] == overview["positions"] and len(data["positions"]) == 1
        assert data["positions"][0]["notional"] == assets["items"][0]["notional"] == 87
        assert data["pnl"] is assets["live"]["pnl"] is None
        assert data["incomplete"] and data["stale"] and assets["stale"]
        assert "PRIVATE" not in json.dumps(data)


def test_tool_failure_never_reports_empty_balance_or_raw_error(monkeypatch):
    monkeypatch.setattr(ss, "read_snapshot", Mock(side_effect=RuntimeError("PRIVATE")))
    call = normalize({"tool": "system.snapshot", "arguments": {"view": "assets"}})
    assert ConversationTools().execute({"user_id": 7}, call) == {
        "error": "system_snapshot_unavailable", "view": "assets"}


def test_symbol_filter_before_pagination_keeps_coverage_without_unrelated_balances(db):
    args = dict(view="assets", scope="paper", symbol="0", market="crypto")
    call = normalize({"tool": "system.snapshot", "arguments": args})
    data = ss.read_snapshot(7, call["arguments"])["assets"]
    assert data["row_count"] == 1 and data["next_page"] is None
    assert data["items"][0]["symbol"] == "0" and data["items"][0]["scope"] == "paper"
    assert data["paper"]["incomplete"] and "total" not in data["paper"]
    assert "live" not in data and len(data["accounts"]) == 1 and "total" not in data["accounts"][0]
    assert "PRIVATE" not in json.dumps(data)
    wrong = ss.read_snapshot(7, {**args, "market": "HKStock"})["assets"]
    assert wrong["items"] == wrong["accounts"] == [] and wrong["paper"]["incomplete"]
    assert ss.read_snapshot(7, {**args, "scope": "live"})["assets"]["items"] == []
    assert ss._holding_symbol("HKStock", "0700.HK") == ss._holding_symbol("HKStock", "00700")
    assert ss._holding_symbol("Crypto", "BTC/USDT") != ss._holding_symbol("Crypto", "BTC/USD")


def test_portfolio_page_and_scope(db):
    data = [ss.read_snapshot(7, dict(view="assets", scope="paper", page=p))["assets"] for p in (1, 2)]
    assert data[0]["next_page"] == 2 and data[1]["next_page"] is None
    assert "PRIVATE" not in json.dumps(data)
    assert all("live" not in page and len(page["accounts"]) == 1 for page in data)
    assert len({r["symbol"] for p in data for r in p["items"] if r["scope"] == "paper"}) == 22


@pytest.mark.parametrize("source,expected", [("strategy", ["E", "C", "A"]), ("quick", ["A"]), ("agent_paper", [])])
def test_local_orders_are_not_exchange_confirmation(db, source, expected):
    active = ss.read_snapshot(7, dict(view="orders", source=source))["orders"]
    assert [r["symbol"] for r in active["items"]] == expected
    recent = ss.read_snapshot(7, dict(view="orders", source=source, window="recent"))["orders"]
    assert "OTHER" not in json.dumps(recent) and len(recent["items"]) == active[source]["total"]
    if source == "strategy":
        assert recent["items"][0]["status"] == "filled" and recent["items"][0]["filled"] == 5
        assert not ss.read_snapshot(7, dict(view="orders", strategy_id=3))["orders"]["items"]


def test_stopped_deployment_legs_follow_portfolio_scope(db, monkeypatch):
    monkeypatch.setattr(ss, "load_runtime_health", lambda *a, **kw: {})
    db.execute("UPDATE qd_strategies_trading SET status='stopped' WHERE user_id=7")

    def deployment():
        return ss.read_snapshot(7, dict(view="runtime", strategy_id=1))["runtime"]["items"][0]

    assert deployment()["leg_counts"] == {"unknown": 1, "virtual": 1}
    snap = json.loads(db.execute("SELECT snapshot FROM qd_asset_books WHERE user_id=7").fetchone()[0])
    snap["at"] = int(time.time())
    snap["accounts"][1]["stale"] = False
    db.execute("UPDATE qd_asset_books SET snapshot=? WHERE user_id=7", (json.dumps(snap),))
    row = deployment()
    assert row["leg_counts"] == {"paper": 1, "virtual": 1}
    for view in ("system", "runtime"):
        assert ss.read_snapshot(7, {"view": view})["runtime"]["legs_by_status"] == {
            "stopped": {"paper": 1, "virtual": 1, "live": 0, "unknown": 0}}
    assert ss.read_snapshot(7, dict(view="runtime", strategy_id=3))["runtime"]["legs_by_status"] == {}
    assert row["status"] == "stopped"
    assert {leg["symbol"] for leg in row["leg_examples"]} == {"ABC", "XYZ"}
    assert "credential" not in json.dumps(row)


def test_health_is_not_inferred_from_running_or_raw_logs(db, monkeypatch):
    check = Mock(return_value={1: dict(health="offline", heartbeat_age_sec=500, last_error="PRIVATE")})
    monkeypatch.setattr(ss, "load_runtime_health", check)
    result = ss.read_snapshot(7, {"view": "runtime"})["runtime"]
    assert check.call_args.args[0] == [1]
    assert result["items"][0]["status"] == "running" and result["items"][0]["health"] == "offline"
    assert "PRIVATE" not in json.dumps(result)
    assert ss.read_snapshot(7, {"view": "runtime", "strategy_id": 3})["runtime"]["items"] == []
    assert check.call_count == 1


@pytest.mark.parametrize("args", [{}, {"view": "execute"}, {"view": "system", "user_id": 8},
    {"view": "orders", "source": "quick", "strategy_id": 1}, {"view": "assets", "scope": "signal"},
    {"view": "orders", "source": "unknown"}, {"view": "runtime", "strategy_id": True},
    {"view": "assets", "page": 0}, {"view": "runtime", "page": 10001}, {"view": "assets", "window": "recent"}])
def test_reject_ambiguous_requests(args):
    with pytest.raises(ValueError):
        normalize({"tool": "system.snapshot", "arguments": args})


def test_model_combined_view_defaults_preserve_strict_scopes():
    decision = parse_decision('{"call":{"tool":"system.snapshot","arguments":{"view":"system","scope":"both","page":1}}}')
    assert normalize(decision["call"])["arguments"] == {"view": "system"}
    for extra in ({"scope": "paper"}, {"scope": "live"}, {"page": 2}, {"page": True}, {"user_id": 8}):
        with pytest.raises(ValueError):
            normalize({"tool": "system.snapshot", "arguments": {"view": "system", **extra}})


def test_decision_loop_with_real_queries_and_no_mutations(db):
    state = dict(task_id="fixture", user_id=7, version=1, status="queued", phase="decide",
                 deadline=time.time()+90, events=[], observations=[], rounds=0,
                 request={"mode": "conversation", "session_id": 5, "language": "en-US", "goal": "Check my orders"})

    def persist(value):
        state.update(copy.deepcopy(value))
        return True

    decisions = [parse_decision(json.dumps({"call": {"tool": "system.snapshot", "arguments": args}}))
                 for args in (dict(view="system"), dict(view="orders", source="strategy"))]
    graph = ConversationGraph(ConversationTools(), persist, lambda: False,
                              Mock(side_effect=[*decisions, {"answer": "Three active records."}]))
    before = db.total_changes
    for _ in range(5):
        graph.run(copy.deepcopy(state))
    assert state["status"] == "completed" and db.total_changes == before
    assert len(state["observations"][1]["result"]["orders"]["items"]) == 3


@pytest.mark.parametrize("scope,net", [("paper", 231), ("live", 11)])
def test_portfolio_review_uses_one_text_call_and_only_the_requested_book(db, monkeypatch, scope, net):
    from app.services.copilot_agent import conversation_graph
    llm = Mock()
    llm.call_llm_api.return_value = "## Exposure\n\nA plain Markdown response."
    monkeypatch.setattr(conversation_graph, "LLMService", lambda: llm)
    state = dict(user_id=7, version=1, phase="decide", deadline=time.time()+90, events=[], observations=[],
                 request={"language": "en-US", "portfolio_review_scope": scope,
                          "history": [{"content": "OLD_DATA"}], "goal": "Review a -10% move."})

    def save(value):
        state.update(copy.deepcopy(value))
        return True

    graph = ConversationGraph(ConversationTools(), save, lambda: False)
    before = db.total_changes
    graph.run(state)
    assert state["call"] == {"tool": "system.snapshot", "arguments": {"view": "assets", "scope": scope}}
    graph.run(state)
    llm.call_llm_api.assert_not_called()
    graph.run(state)
    llm.call_llm_api.assert_called_once()
    messages = llm.call_llm_api.call_args.args[0]
    assert llm.call_llm_api.call_args.kwargs["use_json_mode"] is False
    payload = json.loads(messages[1]["content"])
    assert payload["priced_net_exposure_usd"] == net
    assert ("live" if scope == "paper" else "paper") not in payload["snapshot"]
    assert "OLD_DATA" not in str(messages)
    assert state["status"] == "completed" and state["answer"] == llm.call_llm_api.return_value
    assert db.total_changes == before


def test_portfolio_review_missing_snapshot_does_not_invoke_model(db, monkeypatch):
    from app.services.copilot_agent import conversation_graph
    model = Mock()
    monkeypatch.setattr(conversation_graph, "LLMService", model)
    call = dict(tool="system.snapshot", arguments=dict(view="assets", scope="paper"))
    for result in (ss.read_snapshot(8, call["arguments"]), {"error": "system_snapshot_unavailable"},
                   {"assets": {"status": "ok", "paper": {"account_count": 0}}}):
        state = dict(request={"language": "zh-CN", "portfolio_review_scope": "paper"},
                     observations=[dict(call=call, result=result)])
        assert "快照" in conversation_graph.decide(state)["answer"]
    model.assert_not_called()


def test_router_preserves_private_read_workflow(monkeypatch):
    from app.routes import ai_chat
    service = Mock()
    service.safe_call_llm.return_value = dict(workflow="platform_agent", intent="portfolio",
                                               should_execute=False, entities={})
    monkeypatch.setattr(ai_chat, "LLMService", lambda: service)
    for question in ("Are my strategies healthy?", "Check my paper balances", "Which orders are active?"):
        plan = ai_chat._classify_agent_intent(question, [], {}, "en-US")
        assert plan["workflow"] == "platform_agent" and not plan["should_execute"]
        assert "account sync" in service.safe_call_llm.call_args.args[0]


def test_chat_gateway_and_openapi_match():
    path = Path(__file__).resolve().parents[2] / "docs/agent/agent-openapi.json"
    contract = json.loads(path.read_text("utf8"))["paths"]["/api/agent/v1/runtime/overview"]["get"]
    assert contract["x-scope-class"] == "R"
    params = {p["name"]: p["schema"] for p in contract["parameters"]}
    assert params.keys() == ss.ARGUMENTS.keys()
    for key, values in {"view": ss.VIEWS, **ss.CHOICES}.items():
        assert params[key]["enum"] == list(values)
