from datetime import datetime, timezone
from time import time

from flask import Flask, g
import pytest

from app.routes import ai_chat as chat
from app.services import ai_market_query as market, copilot_watchlist as watchlist, market_schedule


@pytest.mark.parametrize(("question", "kind", "mentions", "domains", "expected"), [
    ("什么是最大回撤？", "definition", [], [], "definition"),
    ("Explain the Sharpe ratio.", "definition", [], [], "definition"),
    ("BTC/USDT 现在多少钱？", "quote", ["BTC/USDT"], ["price"], "quote"),
    ("current price of eth/usdt", "quote", ["eth/usdt"], ["price"], "quote"),
    ("current price of OTHER/USDT", "quote", ["BTC/USDT"], ["price"], ""),
    ("BTC/USDT price and news", "quote", ["BTC/USDT"], ["price", "news"], ""),
    ("写个 RSI 策略", "", [], [], ""),
    ("ETH/USDT 现在多少钱？买入 1 个", "", ["ETH/USDT"], ["price"], ""),
    ("Price of BTC/USDT and SOL/USDT?", "quote", ["BTC/USDT", "SOL/USDT"], ["price"], ""),
])
def test_read_only_shortcuts_are_narrow(monkeypatch, question, kind, mentions, domains, expected):
    calls = []

    def route(message, attachments, context, language):
        calls.append(message)
        raw = {
            "intent": "market_analysis" if domains else "general",
            "workflow": "research" if domains else "chat",
            "simple_read": kind,
            "research_request": {"answer_mode": "research" if domains else "knowledge"},
            "entities": {"target_mentions": mentions, "market_task": "quote" if domains else "",
                         "research_domains": domains},
        }
        return chat._normalize_agent_intent(raw, message, bool(attachments), context, language)

    monkeypatch.setattr(chat, "_classify_agent_intent", route)
    result = chat._resolve_agent_intent(question, [], {}, "en-US")
    assert result["simple_read"] == expected
    assert not result["should_execute"]
    assert not chat._resolve_agent_intent(question, [{}], {}, "en-US")["simple_read"]
    assert not chat._resolve_agent_intent(question, [], {"_routing_history": ["previous"]}, "en-US")["simple_read"]
    assert calls == [question] * 3


@pytest.mark.parametrize(("extra", "expected"), [
    ({"timestamp": 1700000000000}, "recent"),
    ({"quote_time": 1700000000, "stale": True}, "stale"),
    ({"event_at_ms": 1699999700000, "received_at_ms": 1700000000000}, "delayed"),
    ({"timestamp": 1700000010}, "unverified"),
    ({"received_at_ms": 1700000000000}, "unverified"),
    ({"source": "kline_1D", "timestamp": 1700000000}, "candle"),
])
def test_only_current_observations_are_live(extra, expected):
    price = market.quote_evidence(extra, "Crypto", datetime.fromtimestamp(1700000000, timezone.utc))
    assert price["freshness"] == expected
    instrument = {"symbol": "BTC/USDT", "market": "Crypto"}
    plan = {"task": "quote", "instruments": [instrument]}
    status = market.evaluate_plan_completeness(plan, [{**instrument, "price": {**price, "last": 100}}])
    assert status["complete"] == (expected == "recent")
    if not status["complete"]:
        assert status["missing"][0]["reason"] == "reference_price_only"


def test_quote_after_close_is_reference_only(monkeypatch):
    monkeypatch.setattr(market_schedule, "is_equity_market_open", lambda *args: False)
    assert market.quote_evidence({"timestamp": time()}, "USStock")["freshness"] == "outside_regular"
    assert not market.evaluate_plan_completeness({"instruments": []}, [])["complete"]


def test_utc_interval_belongs_to_completed_bar_not_forming_one():
    start = 1700064000
    rows = [dict(time=start + day * 86400, low=1, high=2, close=1.5) for day in range(3)]
    result = market.compute_technical_evidence(rows, "1D", ["price"], market="Crypto", now_ts=start + 2 * 86400 + 8)
    assert result["forming_candle_excluded"]
    interval = result["closed_interval_utc"]
    assert datetime.fromisoformat(interval["open"]).timestamp() == start + 86400
    assert datetime.fromisoformat(interval["close_exclusive"]).timestamp() == start + 2 * 86400
    snapshot = {"symbol": "BTC/USDT", "exchange_id": "okx", "timeframes": {"1D": {"technical": result}},
                "price": {"last": 100, "freshness": "delayed", "observed_at_utc": interval["open"]}}
    payload = chat._agent_usage_payload({}, {"market_snapshot": snapshot}, "en-US")
    quote, candle = payload["observations"]
    assert quote["reference_only"]
    assert candle == {"symbol": "BTC/USDT", "venue": "okx", "timeframe": "1D", "interval": interval}


def test_provider_errors_are_categorized_without_sending_secrets_to_the_model(monkeypatch):
    class Provider:
        def get_realtime_price(self, *args, **kw):
            raise TimeoutError("private-token")

        def get_kline(self, *args, **kw):
            error = RuntimeError("private-token")
            error.status_code = 429
            raise error

    monkeypatch.setattr(chat, "KlineService", Provider)
    snapshot = chat._build_market_snapshot({"market": "Crypto", "symbol": "TEST", "snapshot_timeframes": ["1D"]})
    assert "private-token" not in str(snapshot)
    assert "timeout" in str(snapshot["data_warnings"])
    assert snapshot["timeframes"]["1D"]["reason"] == "rate_limited"


@pytest.mark.parametrize(("message", "mention"), [
    ("latest price of eth/usdt", "eth/usdt"),
    ("eth / usdt 现在多少钱？", "eth / usdt"),
    ("ETH / USDT price now?", "ETH / USDT"),
])
def test_missing_quote_is_not_refetched_or_confused_with_selected_chart(monkeypatch, message, mention):
    calls = []
    monkeypatch.setattr(chat, "_snapshot_for_candidate", lambda target, opts: calls.append((target, opts)))
    monkeypatch.setattr(chat, "_search_intelligence", lambda *args: pytest.fail("Unexpected news search"))
    ctx = {"symbol": "BTC/USDT", "market": "Crypto", "instrument_id": "BTC-USDT", "timeframe": "1H"}
    plan = chat._normalize_agent_intent({
        "intent": "market_analysis", "workflow": "research", "simple_read": "quote",
        "entities": {"symbol": "ETH/USDT", "market": "Crypto", "market_task": "quote",
                     "metrics": ["price"], "research_domains": ["price"],
                     "target_mentions": [mention]},
    }, message, False, ctx, "en-US")
    result = chat._enrich_context(dict(ctx, agent_intent=plan, intent=plan["intent"], user_message=message))
    assert len(calls) == 1
    assert calls[0][0]["symbol"] == "ETH/USDT"
    assert calls[0][1]["skip_klines"] and not calls[0][1]["instrument_id"]
    research = result["research_context"]
    assert not research["market_data"]["market_query_status"]["complete"]
    assert not any(item["tool"] == "technical_analysis.compute" for item in research["tool_executions"])


def test_code_request_does_not_report_snapshot_failure(monkeypatch):
    monkeypatch.setattr(chat, "_snapshot_for_candidate", lambda *a: pytest.fail("Not a market question"))
    monkeypatch.setattr(chat, "_requested_symbol_candidates", lambda *a: [{"symbol": "AAPL", "market": "USStock"}])
    result = chat._enrich_context({"intent": "strategy_build", "user_message": "Write an RSI and MACD strategy for AAPL"})
    research = result["research_context"]
    assert research["market_data"]["market_query_status"]["required"] is False
    assert "technical_analysis.compute" not in [x["tool"] for x in research["tool_executions"]]


def test_watchlist_limits_and_exclusions(monkeypatch):
    def pairs(uid):
        assert uid == 7
        return [{"market": "USStock", "symbol": "TEST"}] + [
            {"market": "Crypto", "symbol": str(i)} for i in range(42)
        ]

    def quotes(items, timeout_sec):
        assert len(items) == 30 and timeout_sec == 5
        return [dict(row, changePercent=-i, price=100, event_at_ms=time() * 1000, stale=i == 29)
                for i, row in enumerate(items) if i != 28]

    monkeypatch.setattr(watchlist, "get_user_watchlist_pairs", pairs)
    monkeypatch.setattr(watchlist, "get_price_map", quotes)
    result = watchlist.screen_watchlist(7, ["Crypto"])
    assert result["size"] == 42 and result["sampled"] == 30 and result["eligible"] == 28
    assert result["excluded"] == {"missing": 1, "stale": 1}
    assert [r["symbol"] for r in result["shortlist"]] == ["27", "26", "25", "24"]
    assert result["status"] == "partial"


def test_empty_watchlist_never_scans_an_unrelated_selected_asset(monkeypatch):
    assert watchlist.watchlist_scope({"watchlist_scan": "false"}) is None
    assert watchlist.watchlist_scope({"watchlist_scan": True, "watchlist_markets": ["unknown"]}) is None
    monkeypatch.setattr(watchlist, "get_user_watchlist_pairs", lambda uid: [] if uid == 7 else pytest.fail())
    monkeypatch.setattr(chat, "_snapshot_for_candidate", lambda *a: pytest.fail("Unrelated instrument"))
    with Flask(__name__).test_request_context("/"):
        g.user_id = 7
        result = chat._enrich_context({"intent": "opportunity_radar", "user_message": "扫描我的自选股",
                                       "agent_intent": {"entities": {"watchlist_scan": True}},
                                       "market": "USStock", "symbol": "AAPL", "user_id": 8})
    research = result["research_context"]
    assert research["market_data"]["watchlist_scan"]["status"] == "empty"
    assert not research["market_data"]["market_query_status"]["complete"]
    assert not any(t["status"] == "success" and t["tool"] == "technical_analysis.compute"
                   for t in research["tool_executions"])


@pytest.mark.parametrize("question", [
    "请扫描我的加密货币自选股，按涨跌幅绝对值列出波动最大的两个标的，说明检查范围和时间。不要交易，100字以内。",
    "Scan my crypto watchlist for the top 3 biggest movers.",
])
def test_percentage_ranking_needs_only_the_authenticated_watchlist(monkeypatch, question):
    def scan(uid, markets):
        assert uid == 9 and markets == ["Crypto"]
        return {"status": "complete", "shortlist": [{"symbol": "DEMO", "change_percent": -3}]}

    monkeypatch.setattr(chat, "screen_watchlist", scan)
    monkeypatch.setattr(chat, "_classify_agent_intent", lambda *a: chat._normalize_agent_intent({
        "intent": "opportunity_radar", "workflow": "research", "simple_read": "movers",
        "entities": {"watchlist_scan": True, "watchlist_markets": ["Crypto"]},
    }, question, False, {}, "en-US"))
    monkeypatch.setattr(chat, "_snapshot_for_candidate", lambda *a: pytest.fail("No duplicate quote"))
    plan = chat._resolve_agent_intent(question, [], {}, "en-US")
    with Flask(__name__).test_request_context("/"):
        g.user_id = 9
        ctx = chat._enrich_context({"intent": plan["intent"], "agent_intent": plan, "user_message": question})
    prompt = chat._build_system_prompt("en-US", ctx, plan["intent"], False, json_response=False)
    assert "DEMO" in prompt and "change_percent" in prompt
    assert [e["tool"] for e in ctx["research_context"]["tool_executions"]] == ["watchlist.screen"]


@pytest.mark.parametrize(("partial", "delay", "recover"), [(False, 2, True), (False, 10, False), (True, 1, False)])
def test_throttling_recovery_obeys_budget(monkeypatch, partial, delay, recover):
    events = []

    class Provider:
        def stream_llm_api(self, *args, **kwargs):
            if partial:
                yield "started"
            raise chat.LLMAPIError("busy", status_code=429, error_type="rate_limit_exceeded",
                                   retryable=True, retry_after_seconds=delay)

        def call_llm_api(self, *args, **kwargs):
            events.append("retry")
            return "ok"

    monkeypatch.setattr(chat, "LLMService", Provider)
    monkeypatch.setattr(chat, "sleep", events.append)
    if recover:
        list(chat._stream_llm_with_recovery([]))
        assert events == [delay, "retry"]
    else:
        with pytest.raises(chat.LLMAPIError):
            list(chat._stream_llm_with_recovery([]))
        assert not events
