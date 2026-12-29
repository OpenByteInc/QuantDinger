import json

from app.routes import ai_chat


def envelope(prompt='Summarize the attached report'):
    return prompt + '\n\n[QuantDinger pasted text attachments v1]\n' + json.dumps([
        {'name': 'report.txt', 'text': 'page/paragraph BTC/USDT strategy news macro'}])


def test_document_metadata_and_examples_are_not_symbol_requests():
    assert ai_chat._request_text(envelope()) == 'Summarize the attached report'
    assert ai_chat._requested_symbol_candidates(envelope()) == []
    assert ai_chat._requested_symbol_candidates(envelope('Compare BTC/USDT with this report'))[0]['symbol'] == 'BTC/USDT'
    malformed = 'Question\n\n[QuantDinger pasted text attachments v1]\nnot json'
    assert ai_chat._request_text(malformed) == malformed


def test_document_only_answer_skips_skills_and_market_tools(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError('Document-only answers must not fetch data or inject tool catalogs')

    for name in ['selected_skills', 'build_skill_prompt', 'build_tool_prompt',
                 'build_market_query_plan', '_build_research_context', '_snapshot_for_candidate']:
        monkeypatch.setattr(ai_chat, name, unexpected)
    monkeypatch.setattr(ai_chat, '_research_targets', lambda *args: [])
    plan = ai_chat._normalize_agent_intent({
        'intent': 'general', 'workflow': 'chat', 'should_execute': False,
        'skills': ['strategy_research'], 'research_request': {'answer_mode': 'knowledge'},
    }, envelope(), False, {}, 'en-US')
    assert plan['skills'] == []
    context = ai_chat._enrich_context({'user_message': envelope(), 'agent_intent': plan})
    assert context['research_context']['research_agent']['tool_executions'] == []
    prompt = ai_chat._build_system_prompt('en-US', context, 'general', False, json_response=False)
    assert 'Only selected excerpts are available' in prompt


def test_router_distinguishes_provided_material_from_external_research(monkeypatch):
    class Router:
        def safe_call_llm(self, system, user, schema, **kwargs):
            assert 'already supplied in attachments' in system
            assert 'external verification or current market comparison' in system
            assert json.loads(user)['message'] == 'Summarize the attached report'
            assert json.loads(user)['has_document_excerpts'] is True
            assert 'page/paragraph BTC/USDT' not in user
            return {'intent': 'general', 'workflow': 'chat', 'research_request': {'answer_mode': 'knowledge'}}
    monkeypatch.setattr(ai_chat, 'LLMService', Router)
    assert ai_chat._classify_agent_intent(envelope(), [], {}, 'en-US')['research_request']['answer_mode'] == 'knowledge'


def test_routing_history_does_not_turn_truncated_document_metadata_into_symbols():
    history = ai_chat._compact_routing_history([{'role': 'user', 'content': envelope()}])
    assert history[0]['content'] == 'Summarize the attached report'


def test_followup_keeps_complete_selected_excerpts_within_context_budget(monkeypatch):
    monkeypatch.setattr(ai_chat, '_build_system_prompt', lambda *args, **kwargs: 'System')
    original = 'Read attached text\n\n[QuantDinger pasted text attachments v1]\n' + json.dumps([
        {'name': 'notes.txt', 'text': 'sample ' * 1000 + 'UNQUERIED-END-938'}])
    messages = ai_chat._build_llm_messages([{'role': 'user', 'content': original}],
                                         'What is the last code?', [], {}, 'en-US', 'general')
    assert messages[1]['content'] == original
    assert 'UNQUERIED-END-938' in messages[1]['content']
