import copy
import time
from unittest.mock import Mock

import pytest

from app.services.copilot_agent.conversation_graph import ConversationGraph
from app.services.copilot_agent.conversation_tools import normalize, ConversationTools


def state():
    return {'task_id': 'fixture', 'user_id': 7, 'version': 1, 'status': 'queued', 'phase': 'decide',
            'deadline': time.time() + 100, 'events': [], 'observations': [], 'rounds': 0,
            'request': {'mode': 'conversation', 'session_id': 8, 'goal': 'Explain SuperTrend losses', 'language': 'en-US'}}


def harness(decisions):
    current = state()
    tools = Mock()
    planner = Mock(side_effect=decisions)

    def checkpoint(value):
        current.clear()
        current.update(copy.deepcopy(value))
        return True

    graph = ConversationGraph(tools, checkpoint, lambda: False, planner)
    return current, tools, planner, graph


def test_strategy_read_uses_saved_schema_and_preserves_redaction(monkeypatch):
    from app.services.copilot_agent import conversation_tools
    from app.services.strategy_params import canonical_strategy_param_schema

    code = """# @param fast_period int 20
# @param slow_period int 50
# @param target_pct float 0.95
def handle_data(context, data):
    fast = context.params.get('fast_period', 20)
    token = context.params.get('private_token', 'hidden-value')
"""
    schema = canonical_strategy_param_schema(code)
    schema['params'].extend([{'name': 'private_token', 'default': 123},
                             {'name': 'notes', 'default': 'hidden-value'}, None])
    service = Mock()
    service.get_source.return_value = {'id': 8, 'name': 'EMA', 'code': code, 'param_schema': schema,
                                       'metadata': {'strategy_manifest': {}}}
    monkeypatch.setattr(conversation_tools, 'get_script_source_service', lambda: service)
    call = {'tool': 'strategy.read', 'arguments': {'source_id': 8}}
    result = ConversationTools().execute(state(), call)['source']
    service.get_source.assert_called_once_with(8, user_id=7)
    assert result['parameters'] == {'fast_period': 20, 'slow_period': 50, 'target_pct': 0.95}
    assert 'fast_period' in result['outline']
    assert 'private_token' not in result['outline'] and 'hidden-value' not in result['outline']


@pytest.mark.parametrize('schema,expected', [
    ({'params': [{'name': 'period', 'default': 20}, {'name': 'offset', 'default': 0}]},
     {'period': 15, 'enabled': False, 'offset': 0}),
    (None, {'period': 15, 'enabled': False}),
])
def test_strategy_read_keeps_explicit_legacy_values(monkeypatch, schema, expected):
    from app.services.copilot_agent import conversation_tools

    service = Mock()
    service.get_source.return_value = {'id': 8, 'name': 'EMA', 'param_schema': schema,
                                       'metadata': {'params': {'period': 15, 'enabled': False}}}
    monkeypatch.setattr(conversation_tools, 'get_script_source_service', lambda: service)
    result = ConversationTools().execute(state(), {'tool': 'strategy.read', 'arguments': {'source_id': 8}})
    assert result['source']['parameters'] == expected


def test_wrapped_lookup_then_plain_markdown_completes_without_retry(monkeypatch):
    from app.services.copilot_agent import conversation_graph
    from app.services import ai_token_meter

    current, tools, _, graph = harness([])
    graph.planner = conversation_graph.decide
    answer = '## Saved strategies\n\nYou have **one** strategy, EMA.'
    replies = iter(['<invoke name="x">\n</invoke>\n{"call":{"tool":"strategy.list","arguments":{}}}', answer])

    def model(*args, **kwargs):
        reply = next(replies)
        ai_token_meter._output_validator.get()(reply)
        return reply

    caller = Mock(side_effect=model)
    monkeypatch.setattr(conversation_graph.LLMService, 'call_llm_api', caller)
    tools.execute.return_value = {'items': [{'id': 8, 'name': 'EMA'}]}
    for _ in range(3):
        graph.run(copy.deepcopy(current))
    assert current['status'] == 'completed' and current['answer'] == answer
    assert caller.call_count == 2
    tools.execute.assert_called_once()


def test_model_selects_reads_then_answers_without_analysis_or_experiment():
    current, tools, planner, graph = harness([
        {'call': {'tool': 'strategy.list', 'arguments': {'query': 'SuperTrend'}}, 'message': 'Finding your strategy'},
        {'call': {'tool': 'backtest.read', 'arguments': {'run_id': 118}}, 'message': 'Reading its evidence'},
        {'answer': 'Costs do not explain the entire loss.'},
    ])
    tools.execute.side_effect = [{'items': [{'id': 149}]}, {'metrics': {'totalReturn': -26.27}}]
    for _ in range(5):
        graph.run(copy.deepcopy(current))
    assert current['status'] == 'completed'
    assert tools.execute.call_count == 2
    assert planner.call_args.args[0]['observations'][-1]['result']['metrics']['totalReturn'] == -26.27
    tools.proposal.assert_not_called()
    tools.poll.assert_not_called()


def test_ambiguous_lookup_can_ask_question_without_starting_work():
    current, tools, _, graph = harness([{'answer': 'Which of the two SuperTrend strategies do you mean?'}])
    graph.run(current.copy())
    assert current['status'] == 'completed'
    tools.execute.assert_not_called()


def test_failed_tool_cannot_be_presented_as_completed():
    current, tools, planner, graph = harness([
        {'call': {'tool': 'backtest.read', 'arguments': {'run_id': 999}}},
        {'answer': 'That saved backtest is unavailable. Please select another.'},
    ])
    tools.execute.side_effect = ValueError('backtestChat.runUnavailable')
    for _ in range(3):
        graph.run(copy.deepcopy(current))
    assert current['status'] == 'attention'
    assert current['error'] == 'researchTask.partial'
    assert current['events'][0]['status'] == 'failed'


def test_reading_a_failed_task_is_a_successful_status_query():
    current, tools, _, graph = harness([
        {'call': {'tool': 'task.status', 'arguments': {'task_id': 'previous'}}},
        {'answer': 'The previous analysis stopped at budget admission.'},
    ])
    tools.execute.return_value = {'status': 'attention', 'task_error': 'researchTask.budgetExceeded',
                                 'events': [{'skill': 'backtest.analyze', 'status': 'failed'}]}
    for _ in range(3):
        graph.run(copy.deepcopy(current))
    assert current['status'] == 'completed'
    assert current['events'][0]['status'] == 'completed'


def test_specialist_budget_failure_stops_without_another_paid_decision():
    current, tools, planner, graph = harness([
        {'call': {'tool': 'backtest.analyze', 'arguments': {'run_id': 118, 'question': 'Why?'}}},
    ])
    graph.run(copy.deepcopy(current))
    tools.execute.side_effect = RuntimeError('meter_budget_exceeded')
    with pytest.raises(RuntimeError, match='meter_budget_exceeded'):
        graph.run(copy.deepcopy(current))
    assert planner.call_count == 1


def test_specialist_low_balance_leaves_evidence_for_final_answer():
    current, tools, planner, graph = harness([
        {'call': {'tool': 'backtest.analyze', 'arguments': {'run_id': 118, 'question': 'Why?'}}},
        {'answer': 'The saved evidence is available but the specialist review stopped.'},
    ])
    tools.execute.side_effect = RuntimeError('insufficient_credits')
    for _ in range(3):
        graph.run(copy.deepcopy(current))
    assert current['status'] == 'attention'
    assert current['answer']
    assert planner.call_args.args[0]['observations'][-1]['result'] == {'error': 'insufficient_credits'}
    tools.execute.assert_called_once()


@pytest.mark.parametrize('message', ['Test period 25.', ''])
def test_experiment_summary_uses_saved_changes_instead_of_planner_text(message):
    call = {'tool': 'backtest.experiment', 'arguments': {'run_id': 118, 'report_id': 5, 'proposal_id': 'p1'}}
    current, tools, _, graph = harness([{'call': call, 'message': message}])
    proposal = {'id': 'p1', 'title': 'Longer trend', 'current': {'period': 20, 'allocation': 0.5},
                'changes': {'period': 30, 'allocation': 0.4}}
    tools.proposal.return_value = copy.deepcopy(proposal)

    graph.run(current.copy())

    assert current['answer'] == 'Longer trend\n`period`: 20 → 30\n`allocation`: 0.5 → 0.4'
    assert current['proposal'] == proposal
    assert current['status'] == 'approval'
    tools.execute.assert_not_called()


def test_experiment_summary_keeps_complete_values_when_title_is_long():
    call = {'tool': 'backtest.experiment', 'arguments': {'run_id': 118, 'report_id': 5, 'proposal_id': 'p1'}}
    current, tools, _, graph = harness([{'call': call}])
    tools.proposal.return_value = {'id': 'p1', 'title': 'x' * 995, 'current': {'filter': False, 'offset': 0},
                                   'changes': {'filter': True, 'offset': 2, 'period': 30}}
    graph.run(current.copy())
    assert current['answer'] == '`filter`: false → true\n`offset`: 0 → 2\n`period`: 30'


def test_other_tools_keep_their_progress_message():
    call = {'tool': 'backtest.read', 'arguments': {'run_id': 118}}
    current, tools, _, graph = harness([{'call': call, 'message': 'Reading backtest #118.'}])
    graph.run(current.copy())
    assert current['answer'] == 'Reading backtest #118.'
    tools.execute.assert_not_called()


def test_experiment_requires_exact_approval_then_returns_result_to_model():
    call = {'tool': 'backtest.experiment', 'arguments': {'run_id': 118, 'report_id': 5, 'proposal_id': 'p1'}}
    current, tools, planner, graph = harness([{'call': call, 'message': 'Test ATR 2'}, {'answer': 'Reject this adjustment: drawdown increased.'}])
    tools.proposal.return_value = {'id': 'p1', 'changes': {'atr_multiplier': 2}}
    graph.run(current.copy())
    assert current['status'] == 'approval'
    assert current['approval_token']
    graph.run(current.copy())
    tools.execute.assert_not_called()
    current.update(approved_call=call, status='running')
    tools.execute.return_value = {'job_id': 'job-1'}
    graph.run(current.copy())
    assert current['phase'] == 'await_result'
    tools.poll.return_value = {'status': 'running', 'progress': {'phase': 'evaluating'}}
    graph.run(current.copy())
    assert planner.call_count == 1
    tools.poll.return_value = {'status': 'succeeded', 'result': {'kind': 'backtest_research', 'originalRunId': 118,
        'sourceId': 197, 'comparison': {'drawdownDelta': 3}, 'validationScope': 'retrospective'}}
    graph.run(current.copy())
    assert current['phase'] == 'decide'
    graph.run(current.copy())
    assert current['status'] == 'completed'
    assert 'Reject' in current['answer']
    tools.execute.assert_called_once()


def test_uncertain_paid_call_is_not_repeated_on_recovery():
    current, tools, planner, graph = harness([])
    current['inference_started'] = 'decide'
    graph.run(current.copy())
    assert current['status'] == 'attention'
    planner.assert_not_called()
    tools.execute.assert_not_called()


@pytest.mark.parametrize('call', [
    {'tool': 'trade.start', 'arguments': {}},
    {'tool': 'backtest.read', 'arguments': {'run_id': True}},
    {'tool': 'backtest.read', 'arguments': {'run_id': 5, 'user_id': 999}},
    {'tool': 'backtest.experiment', 'arguments': {'run_id': 1, 'report_id': 2, 'proposal_id': 'p1', 'approved': True}},
])
def test_tools_reject_unregistered_actions_and_forged_authority(call):
    with pytest.raises(ValueError):
        normalize(call)


@pytest.mark.parametrize('tool', ['["backtest.read"]', '{"name":"backtest.read"}'])
def test_model_tool_name_must_be_a_string(tool):
    from app.services.copilot_agent.conversation_graph import parse_decision

    with pytest.raises(ValueError, match='invalid_model_response'):
        parse_decision('{"call":{"tool":' + tool + ',"arguments":{"run_id":1}}}')


def test_tenant_identity_is_server_bound_for_reads(monkeypatch):
    from app.services.copilot_agent import conversation_tools as module
    owned = Mock(side_effect=ValueError('backtestChat.runUnavailable'))
    monkeypatch.setattr(module.BacktestReviewService, 'owned_run', owned)
    with pytest.raises(ValueError):
        ConversationTools().execute(state(), normalize({'tool': 'backtest.read', 'arguments': {'run_id': 999}}))
    owned.assert_called_once_with(7, 999)


def test_router_keeps_existing_strategy_tasks_in_main_conversation():
    from app.routes.ai_chat import _normalize_agent_intent
    result = _normalize_agent_intent({'workflow': 'platform_agent', 'intent': 'backtest', 'should_execute': True},
                                     'Explain my SuperTrend losses', False, {}, 'en-US')
    assert result['workflow'] == 'platform_agent'
    assert 'symbol' not in result['required_missing']


def test_budget_bound_preserves_stable_model_prefix(monkeypatch):
    from app.services.copilot_agent import conversation_graph as module
    caller = Mock(return_value='{"answer":"done"}')
    monkeypatch.setattr(module.LLMService, 'call_llm_api', caller)
    initial = state()
    module.decide(initial)
    first = caller.call_args.args[0]
    initial['observations'] = [{'call': {'tool': 'backtest.list'}, 'result': {'items': []}}]
    module.decide(initial)
    second = caller.call_args.args[0]
    assert second[:len(first)] == first
    initial['observations'] = [{'result': 'x' * 100000}]
    with pytest.raises(ValueError, match='context_budget'):
        module.decide(initial)


def test_provider_failure_preserves_completed_tools_without_stale_progress():
    from app.services.llm import LLMAPIError
    from app.services.copilot_agent.failures import mark_failure
    current = state()
    current.update(phase='decide', answer='Checking records',
                   events=[{'skill': 'backtest.list', 'status': 'completed'}])
    current['request']['mode'] = 'conversation'
    mark_failure(current, LLMAPIError('private provider detail', status_code=400))
    assert current['error'] == 'researchTask.providerRejected'
    assert current['answer'] == ''
    assert current['events'][0]['status'] == 'completed'
    assert 'private' not in str(current['failure'])


def test_output_limit_has_its_own_recovery_message():
    from app.services.copilot_agent.failures import mark_failure
    from app.services.llm import LLMAPIError
    current = state()
    mark_failure(current, LLMAPIError('length', status_code=400, error_type='max_tokens_exceeded'))
    assert current['error'] == 'researchTask.outputLimit'
    assert current['failure']['code'] == 'max_tokens_exceeded'


def test_failed_conversation_publishes_no_running_placeholder():
    from app.services.copilot_agent.chat_bridge import publish
    current = state()
    current.update(assistant_message_id=123, answer='', failure={'code': 'provider_request_rejected'})
    current['request'].update(mode='conversation', session_id=10, language='en-US')
    cursor = Mock()
    publish(cursor, current)
    assert cursor.execute.call_args_list[0].args[1][0] == ''


def test_opaque_rejection_retries_exact_planner_request_once(monkeypatch):
    from app.services.copilot_agent import conversation_graph as module
    from app.services.llm import LLMAPIError
    from app.services.ai_token_meter import output_limit
    seen = []
    def call(self, *args, **kwargs):
        seen.append((copy.deepcopy(args), kwargs, output_limit(16000)))
        if len(seen) == 1:
            raise LLMAPIError('bad request', status_code=400, error_type='opaque_request_rejection')
        return '{"answer":"Which SuperTrend backtest?"}'
    monkeypatch.setattr(module.LLMService, 'call_llm_api', call)
    current = state()
    current['observations'] = [{'call': {'tool': 'backtest.list'}, 'result': {'items': [{'id': 118}]}}]
    original = copy.deepcopy(current)
    assert module.decide(current)['answer'] == 'Which SuperTrend backtest?'
    assert len(seen) == 2 and seen[0] == seen[1]
    assert seen[0][2] == 16000
    assert not seen[0][1]['use_fallback'] and not seen[0][1]['try_alternative_providers']
    assert current == original


def test_presentation_removes_internal_id_labels_from_legacy_prose():
    from app.services.copilot_agent.presentation import present_answer
    current = {'request': {'resources': [{'result': {'proposals': [
        {'id': '92569d955b91883d', 'title': 'Wider ATR bands'},
    ]}}]}}
    assert present_answer('Proposal ID: `92569d955b91883d`.', current) == 'Proposal: Wider ATR bands.'
    assert present_answer('实验提案编号：92569d955b91883d。', current) == '实验提案: Wider ATR bands。'


@pytest.mark.parametrize('kind,status,expected', [
    ('opaque_request_rejection', 400, 2), ('invalid_request', 400, 1),
    ('max_tokens_exceeded', 400, 1), ('content_policy_violation', 400, 1),
    ('timeout', 504, 1), ('', 400, 1),
])
def test_retry_is_bounded_and_does_not_retry_other_failures(monkeypatch, kind, status, expected):
    from app.services.copilot_agent import conversation_graph as module
    from app.services.llm import LLMAPIError
    error = LLMAPIError('rejected', status_code=status, error_type=kind)
    caller = Mock(side_effect=error)
    monkeypatch.setattr(module.LLMService, 'call_llm_api', caller)
    with pytest.raises(LLMAPIError):
        module.decide(state())
    assert caller.call_count == expected


def test_retry_still_obeys_budget_admission(monkeypatch):
    from app.services.copilot_agent import conversation_graph as module
    from app.services.llm import LLMAPIError
    from app.services.ai_token_pricing import MeteringError
    caller = Mock(side_effect=[LLMAPIError('bad request', status_code=400, error_type='opaque_request_rejection'),
                              MeteringError('meter_budget_exceeded')])
    monkeypatch.setattr(module.LLMService, 'call_llm_api', caller)
    with pytest.raises(MeteringError, match='meter_budget_exceeded'):
        module.decide(state())
    assert caller.call_count == 2


@pytest.mark.parametrize('response, expected', [
    ('{"answer":"Summary from saved results."}', {'answer': 'Summary from saved results.'}),
    ('{"call":{"tool":"backtest.read","arguments":{"run_id":118}}}', None),
])
@pytest.mark.parametrize('depleted_during_call', [False, True])
def test_low_balance_agent_only_uses_extra_call_for_final_answer(monkeypatch, response, expected, depleted_during_call):
    from app.services.copilot_agent import conversation_graph as module
    from app.services.ai_token_pricing import MeteringError
    funded_decision = '{"call":{"tool":"backtest.read","arguments":{"run_id":118}}}'
    first_result = funded_decision if depleted_during_call else MeteringError('insufficient_credits')
    caller = Mock(side_effect=[first_result, response])
    monkeypatch.setattr(module.LLMService, 'call_llm_api', caller)
    monkeypatch.setattr(module, 'agent_balance_depleted', lambda: depleted_during_call)
    current = state()
    current['observations'] = [{'call': {'tool': 'backtest.list'}, 'result': {'items': [{'id': 118}]}}]
    if expected is None:
        with pytest.raises(ValueError, match='invalid_model_response'):
            module.decide(current)
    else:
        assert module.decide(current) == expected
    first, final = (call.args[0] for call in caller.call_args_list)
    assert first[1:] == final[1:]
    assert 'do not request a tool' in final[0]['content']


@pytest.mark.parametrize('in_history', [False, True])
def test_proposal_handles_are_not_published_but_remain_executable(in_history):
    handle = '92569d955b91883d'
    call = {'tool': 'backtest.experiment', 'arguments': {'run_id': 118, 'report_id': 5, 'proposal_id': handle}}
    current, tools, _, graph = harness([
        {'call': call, 'message': f'Test `{handle}`'},
        {'answer': f'Backtest #118: {handle}; atr_multiplier 1.5 -> 2.25.'},
    ])
    proposal = {'id': handle, 'title': 'Wider ATR bands', 'changes': {'atr_multiplier': 2.25}}
    observation = {'result': {'report_id': 5, 'proposals': [proposal]}}
    if in_history:
        current['request']['resources'] = [observation]
    else:
        current['observations'] = [observation]
    tools.proposal.return_value = proposal
    graph.run(current.copy())
    assert handle not in current['answer']
    assert current['call'] == call and current['proposal']['id'] == handle
    tools.execute.assert_not_called()
    current['phase'] = 'decide'
    graph.run(current.copy())
    assert current['answer'] == 'Backtest #118: Wider ATR bands; atr_multiplier 1.5 -> 2.25.'


def test_presentation_does_not_remove_evidence_numbers_or_mutate_resources():
    from app.services.copilot_agent.presentation import present_answer
    current = state()
    current['request']['resources'] = [{'result': {'proposals': [
        {'id': '92569d955b91883d', 'changes': {'atr_multiplier': 2.25}},
    ]}}]
    original = copy.deepcopy(current)
    assert present_answer('`92569d955b91883d` #118, -26.27%, 1.5.', current) == 'atr_multiplier: 2.25 #118, -26.27%, 1.5.'
    assert current == original
