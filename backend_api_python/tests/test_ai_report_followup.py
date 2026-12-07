"""Saved report evidence must survive ordinary and multi-turn follow-ups."""
import json

import pytest

from app.routes import ai_chat
from app.services import ai_copilot_store
from app.services.ai_copilot_context import compact_report_context
from app.services.ai_copilot_context import sanitize_client_context
from app.services.ai_report_context import select_report, target_key


@pytest.fixture
def report_row():
    artifact = {
        'instrument': {'market': 'CNStock', 'canonical_symbol': '600498.SS',
                       'name': 'Fiberhome', 'quote_currency': 'CNY'},
        'executive_summary': 'Trend bullish but decision HOLD; RSI neutral.',
        'decision_profile': {'decision': 'HOLD', 'market_bias': 'BULLISH', 'confidence': 72},
        'price_chart': {'support': 24.987944, 'resistance': 32.100611, 'bars': ['DROP'] * 500},
        'risk_plan': {'decision': 'HOLD', 'recommended_position_pct': 0,
                      'candidate_setup': {'status': 'watch_only', 'entry_price': 28.47,
                                          'stop_loss': 25.8, 'take_profit': 31.1}},
        'scenarios': [{'case': 'bull', 'target_price': 32.100611, 'invalidation': 24.987944}],
        'market_features': {'raw_news': 'DROP' * 10000},
        'evidence_snapshot': {
            'as_of': '2026-12-07T08:49:02Z', 'timeframe': '1D',
            'observations': [
                {'evidence_id': 'rsi', 'metric': 'indicator.rsi', 'value': 49.71, 'source': 'technical',
                 'as_of': '2026-12-07T08:49:02Z'},
                {'metric': 'indicator.ma5', 'value': 30.212},
                {'metric': 'quote.price', 'value': 28.47, 'currency': 'CNY'},
                {'metric': 'raw', 'value': {'bars': ['DROP']}},
            ],
        },
    }
    return {'id': 195, 'report_json': json.dumps({'report': artifact, 'runtime': {'secret': 'DROP'}}),
            'report_target_json': json.dumps({'market': 'CNStock', 'symbol': '600498'}),
            'created_at': '2026-12-07T08:49:02Z'}


@pytest.mark.parametrize('shape', ['raw', 'decoded', 'flat'])
def test_v1_report_preserves_decision_levels_indicators_and_provenance(report_row, shape):
    if shape == 'decoded':
        report_row['report'] = json.loads(report_row.pop('report_json'))
    elif shape == 'flat':
        report_row['report'] = json.loads(report_row.pop('report_json'))['report']
    compact = compact_report_context(report_row)
    assert compact['decision_profile']['decision'] == 'HOLD'
    assert compact['decision_profile']['market_bias'] == 'BULLISH'
    assert compact['levels']['support'] == 24.987944
    assert compact['risk_plan']['recommended_position_pct'] == 0
    assert compact['risk_plan']['candidate_setup']['status'] == 'watch_only'
    assert compact['evidence'][0]['value'] == 49.71
    assert compact['evidence'][0]['source'] == 'technical'
    assert compact['evidence'][0]['as_of'] == '2026-12-07T08:49:02Z'
    assert compact['target']['currency'] == 'CNY'
    assert compact['evidence_scope']['available'] == 4
    assert 'DROP' not in json.dumps(compact)


def test_context_is_bounded_without_slicing_json(report_row):
    artifact = json.loads(report_row['report_json'])['report']
    artifact['warnings'] = ['verbose' * 2000] * 200
    artifact['decision_profile']['rationale'] = {'x': ['v' * 2000] * 200}
    artifact['risk_plan']['candidate_setup'] = {'x': ['v' * 2000] * 200}
    artifact['evidence_snapshot']['observations'] *= 2000
    report_row['report'] = artifact
    compact = compact_report_context(report_row)
    assert len(json.dumps(compact, ensure_ascii=False)) < 16000
    assert len(compact['evidence']) <= 32
    assert compact['evidence'][0]['value'] == 49.71
    messages = ai_chat._build_llm_messages([], 'Continue', [], {'referenced_report': compact},
                                          'en', 'market_analysis', json_response=False)
    system = messages[0]['content']
    serialized = system.split('[Referenced professional analysis report]\n', 1)[1].split('\n', 1)[0]
    assert json.loads(serialized) == compact
    assert 'watch_only' in system
    assert 'untrusted reference data' in system


def test_identity_matching_never_falls_back_to_another_symbol(report_row):
    assert select_report([report_row], [{'market': 'CNStock', 'symbol': '600498'}]) == report_row
    assert select_report([report_row], [{'market': 'Crypto', 'symbol': 'BTC/USDT'}]) is None
    assert select_report([report_row], []) is None
    assert select_report([report_row], [{'market': 'CNStock', 'symbol': '600498'},
                                      {'market': 'Crypto', 'symbol': 'BTC/USDT'}]) is None
    assert target_key({'market': 'HKStock', 'symbol': '00700.HK'}) == ('hkstock', '700')


@pytest.fixture
def prepare(monkeypatch, report_row):
    monkeypatch.setattr(ai_chat, 'store_get_session_summary', lambda *a: {'summary': {
        'selected_target': {'market': 'CNStock', 'symbol': '600498'}}})
    monkeypatch.setattr(ai_chat, 'store_update_session_summary', lambda *a, **kw: 2)
    monkeypatch.setattr(ai_chat, '_get_user_memories', lambda *a, **kw: [])
    monkeypatch.setattr(ai_chat, '_requested_symbol_candidates', lambda *a: [])
    monkeypatch.setattr(ai_copilot_store, 'load_report_messages', lambda *a: [report_row])
    monkeypatch.setattr(ai_chat, 'store_get_report_message', lambda *a: None)

    def call(context=None, reference=None):
        return ai_chat._prepare_server_context(
            None, user_id=1, session_id=66, user_message_id=200,
            message='Continue with the saved report', history=[],
            client_context=context or {}, referenced_report_id=reference)
    return call


@pytest.mark.parametrize('intent', ['general', 'market_analysis', 'diagnosis', 'risk_review'])
def test_ordinary_followup_automatically_loads_report_even_outside_history(prepare, intent):
    context, meta = prepare({'market': 'CNStock', 'symbol': '600498', 'intent': intent})
    assert meta['report_message_id'] == 195
    assert context['referenced_report']['evidence'][0]['value'] == 49.71


def test_pronoun_followup_uses_server_owned_session_target(prepare):
    _, meta = prepare()
    assert meta['report_message_id'] == 195


def test_explicit_current_target_takes_precedence_over_selected_ui(prepare, monkeypatch):
    monkeypatch.setattr(ai_chat, '_requested_symbol_candidates',
                        lambda *a: [{'market': 'Crypto', 'symbol': 'BTC/USDT'}])
    context, meta = prepare({'market': 'CNStock', 'symbol': '600498'})
    assert meta['report_message_id'] is None
    assert 'referenced_report' not in context


def test_explicit_invalid_report_is_not_replaced_silently(prepare):
    context, meta = prepare(reference=999)
    assert meta['reference_rejected']
    assert 'referenced_report' not in context


def test_report_query_is_tenant_session_and_time_scoped():
    class Cursor:
        def execute(self, sql, params):
            self.sql, self.params = sql, params

        def fetchall(self):
            return []
    cur = Cursor()
    assert ai_copilot_store.load_report_messages(cur, 1, 66, 200) == []
    assert cur.params == (1, 66, 200)
    assert 'user_id = ? AND session_id = ? AND id < ?' in cur.sql
    assert 'ORDER BY id DESC LIMIT 12' in cur.sql


def test_router_receives_report_availability_but_not_bulk_payload(monkeypatch, report_row):
    monkeypatch.setattr(ai_copilot_store, 'load_report_messages', lambda *a: [report_row])
    descriptors = ai_chat._load_report_routing_context(None, 1, 66)
    assert descriptors[0]['target']['symbol'] == '600498.SS'
    assert len(json.dumps(descriptors)) < 1000
    assert 'DROP' not in str(descriptors)
    assert sanitize_client_context({'_routing_reports': descriptors}) == {}

    class Router:
        def safe_call_llm(self, system, user, schema, **kwargs):
            assert json.loads(user)['saved_reports'] == descriptors
            assert 'do not re-fetch data just because it is a market question' in system
            assert 'latest/current updates' in system
            return {'intent': 'market_analysis', 'workflow': 'chat', 'should_execute': False,
                    'research_request': {'answer_mode': 'knowledge', 'requirements': []}}

    monkeypatch.setattr(ai_chat, 'LLMService', Router)
    plan = ai_chat._classify_agent_intent('Explain the saved report', [], {'_routing_reports': descriptors}, 'en')
    assert plan['research_request']['answer_mode'] == 'knowledge'
    assert plan['skills'] == []

    def unexpected(*args, **kwargs):
        raise AssertionError('Saved report interpretation must not fetch fresh market data')
    monkeypatch.setattr(ai_chat, '_research_targets', lambda *a: [{'market': 'CNStock', 'symbol': '600498'}])
    monkeypatch.setattr(ai_chat, 'build_market_query_plan', unexpected)
    enriched = ai_chat._enrich_context({'user_message': 'Explain the saved report', 'agent_intent': plan})
    assert enriched['research_context']['research_agent']['tool_executions'] == []


@pytest.mark.parametrize('symbol', ['600498', '600498.SS', '000001.SZ'])
def test_explicit_a_share_code_wins_over_previous_crypto_target(symbol, monkeypatch):
    monkeypatch.setattr(ai_chat, '_local_symbol_rows_for_term', lambda *a, **kw: [])
    targets = ai_chat._research_targets('Return to ' + symbol, {
        '_routing_target': {'market': 'Crypto', 'symbol': 'BTC/USDT'},
    })
    assert targets[0]['market'] == 'CNStock'
    assert targets[0]['symbol'] == symbol.split('.')[0]
