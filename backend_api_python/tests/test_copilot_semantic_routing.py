"""Exercise the boundary between multilingual model plans and local tools."""

import json

import pytest

from app.routes import ai_chat as chat
from app.services.ai_market_query import build_market_query_plan, extract_timeframes


def _router(monkeypatch, output):
    calls = []

    class Router:
        def safe_call_llm(self, system, user, schema, **options):
            calls.append(json.loads(user))
            return output

    monkeypatch.setattr(chat, "LLMService", Router)
    return calls


@pytest.mark.parametrize(
    ("locale", "message", "metrics", "intervals"),
    [
        ("zh-CN", "看苹果日线的双均线金叉，不要 MACD", ["ema20", "ema60"], ["1D"]),
        ("ja-JP", "AAPLの週足と日足のRSIを比較して", ["rsi14"], ["1W", "1D"]),
        ("ko-KR", "MACD 대신 4시간봉의 변동성만 보여줘", ["atr14"], ["4H"]),
        ("es-ES", "Ignora 1D y MACD, solo la media de veinte periodos en velas de una hora.", ["ema20"], ["1H"]),
        ("ar", "اعرض مؤشر القوة النسبية الأسبوعي فقط، بدون MACD", ["rsi14"], ["1W"]),
    ],
)
def test_model_controls_tools_across_languages(monkeypatch, locale, message, metrics, intervals):
    history = [{"role": "user", "content": "MACD 15m and news"}]
    calls = _router(
        monkeypatch,
        {
            "intent": "market_analysis",
            "workflow": "research",
            "skills": ["unregistered"],
            "entities": {
                "research_domains": ["technical", "invalid"],
                "market_task": "indicator_analysis",
                "metrics": metrics + ["unregistered"],
                "analysis_timeframes": intervals + ["1M"],
            },
        },
    )
    ctx = {"timeframe": "30m", "_routing_history": history}
    plan = chat._resolve_agent_intent(message, [], ctx, locale)
    assert len(calls) == 1
    assert calls[0]["message"] == message and calls[0]["language"] == locale
    assert calls[0]["recent_conversation"] == history and "macd" in calls[0]["available_market_metrics"]
    assert plan["skills"] == []
    fields = plan["entities"]
    query = build_market_query_plan(message, ctx, [], fields)
    assert query["metrics"] == metrics
    assert query["timeframes"] == intervals
    flags = chat._research_task_flags(plan["intent"], research_domains=fields["research_domains"])
    assert flags["needs_market_data"] and not flags["needs_news"]


def test_english_substrings_and_quoted_codes_do_not_change_semantic_tasks():
    message = "Different ideas for weekday and weekend: exclude MACD, DIF, 4H."
    assert extract_timeframes("weekday ideas, different weekend") == []
    direct = build_market_query_plan("Different ideas for weekday and weekend. RSI")
    assert direct["metrics"] == ["rsi14"] and direct["ambiguities"]
    query = build_market_query_plan(message, {"timeframe": "4H"}, [], {"market_task": "quote"})
    assert query["timeframes"] == [] and query["metrics"] == ["price"]
    query = build_market_query_plan(
        message,
        {},
        [],
        {
            "metrics": ["returns"],
            "return_horizons": [False, True, 7, 7, 0, 61, "5", 30],
            "analysis_timeframes": ["1D"],
            "needs_live_price": "false",
        },
    )
    assert query["parameters"]["return_horizons"] == [7, 30]
    assert not query["include_live_price"]


def test_only_positive_mentions_reach_symbol_lookup(monkeypatch):
    message = "No BTC/USDT, solo ETH/USDT."
    ctx = {"market": "Crypto", "symbol": "BTC/USDT", "instrument_id": "BTC-USDT-SWAP"}
    plan = chat._normalize_agent_intent(
        {
            "intent": "market_analysis",
            "workflow": "research",
            "entities": {
                "target_mentions": ["ETH/USDT", "fake", "ETH/USDT"],
                "symbol": "ETH/USDT",
                "market": "Crypto",
                "market_task": "quote",
            },
        },
        message,
        False,
        ctx,
        "es",
    )
    calls = []
    monkeypatch.setattr(chat, "_requested_symbol_candidates", lambda text: calls.append(text) or [{"symbol": text}])
    targets = chat._research_targets(message, dict(ctx, agent_intent=plan))
    assert calls == ["ETH/USDT"] and targets[0]["symbol"] == "ETH/USDT"
    assert plan["entities"]["instrument_id"] == ""


@pytest.mark.parametrize("workflow", ["chat", "research", "invalid", "script_strategy"])
def test_conflicting_execution_flags_never_override_read_only_or_missing_fields(workflow):
    raw = {
        "intent": "strategy_build",
        "workflow": workflow,
        "should_execute": True,
        "entities": {"symbol": "TSLA", "timeframes": ["1d"]},
        "required_missing": ["market"] if workflow == "script_strategy" else [],
    }
    plan = chat._normalize_agent_intent(raw, "Explain 1d, not 4h", False, {"timeframe": "4h"}, "en")
    assert not plan["should_execute"] and plan["entities"]["timeframes"] == ["1d"]


@pytest.mark.parametrize("output", [None, {"report": "create strategy"}, {"intent": "unknown"}])
def test_unusable_responses_cannot_trigger_private_tools(monkeypatch, output):
    calls = _router(monkeypatch, output)
    message = "监控我的自选股，创建 BTC 策略，记住我喜欢 MACD"
    plan = chat._resolve_agent_intent(message, [], {}, "zh-CN")
    assert len(calls) == 1 and plan["source"] == "routing_fallback"
    assert not plan["memory_candidate"] and not plan["should_execute"]
    assert not plan["entities"]["watchlist_scan"]
    ctx = {"user_message": message, "agent_intent": plan}
    assert chat._enrich_context(ctx) == ctx


def test_unsupported_watchlist_scope_cannot_broaden_the_request(monkeypatch):
    message = "Screen my watchlist only on an unsupported market"
    raw = {
        "intent": "market_analysis",
        "workflow": "research",
        "entities": {"watchlist_scan": True, "watchlist_markets": ["invalid"]},
    }
    plan = chat._normalize_agent_intent(raw, message, False, {}, "en")
    assert plan["required_missing"] == ["watchlist_markets"]
    ctx = {"user_message": message, "agent_intent": plan}
    assert chat._enrich_context(ctx) == ctx


def test_pending_monitor_revisions_are_transmitted_without_guessing_channels(monkeypatch):
    calls = _router(
        monkeypatch,
        {
            "intent": "monitor_setup",
            "workflow": "scheduled_analysis",
            "entities": {"interval_min": 30, "record_only": True, "notify_channels": ["email"]},
        },
    )
    ctx = {"agent_task": {"type": "monitor_setup", "interval_min": 60, "notify_channels": ["telegram"]}}
    plan = chat._resolve_agent_intent("Solo registrar cada media hora, sin email.", [], ctx, "es")
    assert calls[0]["pending_monitor"]["notify_channels"] == ["telegram"]
    assert plan["entities"]["interval_min"] == 30
    assert plan["entities"]["record_only"] and plan["entities"]["notify_channels"] == []


def test_history_text_does_not_override_verified_session_target():
    ctx = {
        "market": "Crypto",
        "symbol": "ETH/USDT",
        "_routing_target": {"market": "USStock", "symbol": "AAPL"},
        "_routing_history": [{"role": "user", "content": "Not TSLA"}],
    }
    ctx["agent_intent"] = chat._normalize_agent_intent(
        {"intent": "general", "entities": {"target_mentions": []}}, "¿Y ayer?", False, ctx, "es"
    )
    assert chat._research_targets("¿Y ayer?", ctx)[0]["symbol"] == "AAPL"


def test_tool_selection_uses_enabled_ids_and_never_intent_fragments(monkeypatch):
    calls = _router(
        monkeypatch,
        {
            "intent": "market_analysis",
            "workflow": "research",
            "tool_ids": ["technical_analysis.compute", "analysis", None, "technical_analysis.compute", "unknown"],
        },
    )
    plan = chat._resolve_agent_intent("기술적 분석만 해주세요", [], {}, "ko-KR")
    assert "technical_analysis.compute" in calls[0]["available_tool_ids"]
    assert plan["tool_ids"] == ["technical_analysis.compute"]
    prompt = chat.build_tool_prompt("en-US", plan["tool_ids"])
    assert "technical_analysis.compute" in prompt
    assert "scheduled_analysis.create" not in prompt
    assert not chat._reply_actions([{"type": "create_monitor_task"}], plan)


def test_only_a_monitor_plan_can_show_a_complete_monitor_draft():
    monitor = {"intent": "monitor_setup", "workflow": "scheduled_analysis"}
    draft = {"type": "create_monitor_task", "payload": {"target": {"symbol": "AAPL"}}}
    assert chat._reply_actions([draft, {"type": "agent_usage"}], monitor) == [draft]
    assert not chat._reply_actions([draft], dict(monitor, required_missing=["symbol"]))
    assert not chat._reply_actions([draft], dict(monitor, workflow="chat"))


def test_knowledge_discards_watchlist_and_tool_hints_and_unquoted_memory():
    plan = chat._normalize_agent_intent(
        {
            "intent": "general",
            "workflow": "chat",
            "research_request": {"answer_mode": "knowledge"},
            "entities": {"watchlist_scan": True, "research_domains": ["news"]},
            "tool_ids": ["watchlist.add"],
            "memory_candidate": {"category": "constraint", "content": "never use MACD"},
        },
        "¿Cómo funciona una lista de seguimiento?",
        False,
        {},
        "es-ES",
    )
    assert not plan["entities"]["watchlist_scan"]
    assert not plan["entities"]["research_domains"] and not plan["tool_ids"]
    assert not plan["memory_candidate"]


def test_locale_and_saved_memory_recall_are_not_limited_to_english_and_chinese():
    assert chat._agent_response_language_name("es-ES") == "es-es"
    memories = [{"content": "資産"}, {"content": "волатильность"}]
    assert chat.select_relevant_memories(memories, "Волатильность", {}, limit=1) == [memories[1]]


def test_default_diagnosis_does_not_restore_excluded_metrics():
    hints = {"market_task": "market_diagnosis", "excluded_metrics": ["macd", "rsi14", "unknown", []]}
    plan = build_market_query_plan("诊断一下，不看 MACD 和 RSI", {}, [], hints)
    assert "trend" in plan["metrics"]
    assert not {"macd", "rsi14"}.intersection(plan["metrics"])
    assert plan["excluded_metrics"] == ["macd", "rsi14"]
    hints["metrics"] = ["rsi14", "ema20"]
    explicit = build_market_query_plan("不看 RSI，只要 EMA20", {}, [], hints)
    assert explicit["metrics"] == ["ema20"]
    plain = build_market_query_plan("EMA20", {}, [], {"metrics": ["ema20"], "market_task": "market_diagnosis"})
    assert chat._comparison_cache_key([], {"market_query_plan": explicit}) != chat._comparison_cache_key(
        [], {"market_query_plan": plain}
    )


def test_contradictory_quote_plan_requests_clarification_before_fetching():
    plan = chat._normalize_agent_intent(
        {
            "intent": "market_analysis",
            "workflow": "research",
            "entities": {"market_task": "quote", "excluded_metrics": ["price"], "needs_live_price": True},
        },
        "No price please",
        False,
        {},
        "en-US",
    )
    assert plan["required_missing"] == ["market_task"]
    assert not plan["entities"]["needs_live_price"]
    ctx = {"user_message": "No price please", "agent_intent": plan}
    assert chat._enrich_context(ctx) == ctx


def test_comparison_does_not_lose_periods_when_analysis_list_is_empty():
    message = "AAPLの週足と日足でRSIだけを比較。MACDは不要。"
    raw = {
        "intent": "market_analysis",
        "workflow": "research",
        "entities": {
            "market_task": "comparison", "metrics": ["rsi"], "excluded_metrics": ["macd"],
            "timeframes": ["1W", "1D"], "analysis_timeframes": [],
        },
        "research_request": {"answer_mode": "research"},
    }
    ctx = {"timeframe": "15m"}
    plan = chat._normalize_agent_intent(raw, message, False, ctx, "ja-JP")
    query = build_market_query_plan(message, ctx, [], plan["entities"])
    assert query["timeframes"] == ["1W", "1D"]
    assert query["metrics"] == ["rsi14"]
    raw["entities"]["analysis_timeframes"] = ["4H"]
    plan = chat._normalize_agent_intent(raw, message, False, ctx, "ja-JP")
    assert plan["entities"]["analysis_timeframes"] == ["4H"]


def test_rejected_factor_alias_cannot_reappear_in_broad_diagnosis():
    fields = {"market_task": "market_diagnosis", "excluded_metrics": ["rsi", "macd", "rsi14"]}
    q = build_market_query_plan("TSLA", {}, [], fields)
    assert q["excluded_metrics"] == ["rsi14", "macd"]
    assert not {"rsi14", "macd"}.intersection(q["metrics"])


@pytest.mark.parametrize("mobile", [True, False])
def test_watchlist_selection_reaches_only_requested_market(monkeypatch, mobile):
    from flask import Flask, g

    calls = _router(monkeypatch, {
        "intent": "opportunity_radar", "workflow": "research", "simple_read": "movers",
        "entities": {"watchlist_scan": True, "watchlist_markets": ["USStock"], "research_domains": ["price"]},
        "research_request": {"answer_mode": "research"},
    })
    scans = []

    def screen(uid, markets):
        scans.append((uid, markets))
        return {"status": "ok", "shortlist": []}

    monkeypatch.setattr(chat, "screen_watchlist", screen)
    msg = "Die stärksten Kursbewegungen meiner US-Aktien, keine Kryptowährungen."
    ctx = {"mobile": mobile, "user_message": msg}
    with Flask(__name__).app_context():
        g.user_id = 45
        ctx["agent_intent"] = chat._get_or_classify_agent_intent(msg, [], ctx, "de-DE")
        result = chat._enrich_context(ctx)
    assert len(calls) == 1
    assert scans == [(45, ["USStock"])]
    assert result["research_context"]["tool_executions"][0]["tool"] == "watchlist.screen"


@pytest.mark.parametrize("mentions,expected", [
    (["BTC/USDT"], "BTC/USDT"),
    (["BTC/USDT", "ETH/USDT"], ""),
    (["SOL/USDT"], ""),
    (["BTC"], ""),
])
def test_strategy_pair_must_be_one_exact_model_mention(mentions, expected):
    raw = {"intent": "strategy_build", "workflow": "script_strategy", "should_execute": True,
           "entities": {"market": "Crypto", "target_mentions": mentions}}
    ctx = {"market": "Crypto", "symbol": "DOGE/USDT", "instrument_id": "DOGEUSDT"}
    message = "不看 ETH/USDT，生成 BTC/USDT 现货策略"
    # Invalid mentions cannot silently replace an explicit target with a chart selection.
    plan = chat._normalize_agent_intent(raw, message, False, ctx, "zh-CN")
    assert plan["entities"]["symbol"] == expected
    assert not plan["entities"]["instrument_id"]
    assert plan["should_execute"] is bool(expected)


def test_sparse_chat_is_local_without_downgrading_live_requests():
    raw = {"intent": "general", "workflow": "chat", "research_request": {"answer_mode": ""}}
    plan = chat._normalize_agent_intent(raw, "Explique seulement.", False, {}, "fr")
    assert plan["research_request"]["answer_mode"] == "knowledge"
    assert raw["research_request"]["answer_mode"] == ""
    raw["entities"] = {"market_task": "quote", "needs_live_price": True, "research_domains": ["price"]}
    plan = chat._normalize_agent_intent(raw, "ETH/USDT", False, {}, "es")
    assert plan["research_request"]["answer_mode"] != "knowledge"
    assert plan["entities"]["research_domains"] == ["price"]


@pytest.mark.parametrize("scope", [None, "current_turn", "future_turns"])
def test_memory_requires_explicit_future_scope_and_verbatim_text(scope):
    message = "В следующих беседах отвечай кратко."
    raw = {"intent": "general", "workflow": "chat", "memory_candidate": {
        "category": "preference", "content": message, "scope": scope,
    }}
    plan = chat._normalize_agent_intent(raw, message, False, {}, "ru")
    assert bool(plan["memory_candidate"]) is (scope == "future_turns")
    assert not chat._normalize_agent_intent(raw, "Привет!", False, {}, "ru")["memory_candidate"]
