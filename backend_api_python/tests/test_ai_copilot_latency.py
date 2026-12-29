from contextlib import contextmanager
import inspect
import json
from threading import Barrier

from flask import Flask, g
import pytest

from app.routes import ai_chat


@pytest.fixture
def stream_harness(monkeypatch):
    state = {
        "connections": 0, "events": [], "classifications": 0,
        "real_classifier": ai_chat._classify_agent_intent, "real_enrich": ai_chat._enrich_context,
    }

    class Cursor:
        rowcount = 1

        def execute(self, *args):
            pass

        def close(self):
            pass

    class Database:
        def cursor(self):
            return Cursor()

        def commit(self):
            state["events"].append("commit")

    @contextmanager
    def connection():
        state["connections"] += 1
        try:
            yield Database()
        finally:
            state["connections"] -= 1

    def classify(*args):
        assert state["connections"] == 0
        state["classifications"] += 1
        return {"intent": "market_analysis", "should_execute": False}

    def enrich(context, **kwargs):
        assert state["connections"] == 0
        state["events"].append("enrich")
        return context

    def provider(*args, **kwargs):
        assert state["connections"] == 0
        state["events"].append("provider")
        yield "delta", {"text": "answer"}
        assert state["connections"] == 0

    def insert(cur, **kwargs):
        state["events"].append(kwargs["role"])
        state.setdefault("saved", []).append(kwargs)
        return len(state["events"])

    monkeypatch.setattr(ai_chat, "get_db_connection", connection)
    monkeypatch.setattr(ai_chat, "_ensure_tables", lambda cur: None)
    monkeypatch.setattr(ai_chat, "_create_session", lambda *args: 3)
    monkeypatch.setattr(ai_chat, "_insert_message", insert)
    monkeypatch.setattr(ai_chat, "_classify_agent_intent", classify)
    monkeypatch.setattr(ai_chat, "_enrich_context", enrich)
    monkeypatch.setattr(ai_chat, "_agent_usage_action", lambda *args: None)
    monkeypatch.setattr(ai_chat, "_record_research_tool_calls", lambda *args: None)
    monkeypatch.setattr(ai_chat, "_load_recent_messages", lambda *args, **kwargs: [{"role": "user", "content": "question"}])
    monkeypatch.setattr(ai_chat, "store_get_session_summary", lambda *args, **kwargs: {})
    monkeypatch.setattr(ai_chat, "_load_report_routing_context", lambda *args, **kwargs: [])
    monkeypatch.setattr(ai_chat, "_prepare_server_context", lambda *args, **kwargs: (kwargs["client_context"], {}))
    monkeypatch.setattr(ai_chat, "_build_llm_messages", lambda *args, **kwargs: ([{"role": "user", "content": "question"}], {}))
    monkeypatch.setattr(ai_chat, "store_insert_request_usage", lambda *args, **kwargs: 1)
    monkeypatch.setattr(ai_chat, "store_update_request_usage", lambda *args, **kwargs: None)
    monkeypatch.setattr(ai_chat, "_stream_llm_with_recovery", provider)
    monkeypatch.setattr(ai_chat, "_detect_memory_candidates", lambda *args: [])
    app = Flask(__name__)

    @contextmanager
    def stream(context=None, extra=None):
        with app.test_request_context("/api/ai/chat/message/stream", method="POST", json={
            "message": "Analyze SPCX trend and liquidity.", "context": context or {}, "language": "en-US", **(extra or {}),
        }):
            g.user_id = 7
            response = inspect.unwrap(ai_chat.chat_message_stream)()
            try:
                yield iter(response.response)
            finally:
                response.close()

    def sync(extra=None):
        with app.test_request_context("/api/ai/chat/message", method="POST", json={
            "message": "Who is TSLA's CEO?", "language": "en-US", **(extra or {}),
        }):
            g.user_id = 7
            return inspect.unwrap(ai_chat.chat_message)()

    state["sync"] = sync

    return state, stream


def test_stream_accepts_before_slow_work_and_releases_database_during_io(stream_harness):
    state, stream = stream_harness
    with stream() as events:
        assert "event: accepted" in next(events)
        assert state["events"] == ["user", "commit"]
        assert state["connections"] == 0
        assert state["classifications"] == 0
        rest = list(events)
    assert any("event: delta" in event for event in rest)
    assert "event: done" in rest[-1]
    assert state["classifications"] == 1
    assert state["events"].count("user") == 1
    assert state["events"].count("assistant") == 1
    assert state["connections"] == 0


@pytest.mark.parametrize("stop_after", ["accepted", "meta", "delta", "done"])
def test_browser_disconnect_finalizes_once_and_keeps_only_generated_deltas(stream_harness, monkeypatch, stop_after):
    state, stream = stream_harness
    updates = []
    monkeypatch.setattr(ai_chat, "store_update_request_usage", lambda *args, **kw: updates.append(kw["finish_reason"]))
    with stream() as events:
        for event in events:
            if event.startswith(f"event: {stop_after}\n"):
                break
        else:
            pytest.fail("Expected stream stage never arrived")
    assert updates == ["stop" if stop_after == "done" else "disconnected"]
    replies = [row for row in state["saved"] if row["role"] == "assistant"]
    if stop_after in {"delta", "done"}:
        assert len(replies) == 1
        assert replies[0]["content"] == "answer"
        assert (replies[0]["intent"] == "interrupted") == (stop_after == "delta")
    else:
        assert not replies
    assert state["connections"] == 0


@pytest.mark.parametrize("kind", ["insufficient_credits", "timeout", "rate_limit_exceeded"])
def test_preparation_failure_records_safe_reason_after_acceptance(stream_harness, monkeypatch, kind):
    state, stream = stream_harness
    updates = []

    def fail(*args, **kwargs):
        if kind == "insufficient_credits":
            raise ai_chat.MeteringError(kind)
        if kind == "timeout":
            raise TimeoutError("secret-data")
        raise ai_chat.LLMAPIError("secret-data", status_code=429, error_type=kind)

    monkeypatch.setattr(ai_chat, "_enrich_context", fail)
    monkeypatch.setattr(ai_chat, "store_update_request_usage", lambda *args, **kw: updates.append(kw["finish_reason"]))
    with stream() as events:
        frames = list(events)
    assert frames[0].startswith("event: accepted")
    assert updates == [kind]
    assert json.loads(frames[-1].splitlines()[1][6:])["error_code"] == kind
    assert "secret-data" not in "".join(frames)
    assert "provider" not in state["events"]


def test_empty_stream_does_not_persist_a_successful_answer(stream_harness, monkeypatch):
    state, stream = stream_harness
    usage = []
    monkeypatch.setattr(ai_chat, "_stream_llm_with_recovery", lambda *a, **k: iter(()))
    monkeypatch.setattr(ai_chat, "store_update_request_usage", lambda *a, **k: usage.append(k))

    with stream() as events:
        frames = list(events)

    assert not any("event: done" in event for event in frames)
    assert "event: error" in frames[-1]
    assert '"error_type":"empty_response"' in frames[-1]
    assert "assistant" not in state["events"]
    assert usage == [{"finish_reason": "empty_response"}]


@pytest.mark.parametrize('transport', ['stream', 'json'])
def test_platform_agent_runs_in_the_original_chat_without_generic_generation(stream_harness, monkeypatch, transport):
    from app.services.copilot_agent import chat_bridge
    state, stream = stream_harness
    monkeypatch.setattr(ai_chat, '_get_or_classify_agent_intent', lambda *args: {'workflow': 'platform_agent'})
    calls = []

    selection = {'market': 'Crypto', 'symbol': 'BTC/USDT', 'holding_scope': 'paper', 'market_type': 'swap',
                 'quantity': 99, 'user_id': 8, 'account': 'private'}

    def start(uid, sid, message_id, goal, language, model, reasoning, *, holding, review_scope):
        assert state['connections'] == 0
        assert review_scope is None
        assert holding == dict(market='Crypto', symbol='BTC/USDT', scope='paper', market_type='swap')
        calls.append((uid, sid, message_id))
        return {'session_id': sid, 'message_id': 99, 'intent': 'platform_agent',
                'reply': 'Checking records', 'actions': [chat_bridge.action('fixture-task')]}

    monkeypatch.setattr(chat_bridge, 'start', start)
    if transport == 'stream':
        with stream(selection) as events:
            output = list(events)
        assert 'event: accepted' in output[0]
        assert 'event: done' in output[-1] and 'fixture-task' in output[-1]
    else:
        output = state['sync']({'context': selection}).get_json()
        assert output['data']['actions'][0]['payload']['task_id'] == 'fixture-task'
    assert len(calls) == 1 and calls[0][:2] == (7, 3)
    assert 'enrich' not in state['events'] and 'provider' not in state['events']
    assert state['events'].count('user') == 1


@pytest.mark.parametrize("transport", ["stream", "json"])
def test_portfolio_review_routes_without_paid_classification(stream_harness, monkeypatch, transport):
    from app.services.copilot_agent import chat_bridge, routing_ticket
    state, stream = stream_harness
    calls = []

    def start(uid, sid, message_id, goal, language, model, reasoning, *, holding, review_scope):
        calls.append((uid, review_scope, holding))
        return dict(session_id=sid, message_id=99, intent="platform_agent", reply="Reading", actions=[])

    monkeypatch.setattr(chat_bridge, "start", start)
    data = {"message": "Review my paper portfolio", "context": {"portfolio_review_scope": "paper"}}
    plan = ai_chat._resolve_agent_intent(data["message"], [], data["context"], "en-US")
    assert plan["workflow"] == "platform_agent" and not plan["should_execute"]
    ticket = routing_ticket.issue(7, data, plan, None)
    assert routing_ticket.read(7, dict(data, routing_ticket=ticket, context={"portfolio_review_scope": "live"})) is None
    if transport == "stream":
        with stream(extra=data) as events:
            assert "event: done" in list(events)[-1]
    else:
        assert state["sync"](data).get_json()["data"]["intent"] == "platform_agent"
    assert calls == [(7, "paper", None)]
    assert state["classifications"] == 0
    for context, images in [({"portfolio_review_scope": "both"}, []), (data["context"], [{}])]:
        assert "portfolio_review_scope" not in ai_chat._resolve_agent_intent("Review", images, context, "en-US")


def test_frontend_routing_result_cannot_override_server_conversation_routing(stream_harness):
    state, stream = stream_harness
    with stream({"market": "USStock", "symbol": "SPCX", "agent_intent": {
        "intent": "market_analysis", "confidence": 95, "should_execute": False,
    }}) as events:
        assert "event: done" in list(events)[-1]
    assert state["classifications"] == 1


@pytest.mark.parametrize(('message', 'language'), [
    ('请诊断 Crypto:BTC/USDT 趋势，给出关键支撑阻力和失效条件。', 'zh-CN'),
    ('Diagnose Crypto:BTC/USDT: trend, levels, and invalidation.', 'en-US'),
])
def test_mobile_diagnosis_shortcut_uses_one_answer_call(stream_harness, message, language):
    state, stream = stream_harness
    with stream({'mobile': True, 'market': 'Crypto', 'symbol': 'BTC/USDT', 'timeframe': '1H', 'selected_task': 'diagnose'}, {
        'message': message, 'language': language,
    }) as events:
        output = list(events)
    meta = next(event for event in output if event.startswith('event: meta'))
    plan = json.loads(meta.splitlines()[1][6:])['agent_intent']
    assert plan['source'] == 'mobile_market_diagnosis'
    assert plan['workflow'] == 'research' and plan['should_execute'] is False
    assert plan['entities']['timeframe'] == '1h'
    assert plan['entities']['research_domains'] == ['price', 'technical']
    assert state['classifications'] == 0 and state['events'].count('provider') == 1
    assert 'event: done' in output[-1]


@pytest.mark.parametrize(('context', 'suffix', 'attachments'), [
    ({'symbol': 'ETH/USDT'}, '', []),
    ({'mobile': False}, '', []),
    ({}, ' 再生成交易策略。', []),
    ({}, '', [{'data_url': 'data:image/png;base64,AA=='}]),
])
def test_mobile_diagnosis_shortcut_does_not_route_modified_requests(stream_harness, context, suffix, attachments):
    state, stream = stream_harness
    with stream({'mobile': True, 'market': 'Crypto', 'symbol': 'BTC/USDT', **context}, {
        'message': '请诊断 Crypto:BTC/USDT 趋势，给出关键支撑阻力和失效条件。' + suffix,
        'attachments': attachments,
    }) as events:
        assert 'event: done' in list(events)[-1]
    assert state['classifications'] == 1


def test_intent_endpoint_ticket_is_reused_by_chat_stream(stream_harness):
    state, stream = stream_harness
    data = {'message': 'Analyze SPCX trend and liquidity.', 'language': 'en-US'}
    app = Flask(__name__)
    with app.test_request_context('/api/ai/agent/intent', method='POST', json=data):
        g.user_id = 7
        plan = inspect.unwrap(ai_chat.agent_intent)().get_json()['data']
    assert state['classifications'] == 1
    with stream(extra={'routing_ticket': plan['routing_ticket']}) as events:
        assert 'event: done' in list(events)[-1]
    assert state['classifications'] == 1


@pytest.mark.parametrize('raw', [
    {'intent': 'general', 'report': 'Analysis failed: private provider error'},
    {'intent': 'general', 'report': 'Failed to parse analysis result JSON.'},
    {'workflow': 'chat', 'should_execute': False},
    {'intent': ['general']},
    {'intent': 'unsupported', 'workflow': 'platform_agent', 'should_execute': True},
    {}, [],
])
def test_invalid_router_output_never_becomes_a_successful_chat_plan(monkeypatch, raw):
    from types import SimpleNamespace
    monkeypatch.setattr(ai_chat, 'LLMService', lambda: SimpleNamespace(safe_call_llm=lambda *a, **k: raw))
    with pytest.raises(ai_chat.AgentRoutingUnavailable, match='researchTask.routingUnavailable'):
        ai_chat._classify_agent_intent('Compare saved backtests', [], {}, 'en-US')


def test_router_sends_plan_example_and_handles_optional_model_output(monkeypatch):
    import json
    from types import SimpleNamespace

    def complete(system_prompt, user_prompt, default_structure, *, timeout_seconds, raise_call_errors):
        assert raise_call_errors is True
        example = json.loads(system_prompt.rsplit('\n', 1)[1])
        assert example['intent'] == 'general'
        assert example['workflow'] == 'chat'
        assert example['should_execute'] is False
        assert json.loads(user_prompt)['message'] == '你好'
        return {
            'intent': 'general',
            'workflow': 'chat',
            'should_execute': 'false',
            'confidence': 'very high',
            'entities': {'metrics': 1, 'analysis_timeframes': 2},
            'research_request': {'answer_mode': 'knowledge'},
        }

    monkeypatch.setattr(ai_chat, 'LLMService', lambda: SimpleNamespace(safe_call_llm=complete))
    plan = ai_chat._classify_agent_intent('你好', [], {}, 'zh-CN')
    assert plan['workflow'] == 'chat'
    assert plan['should_execute'] is False
    assert plan['confidence'] == 50
    assert plan['entities']['metrics'] == []
    assert plan['entities']['analysis_timeframes'] == []


def test_terminal_router_failure_endpoint_does_not_issue_a_ticket(monkeypatch):
    def fail(*args):
        raise ai_chat.AgentRoutingUnavailable('researchTask.routingUnavailable') from ai_chat.LLMAPIError(
            'Forbidden', status_code=403,
        )
    monkeypatch.setattr(ai_chat, '_classify_agent_intent', fail)
    app = Flask(__name__)
    with app.test_request_context('/api/ai/agent/intent', method='POST', json={'message': 'Compare runs'}):
        g.user_id = 7
        response, status = inspect.unwrap(ai_chat.agent_intent)()
    assert status == 503
    body = response.get_json()
    assert body['data'] is None
    assert body['error_code'] == 'researchTask.routingUnavailable'
    assert 'routing_ticket' not in str(body)


@pytest.mark.parametrize('code,status', [('meter_budget_exceeded', 409), ('insufficient_credits', 402)])
def test_router_forwards_metering_rejection_without_issuing_a_ticket(monkeypatch, code, status):
    from app.services import ai_token_meter
    details = {'required_credits': '150.000000', 'remaining_credits': '50.000000'}
    receipt = {'charged_credits': 2.5}

    def reject(*args):
        raise ai_chat.MeteringError(code, details)

    monkeypatch.setattr(ai_chat, '_classify_agent_intent', reject)
    monkeypatch.setattr(ai_token_meter, 'current_receipt', lambda: receipt)
    app = Flask(__name__)
    with app.test_request_context('/api/ai/agent/intent', method='POST', json={'message': 'Analyze this stock'}):
        g.user_id = 7
        response, result_status = inspect.unwrap(ai_chat.agent_intent)()
    assert result_status == status
    assert response.get_json() == {
        'code': 0, 'msg': code, 'error_code': code, 'data': None, 'ai_usage': receipt,
        'details': details if code == 'meter_budget_exceeded' else None,
    }


@pytest.mark.parametrize('transport', ['stream', 'json'])
@pytest.mark.parametrize('status,kind', [(403, 'authentication'), (429, 'rate_limit_exceeded'),
                                         (400, 'content_policy_violation'), (502, 'payment_required')])
def test_chat_terminal_router_failure_stops_before_answer(stream_harness, monkeypatch, transport, status, kind):
    state, stream = stream_harness
    def fail(*args):
        raise ai_chat.AgentRoutingUnavailable('researchTask.routingUnavailable') from ai_chat.LLMAPIError(
            'Provider rejected the request', status_code=status, error_type=kind,
        )
    monkeypatch.setattr(ai_chat, '_classify_agent_intent', fail)
    if transport == 'stream':
        with stream() as events:
            output = list(events)
        assert 'event: error' in output[-1]
        assert json.loads(output[-1].splitlines()[1][6:])['error_type'] == 'routing_unavailable'
    else:
        response, http_status = state['sync']()
        assert http_status == 503
        assert response.get_json()['error_code'] == 'researchTask.routingUnavailable'
    assert 'provider' not in state['events']
    assert 'enrich' not in state['events']


def test_mobile_malformed_router_reply_never_guesses_a_research_target(stream_harness, monkeypatch):
    state, stream = stream_harness
    service = ai_chat.LLMService()
    calls = []
    snapshots = []

    def route(messages, **options):
        calls.append(json.loads(messages[-1]['content'])['message'])
        return 'A non-JSON classification'

    def snapshot(candidate, options):
        assert options['include_price'] is True
        snapshots.append((candidate['market'], candidate['symbol']))
        return {'symbol': candidate['symbol']}

    monkeypatch.setattr(service, 'call_llm_api', route)
    monkeypatch.setattr(ai_chat, 'LLMService', lambda: service)
    monkeypatch.setattr(ai_chat, '_classify_agent_intent', state['real_classifier'])
    monkeypatch.setattr(ai_chat, '_enrich_context', state['real_enrich'])
    monkeypatch.setattr(ai_chat, '_snapshot_for_candidate', snapshot)
    monkeypatch.setattr(ai_chat, '_build_research_context', lambda *args, **kwargs: {})
    with stream({'mobile': True, 'market': 'Crypto', 'symbol': 'ETH/USDT', 'timeframe': '1h'}, {
        'message': '你分析一下btc', 'language': 'zh-CN', 'model': 'deepseek-ai/deepseek-v4-flash',
    }) as events:
        output = list(events)
    meta = next(json.loads(event.splitlines()[1][6:]) for event in output if event.startswith('event: meta\n'))
    assert meta['agent_intent']['source'] == 'routing_fallback'
    assert meta['agent_intent']['workflow'] == 'chat'
    assert not meta['agent_intent']['should_execute']
    assert snapshots == []
    assert calls == ['你分析一下btc']
    assert state['events'].count('provider') == 1
    assert output[-1].startswith('event: done\n')


def test_desktop_uses_fallback_ticket_and_preserves_routing_usage(stream_harness, monkeypatch):
    from app.services import ai_token_meter

    state, stream = stream_harness
    receipt = {'charged_credits': 0.22}
    calls = []

    def fail(*args):
        calls.append(args[0])
        raise ai_chat.AgentRoutingUnavailable('researchTask.routingUnavailable')

    monkeypatch.setattr(ai_chat, '_classify_agent_intent', fail)
    monkeypatch.setattr(ai_token_meter, 'current_receipt', lambda: receipt)
    data = {'message': '你好', 'language': 'zh-CN'}
    app = Flask(__name__)
    with app.test_request_context('/api/ai/agent/intent', method='POST', json=data):
        g.user_id = 7
        plan = inspect.unwrap(ai_chat.agent_intent)().get_json()['data']
    assert plan['workflow'] == 'chat'
    assert plan['research_request']['answer_mode'] == 'knowledge'
    with stream(extra={**data, 'routing_ticket': plan['routing_ticket']}) as events:
        assert list(events)[-1].startswith('event: done\n')
        assert g.ai_routing_usage == receipt
    assert calls == ['你好']
    assert state['events'].count('provider') == 1


def test_json_chat_answers_in_plain_text_if_routing_times_out(stream_harness, monkeypatch):
    state, _ = stream_harness
    service = ai_chat.LLMService()
    calls = []

    def call(messages, **options):
        calls.append(options)
        if len(calls) == 1:
            raise ai_chat.requests.Timeout('routing took too long')
        return 'Drawdown measures the decline from a portfolio peak.'

    monkeypatch.setattr(service, 'call_llm_api', call)
    monkeypatch.setattr(ai_chat, 'LLMService', lambda: service)
    monkeypatch.setattr(ai_chat, '_classify_agent_intent', state['real_classifier'])
    response = state['sync']({'message': 'Explain drawdown.'}).get_json()['data']
    assert len(calls) == 2 and calls[-1]['use_json_mode'] is False
    assert response['agent_intent']['workflow'] == 'chat'
    assert response['reply'].startswith('Drawdown measures')
    assert response['actions'] == []


def test_grounded_chart_correction_replaces_stream_instead_of_appending_broken_suffix(stream_harness, monkeypatch):
    _, stream = stream_harness
    monkeypatch.setattr(ai_chat, "_ensure_grounded_research_chart", lambda answer, context: "corrected chart")
    with stream() as events:
        result = list(events)
    assert any('event: replace' in event and 'corrected chart' in event for event in result)
    assert 'event: done' in result[-1]


def test_sync_research_and_generation_release_database_connections(stream_harness, monkeypatch):
    from types import SimpleNamespace
    state, _ = stream_harness
    def respond(*args, **kwargs):
        assert state["connections"] == 0
        return '{"answer":"Grounded answer"}'
    monkeypatch.setattr(ai_chat, "LLMService", lambda: SimpleNamespace(call_llm_api=respond))
    response = state["sync"]()
    assert response.get_json()["data"]["reply"] == "Grounded answer"
    assert state["classifications"] == 1
    assert state["connections"] == 0


def test_sync_billing_rejection_prevents_model_and_research_calls(stream_harness, monkeypatch):
    state, _ = stream_harness
    def reject(*args):
        raise ai_chat.MeteringError('insufficient_credits')
    monkeypatch.setattr(ai_chat, "_get_or_classify_agent_intent", reject)
    _, code = state["sync"]()
    assert code == 402
    assert state["classifications"] == 0
    assert "enrich" not in state["events"]


def test_billing_rejection_stops_before_research_or_model_work(stream_harness, monkeypatch):
    state, stream = stream_harness
    def reject(*args):
        raise ai_chat.MeteringError('insufficient_credits')
    monkeypatch.setattr(ai_chat, "_get_or_classify_agent_intent", reject)
    with stream() as events:
        result = list(events)
    assert "event: accepted" in result[0]
    assert "event: error" in result[1]
    assert "enrich" not in state["events"]
    assert "provider" not in state["events"]
    assert state["classifications"] == 0


def test_research_failure_is_reported_after_acceptance_without_resubmission(stream_harness, monkeypatch):
    state, stream = stream_harness

    def fail(*args, **kwargs):
        raise RuntimeError("data lookup failed")

    monkeypatch.setattr(ai_chat, "_enrich_context", fail)
    with stream() as events:
        result = list(events)
    assert "event: accepted" in result[0]
    assert "event: error" in result[-1]
    assert state["events"].count("user") == 1
    assert "provider" not in state["events"]
    assert state["connections"] == 0


def test_snapshot_fetches_price_and_requested_timeframes_concurrently(monkeypatch):
    rendezvous = Barrier(3, timeout=3)
    calls = []

    class MarketData:
        def get_realtime_price(self, market, symbol, **kwargs):
            calls.append((market, symbol, "price"))
            rendezvous.wait()
            return {"price": 100, "source": "fixture"}

        def get_kline(self, market, symbol, timeframe, limit, **kwargs):
            calls.append((market, symbol, timeframe))
            rendezvous.wait()
            return [{"time": 1700000000 + i * 3600, "open": 100, "high": 102,
                     "low": 99, "close": 101, "volume": 1000} for i in range(20)]

    monkeypatch.setattr(ai_chat, "KlineService", MarketData)
    snapshot = ai_chat._build_market_snapshot({"market": "USStock", "symbol": "SPCX", "snapshot_timeframes": ["1H", "1D"]})
    assert snapshot["price"]["last"] == 100
    assert list(snapshot["timeframes"]) == ["1H", "1D"]
    assert all(frame["available"] for frame in snapshot["timeframes"].values())
    assert sorted(calls) == [("USStock", "SPCX", item) for item in ["1D", "1H", "price"]]


def test_snapshot_partial_failure_preserves_other_evidence(monkeypatch):
    class MarketData:
        def get_realtime_price(self, *args, **kwargs):
            return {"price": 100}

        def get_kline(self, *args, **kwargs):
            raise RuntimeError("history unavailable")

    monkeypatch.setattr(ai_chat, "KlineService", MarketData)
    snapshot = ai_chat._build_market_snapshot({"market": "USStock", "symbol": "SPCX", "snapshot_timeframes": ["1D"]})
    assert snapshot["price"]["last"] == 100
    assert snapshot["timeframes"]["1D"]["available"] is False
    assert snapshot["timeframes"]["1D"]["error"] == "history unavailable"
